"""The paper venue's matching engine as ONE pure function: ``step(state, input) -> result``.

Pure means: no I/O, no clock, no randomness. Everything a step needs arrives in its arguments
(the input, the venue's rules, the time ``now``), and everything it decides leaves in the
``StepResult``: the new state, the rows to commit, the events to emit, the timers to set and the
answers to give. The worker (``worker.py``) does the I/O around it in a fixed order: commit,
then swap the state in, then emit (D-109). That is what makes a replay deterministic and a
failed commit harmless.

What one step does, by input (the rules are Phase 4 contract §8.4 to §8.13):

- ``PlaceInput`` (an adapter's ``place_order``): the rate windows (over a limit: the caller
  gets ``VenueRateLimited`` and nothing is accepted), then the open-order caps, reduce-only and
  the balance (each a definite ``rejected`` order). Accepted: ``pending``, with an activation
  timer after the simulated latency.
- ``TimerInput("activate")``: a post-only order checks the book (plus the prints since it) for
  a crossing and ends the venue's way (Lighter cancels it, Hyperliquid and Binance reject it),
  or rests and starts its queue. An IOC walks the book (on a snapshot-only book, the first one
  received after its effective time).
- ``CancelInput`` / ``CancelAllInput``: accepted now, effective after the cancel latency
  (``TimerInput("cancel")``); the order can still fill meanwhile. ``OrderNotOpen`` for an
  order that is not open.
- On a venue that queues an API key's transactions in order (Lighter), a place, cancel or
  cancel-all never takes effect before the account's previous one (``PaperAccount.key_free_at``).
- ``BookInput``: the latest book; resting orders update their queue; orders waiting for a book
  (after a restart, or an IOC on a snapshot-only book) go ahead. On a snapshot-only book an
  IOC that waited walks the new book with the prints since the PREVIOUS one (those before its
  effective time and those that arrived while it waited): they show what was swept, which a
  recovered snapshot hides.
- ``BookInvalidInput``: the book is dropped; on a snapshot-only venue its prints stay while an
  IOC there is still to walk.
- ``TradeInput``: a new print (newer than the broker's start and the high-water mark) is
  matched against every resting order of the venue (``matching.match_trade``).
- ``FundingInput``: funding rates seen; funding times that passed are recorded (§8.11). The
  first rate seen for a market after a load also checks the funding time before it: one that
  passed while the paper venue was stopped or halted, with a position open then, was never
  charged, and an alert says so (``paper_funding_missed``). So does a reading for a funding
  time that has already passed when no rate for it was read before it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any, Literal

from app.core.money import computed_notional
from app.core.precision import fee_amount
from app.domain.enums import Liquidity, MarketType, OrderState, Side, TimeInForce, VenueId
from app.domain.models import Fill, MarketMeta, Order, OrderBook, OrderRequest, Trade
from app.domain.types import decimal_to_plain_str
from app.orders.client_ids import encode_client_id
from app.orders.limits import RateLimitSpec, VenueOrderCaps
from app.orders.types import RequestKind
from app.paper.config import PER_KEY_QUEUE_VENUES, PaperConfig
from app.paper.fees import FeeRate
from app.paper.funding import FundingSeen, funding_amount, funding_applied, size_at
from app.paper.impact import ImpactMemory, walk_book_levels
from app.paper.latency import PaperLatency
from app.paper.ledger import (
    PositionState,
    apply_fill,
    locked_by_asset,
    market_assets,
    order_reservation,
    reducible,
)
from app.paper.matching import (
    best_opposite_estimate,
    match_trade,
    print_is_new,
    start_queue,
    update_queue,
)
from app.paper.state import (
    NO_PRINTS,
    PaperAccount,
    PaperFill,
    PaperFundingRecord,
    PaperMarket,
    PaperOrder,
    PaperVenueState,
)
from app.venues.base import OrderNotOpen
from app.venues.errors import VenueRateLimited
from app.venues.registry import get_venue

__all__ = [
    "BookInput",
    "BookInvalidInput",
    "CancelAllInput",
    "CancelInput",
    "FundingInput",
    "PaperAlert",
    "PaperChanges",
    "PaperInput",
    "PlaceInput",
    "Reply",
    "StepContext",
    "StepResult",
    "TimerInput",
    "TradeInput",
    "VenueRules",
    "charge_request",
    "step",
]

ZERO = Decimal("0")
CLOSED_KEPT = 500  # closed orders kept in memory per account (the store keeps every one)
RECENT_FILLS_KEPT = 2000  # fills kept in memory per account (funding needs those after T)
FUNDING_SEEN_KEPT = timedelta(hours=2)  # funding times forgotten this long after they passed
# Funding times remembered as recorded (and reloaded from the store as such) this long: more
# than the longest Binance funding interval (8 h), so the check for a funding time missed while
# the engine was stopped can always tell "recorded" from "missed".
FUNDING_DONE_KEPT = timedelta(hours=9)

# --- refusal texts (contract §8.5) --------------------------------------------------------
MSG_CAP_MARKET = (
    "Too many open orders on {symbol}: {venue} allows {cap} per market for this account."
)
MSG_CAP_ACCOUNT = "Too many open orders: {venue} allows {cap} per account."
MSG_REDUCE_ONLY = "Reduce-only order would not reduce the position."
MSG_BALANCE = "Insufficient paper balance: needs {need} {asset}, {available} available."
MSG_NO_BOOK = (
    "No live order book for {symbol}: the paper venue cannot check that a post-only order would "
    "not cross."
)
MSG_LIGHTER_CROSSED = "canceled-post-only"
MSG_HYPERLIQUID_CROSSED = "Post only order would have immediately matched (best {side} {price})."
# Binance futures post-only is GTX: rejected with -5022 (or, test hook, EXPIRED). Binance spot
# post-only is a LIMIT_MAKER order: rejected with -2010 and never expired (docs/venues/
# binance.md "Spot", contract §8.5).
MSG_BINANCE_CROSSED = "-5022: Post Only order would cross the book (best {side} {price})."
MSG_BINANCE_SPOT_CROSSED = "-2010: Order would immediately match and take. (best {side} {price})"
MSG_BINANCE_EXPIRED = "EXPIRED"
MSG_NO_FRESH_BOOK = "no fresh book within {seconds:g} s"
MSG_NO_LIVE_BOOK = "no live order book"
MSG_NO_RULES = "the market's rules are not known yet"
MSG_REDUCE_ONLY_EMPTIED = "Reduce-only order cancelled: no position left to reduce."
MSG_NO_ACCOUNT = "No paper account {account} on {venue}."
MSG_FUNDING_MISSED = (
    "Paper {venue} {symbol}: the funding at {time} UTC was not charged to the paper balance "
    "(position {size} then): the paper venue was stopped or halted at that time. Live, this "
    "position would have paid or received it."
)
# A funding time that passed before any rate for it was read (the market was not followed
# then, e.g. a position opened between two funding jobs just before the funding time).
MSG_FUNDING_UNREAD = (
    "Paper {venue} {symbol}: the funding at {time} UTC was not charged to the paper balance "
    "(position {size} then): no funding rate for this market was read before that time. Live, "
    "this position would have paid or received it."
)


def _fmt(value: Decimal) -> str:
    """Numbers in messages: plain notation, no trailing zeros ("453.21", "10")."""
    return format(value.normalize(), "f")


def _seconds(moment: datetime) -> float:
    return moment.timestamp()


# =========================================================================== inputs


@dataclass(frozen=True)
class PlaceInput:
    account: str
    request: OrderRequest
    meta: MarketMeta
    ticket: int
    answer_now: bool = False  # simulate_place_unknown: answer "pending" at once


@dataclass(frozen=True)
class CancelInput:
    account: str
    symbol: str
    client_id: str | None
    venue_order_id: str | None
    ticket: int


@dataclass(frozen=True)
class CancelAllInput:
    account: str
    symbol: str | None
    ticket: int


@dataclass(frozen=True)
class BookInput:
    book: OrderBook
    meta: MarketMeta | None = None


@dataclass(frozen=True)
class TradeInput:
    trade: Trade
    received_at: datetime
    meta: MarketMeta | None = None


@dataclass(frozen=True)
class BookInvalidInput:
    symbol: str
    reason: str


@dataclass(frozen=True)
class TimerInput:
    kind: Literal["activate", "cancel", "walk_deadline"]
    account: str
    venue_order_id: str
    due: datetime


@dataclass(frozen=True)
class FundingObservation:
    symbol: str
    rate: Decimal
    mark: Decimal | None
    funding_time: datetime
    interval_hours: int | None = None  # for the funding time before ``funding_time``


@dataclass(frozen=True)
class FundingInput:
    observations: tuple[FundingObservation, ...] = ()


PaperInput = (
    PlaceInput
    | CancelInput
    | CancelAllInput
    | BookInput
    | TradeInput
    | BookInvalidInput
    | TimerInput
    | FundingInput
)


# =========================================================================== rules & results


@dataclass(frozen=True)
class VenueRules:
    """Everything about one paper venue that does not change between steps."""

    venue: VenueId
    config: PaperConfig
    latency: PaperLatency
    fees: Mapping[MarketType, FeeRate]
    rate_spec: RateLimitSpec
    caps: VenueOrderCaps
    depth_cap: int  # levels a side a book of this venue holds at most (Hyperliquid 20)
    collateral: tuple[str, ...]
    snapshot_only: bool  # the book is a periodic snapshot (Hyperliquid)

    @property
    def name(self) -> str:
        return get_venue(self.venue).name

    @property
    def taker_fees(self) -> dict[MarketType, Decimal]:
        return {market_type: rate.taker for market_type, rate in self.fees.items()}

    @property
    def per_key_queue(self) -> bool:
        """The venue executes an API key's transactions in order (Lighter)."""
        return self.venue in PER_KEY_QUEUE_VENUES


@dataclass(frozen=True)
class StepContext:
    now: datetime
    # What market data used of the venue's shared REST window in the last minute (from the
    # hub's budget: limit - remaining); None = unknown, which assumes its whole share used.
    market_data_used: int | None = None


@dataclass(frozen=True)
class Reply:
    """An answer to an adapter call: ``value`` or ``error``, now or at ``at``."""

    ticket: int
    value: Any = None
    error: BaseException | None = None
    at: datetime | None = None


@dataclass(frozen=True)
class PaperAlert:
    """An alert a step raises; the worker sends it to the AlertSink after the commit."""

    kind: str
    severity: Literal["info", "warning", "error"]
    title: str
    detail: str
    key: str | None = None


@dataclass
class PaperChanges:
    """Everything one step changed that must be committed, in ONE transaction."""

    venue: VenueId
    now: datetime
    accounts: dict[str, PaperAccount] = field(default_factory=dict)  # sequences, reset
    balances: dict[tuple[str, str], tuple[Decimal, Decimal]] = field(default_factory=dict)
    positions: dict[tuple[str, str], PositionState] = field(default_factory=dict)
    orders: dict[tuple[str, str], PaperOrder] = field(default_factory=dict)
    fills: list[PaperFill] = field(default_factory=list)
    funding: list[PaperFundingRecord] = field(default_factory=list)
    # symbol -> (hwm_ts, hwm_trade_ids)
    markets: dict[str, tuple[datetime | None, tuple[str, ...]]] = field(default_factory=dict)

    def empty(self) -> bool:
        return not (
            self.accounts
            or self.balances
            or self.positions
            or self.orders
            or self.fills
            or self.funding
            or self.markets
        )


@dataclass
class StepResult:
    state: PaperVenueState
    changes: PaperChanges
    events: list[tuple[str, Order | Fill]] = field(default_factory=list)
    timers: list[tuple[datetime, TimerInput]] = field(default_factory=list)
    replies: list[Reply] = field(default_factory=list)
    # (ticket, account, venue_order_id): place calls that end later, at place_done.
    place_pending: list[tuple[int, str, str]] = field(default_factory=list)
    # (account, venue_order_id): place calls that end now (activation, rejection, walk end,
    # cancel before activation): answer them with the order as it is now.
    place_done: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    alerts: list[PaperAlert] = field(default_factory=list)


# =========================================================================== working copy


class _AccountDraft:
    """A mutable working copy of one account for the length of one step."""

    def __init__(self, account: PaperAccount) -> None:
        self.base = account
        self.orders = dict(account.orders)
        self.closed = dict(account.closed)
        self.balances = dict(account.balances)
        self.positions = dict(account.positions)
        self.recent_fills = list(account.recent_fills)
        self.rate_log = dict(account.rate_log)
        self.next_order_seq = account.next_order_seq
        self.next_fill_seq = account.next_fill_seq
        self.key_free_at = account.key_free_at

    def freeze(self, locked: Mapping[str, Decimal]) -> PaperAccount:
        closed = self.closed
        if len(closed) > CLOSED_KEPT:
            closed = dict(list(closed.items())[-CLOSED_KEPT:])
        return replace(
            self.base,
            orders=self.orders,
            closed=closed,
            balances=self.balances,
            locked=dict(locked),
            positions=self.positions,
            recent_fills=tuple(self.recent_fills[-RECENT_FILLS_KEPT:]),
            rate_log=self.rate_log,
            next_order_seq=self.next_order_seq,
            next_fill_seq=self.next_fill_seq,
            key_free_at=self.key_free_at,
        )


class _Txn:
    """One step's working copy. The old state is never touched; ``finish`` builds the new one
    and lists exactly what changed (the rows to commit)."""

    def __init__(self, state: PaperVenueState, rules: VenueRules, ctx: StepContext) -> None:
        self.old = state
        self.rules = rules
        self.now = ctx.now
        self.ctx = ctx
        self.drafts: dict[str, _AccountDraft] = {}
        self.markets: dict[str, PaperMarket] = dict(state.markets)
        self.touched_markets: set[str] = set()
        self.funding_seen = state.funding_seen
        self.funding_done = state.funding_done
        self.funding_checked = state.funding_checked
        self.post_only_expired_left = state.post_only_expired_left
        self.changes = PaperChanges(venue=rules.venue, now=ctx.now)
        self.result = StepResult(state=state, changes=self.changes)
        self.seq_changed: set[str] = set()
        self.positions_changed: set[tuple[str, str]] = set()
        self.balance_touched: set[str] = set()  # accounts whose totals or locks may change

    # --- accounts ------------------------------------------------------------------------

    def draft(self, name: str) -> _AccountDraft:
        """The working copy of an account that must exist (an internal error otherwise)."""
        draft = self.account(name)
        if draft is None:
            raise RuntimeError(f"paper account {name} is missing")
        return draft

    def account(self, name: str) -> _AccountDraft | None:
        draft = self.drafts.get(name)
        if draft is None:
            base = self.old.accounts.get(name)
            if base is None:
                return None
            draft = self.drafts[name] = _AccountDraft(base)
        return draft

    def all_accounts(self) -> list[str]:
        return list(self.old.accounts)

    def accounts_with_orders_on(self, symbol: str) -> list[str]:
        """The accounts holding a live order on ``symbol`` (only those get a working copy)."""
        names: list[str] = []
        for name, account in self.old.accounts.items():
            current = self.drafts.get(name)
            orders = current.orders if current is not None else account.orders
            if any(order.symbol == symbol for order in orders.values()):
                names.append(name)
        return names

    def put_order(
        self, order: PaperOrder, *, persist: bool = True, affects_balance: bool = True
    ) -> None:
        draft = self.account(order.account)
        if draft is None:  # pragma: no cover - orders only exist on known accounts
            raise KeyError(order.account)
        if order.live:
            draft.orders[order.venue_order_id] = order
        else:
            draft.orders.pop(order.venue_order_id, None)
            draft.closed.pop(order.venue_order_id, None)
            draft.closed[order.venue_order_id] = order
        if persist:
            self.changes.orders[(order.account, order.venue_order_id)] = order
            self.touch_market(order.symbol)
        if affects_balance:  # a queue-only change never moves a reservation
            self.balance_touched.add(order.account)

    def next_order_id(self, draft: _AccountDraft) -> str:
        seq = draft.next_order_seq
        draft.next_order_seq = seq + 1
        self.seq_changed.add(draft.base.account)
        return f"paper-{self.rules.venue.value}-{seq}"

    def next_fill_id(self, draft: _AccountDraft) -> str:
        seq = draft.next_fill_seq
        draft.next_fill_seq = seq + 1
        self.seq_changed.add(draft.base.account)
        return f"paperfill-{self.rules.venue.value}-{seq}"

    # --- markets -------------------------------------------------------------------------

    def market(self, symbol: str) -> PaperMarket:
        market = self.markets.get(symbol)
        if market is None:
            market = PaperMarket(
                symbol=symbol, impact=ImpactMemory(self.rules.config.impact_memory_s)
            )
            self.markets[symbol] = market
        return market

    def set_market(self, market: PaperMarket) -> None:
        self.markets[market.symbol] = market

    def touch_market(self, symbol: str) -> None:
        """A commit touches this market: its high-water mark goes with it (§8.6)."""
        self.touched_markets.add(symbol)

    # --- outputs -------------------------------------------------------------------------

    def emit(self, account: str, event: Order | Fill) -> None:
        self.result.events.append((account, event))

    def timer(self, when: datetime, timer: TimerInput) -> None:
        self.result.timers.append((when, timer))

    def reply(
        self, ticket: int, value: Any = None, *, error: BaseException | None = None, at=None
    ) -> None:
        self.result.replies.append(Reply(ticket, value, error, at))

    def place_done(self, order: PaperOrder) -> None:
        self.result.place_done.append((order.account, order.venue_order_id))

    def warn(self, message: str) -> None:
        self.result.warnings.append(message)

    def alert(self, alert: PaperAlert) -> None:
        self.result.alerts.append(alert)

    def key_slot(self, draft: _AccountDraft, due: datetime) -> datetime:
        """When a transaction of ``draft``'s account due at ``due`` really takes effect.

        On a venue that executes an API key's transactions in order (Lighter), it cannot take
        effect before the account's previous one: ``max(due, key_free_at)``, which becomes the
        new ``key_free_at``. Elsewhere ``due`` itself. Call it once per accepted transaction
        (a place, a cancel, a cancel-all), never for a refused one."""
        if not self.rules.per_key_queue:
            return due
        if draft.key_free_at is not None and draft.key_free_at > due:
            due = draft.key_free_at
        draft.key_free_at = due
        return due

    # --- finishing -----------------------------------------------------------------------

    def finish(self) -> StepResult:
        accounts = dict(self.old.accounts)
        venue = self.rules.venue
        for name, draft in self.drafts.items():
            locked = draft.base.locked
            if name in self.balance_touched:
                locked = locked_by_asset(
                    venue,
                    [order.reserving() for order in draft.orders.values()],
                    draft.positions.values(),
                    self.rules.taker_fees,
                )
            frozen = draft.freeze(locked)
            accounts[name] = frozen
            if name in self.seq_changed:
                self.changes.accounts[name] = frozen
            # A balance row is written when its total or its lock changed.
            for asset in sorted(set(frozen.balances) | set(frozen.locked)):
                total = frozen.balances.get(asset, ZERO)
                held = frozen.locked.get(asset, ZERO)
                before = (
                    draft.base.balances.get(asset, ZERO),
                    draft.base.locked.get(asset, ZERO),
                )
                if (total, held) != before or (
                    asset not in draft.base.balances and asset in frozen.balances
                ):
                    self.changes.balances[(name, asset)] = (total, held)
            for key in self.positions_changed:
                if key[0] == name:
                    self.changes.positions[key] = frozen.positions[key[1]]
        # High-water marks go with every commit that touches their market.
        markets = dict(self.markets)
        if not self.changes.empty():
            for symbol in sorted(self.touched_markets):
                market = markets.get(symbol)
                if market is not None and market.hwm_dirty:
                    self.changes.markets[symbol] = (market.hwm_ts, market.hwm_trade_ids)
                    markets[symbol] = replace(market, hwm_dirty=False)
        self.result.state = replace(
            self.old,
            accounts=accounts,
            markets=markets,
            funding_seen=self.funding_seen,
            funding_done=self.funding_done,
            funding_checked=self.funding_checked,
            post_only_expired_left=self.post_only_expired_left,
        )
        return self.result


# =========================================================================== rate windows


def _rate_check(
    log: Mapping[str, tuple[tuple[float, int], ...]],
    kind: RequestKind,
    rules: VenueRules,
    ctx: StepContext,
) -> tuple[dict[str, tuple[tuple[float, int], ...]] | None, float]:
    """Charge one request of ``kind`` to the venue's windows at their VENUE limits (§8.13).

    Returns (the new log, 0) when it fits, or (None, seconds until it would fit) when not; a
    request over a limit is not charged. A window shared with market data is reduced by what
    market data used in the last minute (all of its share when unknown)."""
    now = _seconds(ctx.now)
    new_log = dict(log)
    retry = 0.0
    fits = True
    for window in rules.rate_spec.windows:
        cost = rules.rate_spec.cost(kind, window.name)
        if cost <= 0:
            continue
        cutoff = now - window.window_s
        entries = tuple(entry for entry in log.get(window.name, ()) if entry[0] > cutoff)
        used = sum(units for _t, units in entries)
        limit = window.venue_limit
        if window.shared_with_market_data:
            market = ctx.market_data_used
            if market is None:
                market = window.venue_limit - window.engine_limit
            limit = max(0, window.venue_limit - max(0, market))
        if used + cost > limit:
            fits = False
            # Wait until enough units leave the window (or a whole window when the cost alone
            # is above the limit).
            excess = used + cost - limit
            freed = 0
            wait = window.window_s
            for t, units in entries:
                freed += units
                if freed >= excess:
                    wait = t + window.window_s - now
                    break
            retry = max(retry, wait)
        new_log[window.name] = (*entries, (now, cost)) if fits else entries
    if not fits:
        return None, max(retry, 0.001)
    return new_log, 0.0


def charge_request(
    state: PaperVenueState,
    account: str,
    kind: RequestKind,
    rules: VenueRules,
    ctx: StepContext,
) -> PaperVenueState:
    """Charge a read (or lookup) to the account's rate windows; raise ``VenueRateLimited``
    when it does not fit. Reads change nothing else, so nothing is committed."""
    current = state.accounts.get(account)
    if current is None:
        raise KeyError(account)
    new_log, retry = _rate_check(current.rate_log, kind, rules, ctx)
    if new_log is None:
        raise VenueRateLimited(retry, venue=rules.venue)
    accounts = dict(state.accounts)
    accounts[account] = replace(current, rate_log=new_log)
    return replace(state, accounts=accounts)


def rate_budget(account: PaperAccount, rules: VenueRules, ctx: StepContext) -> tuple[int, int, int]:
    """The most constrained window, as (limit, remaining, window seconds): the one with the
    smallest remaining share of its limit."""
    now = _seconds(ctx.now)
    best: tuple[int, int, int] | None = None
    for window in rules.rate_spec.windows:
        limit = window.venue_limit
        if window.shared_with_market_data:
            market = ctx.market_data_used
            if market is None:
                market = window.venue_limit - window.engine_limit
            limit = max(0, window.venue_limit - max(0, market))
        cutoff = now - window.window_s
        used = sum(units for t, units in account.rate_log.get(window.name, ()) if t > cutoff)
        remaining = max(0, limit - used)
        candidate = (limit, remaining, max(1, int(window.window_s)))
        if best is None or remaining * max(best[0], 1) < best[1] * max(limit, 1):
            best = candidate
    return best if best is not None else (0, 0, 60)


# =========================================================================== the step


def step(
    state: PaperVenueState, item: PaperInput, rules: VenueRules, ctx: StepContext
) -> StepResult:
    """Apply one input to ``state``; see the module docstring. Raises only on an internal
    error (an arithmetic error, a broken invariant): the worker then halts the venue."""
    tx = _Txn(state, rules, ctx)
    if isinstance(item, PlaceInput):
        _place(tx, item)
    elif isinstance(item, CancelInput):
        _cancel(tx, item)
    elif isinstance(item, CancelAllInput):
        _cancel_all(tx, item)
    elif isinstance(item, BookInput):
        _on_book(tx, item)
    elif isinstance(item, TradeInput):
        _on_trade(tx, item)
    elif isinstance(item, BookInvalidInput):
        _on_book_invalid(tx, item)
    elif isinstance(item, TimerInput):
        _on_timer(tx, item)
    elif isinstance(item, FundingInput):
        _on_funding(tx, item)
    else:  # pragma: no cover - the worker only posts the inputs above
        raise TypeError(f"unknown paper input {type(item).__name__}")
    return tx.finish()


# --------------------------------------------------------------------------- place


def _place(tx: _Txn, item: PlaceInput) -> None:
    rules, now = tx.rules, tx.now
    draft = tx.account(item.account)
    if draft is None:
        error = ValueError(MSG_NO_ACCOUNT.format(account=item.account, venue=rules.name))
        tx.reply(item.ticket, error=error)
        return
    # 2. The venue's rate windows: over a limit, nothing is accepted.
    new_log, retry = _rate_check(draft.rate_log, RequestKind.PLACE, rules, tx.ctx)
    if new_log is None:
        tx.reply(item.ticket, error=VenueRateLimited(retry, venue=rules.venue))
        return
    draft.rate_log = new_log
    request, meta = item.request, item.meta
    market = tx.market(request.symbol)
    if market.meta != meta:
        tx.set_market(replace(market, meta=meta))
    venue_order_id = tx.next_order_id(draft)
    order = PaperOrder(
        venue=rules.venue,
        account=item.account,
        venue_order_id=venue_order_id,
        client_id=request.client_id,
        venue_client_id=encode_client_id(rules.venue, request.client_id),
        symbol=request.symbol,
        side=request.side,
        time_in_force=request.time_in_force,
        post_only=request.post_only,
        reduce_only=request.reduce_only,
        price=request.price,
        size=request.size,
        state=OrderState.PENDING,
        accepted_at=now,
        updated_at=now,
    )
    refusal = _placement_refusal(tx, draft, order)
    if refusal is not None:
        rejected = replace(order, state=OrderState.REJECTED, reject_reason=refusal, closed_at=now)
        tx.put_order(rejected)
        tx.emit(item.account, rejected.to_order())
        tx.reply(item.ticket, rejected.to_order())
        return
    due = tx.key_slot(draft, now + rules.latency.place_delay(order.time_in_force))
    order = replace(order, due_at=due)
    tx.put_order(order)
    tx.emit(item.account, order.to_order())
    tx.timer(due, TimerInput("activate", item.account, venue_order_id, due))
    if item.answer_now:
        tx.reply(item.ticket, order.to_order())  # the "unknown outcome" test hook
    else:
        tx.result.place_pending.append((item.ticket, item.account, venue_order_id))


def _placement_refusal(tx: _Txn, draft: _AccountDraft, order: PaperOrder) -> str | None:
    """Rules 3 to 5 of §8.5, in order: the open-order caps, reduce-only, the balance."""
    rules = tx.rules
    live = list(draft.orders.values())
    caps = rules.caps
    if caps.per_market is not None:
        on_market = sum(1 for o in live if o.symbol == order.symbol)
        if on_market >= caps.per_market:
            return MSG_CAP_MARKET.format(symbol=order.symbol, venue=rules.name, cap=caps.per_market)
    if caps.per_account is not None and len(live) >= caps.per_account:
        return MSG_CAP_ACCOUNT.format(venue=rules.name, cap=caps.per_account)
    assets = market_assets(rules.venue, order.symbol)
    if order.reduce_only and assets.market_type == MarketType.PERP:
        position = draft.positions.get(order.symbol)
        if reducible(position.size if position else ZERO, order.side) <= 0:
            return MSG_REDUCE_ONLY
    need = order_reservation(rules.venue, order.reserving(), rules.fees[assets.market_type].taker)
    if need is not None:
        asset, amount = need
        total = draft.balances.get(asset, ZERO)
        locked = locked_by_asset(
            rules.venue,
            [o.reserving() for o in live],
            draft.positions.values(),
            rules.taker_fees,
        ).get(asset, ZERO)
        available = total - locked
        if amount > available:
            return MSG_BALANCE.format(
                need=_fmt(amount), asset=asset, available=_fmt(max(available, ZERO))
            )
    return None


# --------------------------------------------------------------------------- timers


def _on_timer(tx: _Txn, item: TimerInput) -> None:
    draft = tx.account(item.account)
    if draft is None:
        return
    order = draft.orders.get(item.venue_order_id)
    if order is None:
        return  # closed meanwhile: a stale timer
    if item.kind == "cancel":
        if order.cancel_due_at == item.due:
            _cancel_now(tx, order)
        return
    if not order.accepted:
        return
    if item.kind == "activate":
        if order.due_at != item.due:
            return  # a stale timer (e.g. re-posted after a reload)
        _activate(tx, order)
    elif item.kind == "walk_deadline":
        if order.walk_deadline is not None and order.walk_deadline <= tx.now:
            reason = MSG_NO_FRESH_BOOK.format(seconds=tx.rules.config.snapshot_wait_s)
            _close(tx, order, OrderState.CANCELLED, reason)
            tx.place_done(order)


def _activate(tx: _Txn, order: PaperOrder) -> None:
    """The placement takes effect: an IOC walks the book; a post-only or GTC order checks for
    a crossing and rests (or ends the venue's way)."""
    if order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK):
        _walk_ioc(tx, order)
        return
    market = tx.market(order.symbol)
    book = market.book
    if book is None:
        if order.activate_on_book:
            return  # loaded after a restart: wait for the market's first live book
        _close(tx, order, OrderState.REJECTED, MSG_NO_BOOK.format(symbol=order.symbol))
        tx.place_done(order)
        return
    order = _clip_reduce_only(tx, order)
    if order is None:
        return
    estimate = best_opposite_estimate(order.side, book, market.print_evidence)
    crosses = estimate is not None and (
        order.price >= estimate if order.side == Side.BUY else order.price <= estimate
    )
    if crosses and order.post_only and estimate is not None:
        _post_only_crossed(tx, order, estimate)
        tx.place_done(order)
        return
    if crosses:
        # A plain GTC order (the engine sends none): take what crosses, rest the rest.
        order = _taker_walk(tx, order, book)
        if not order.live:
            tx.place_done(order)
            return
    _rest(tx, order)
    tx.place_done(order)


def _clip_reduce_only(tx: _Txn, order: PaperOrder) -> PaperOrder | None:
    """Lighter semantics: a reduce-only order's size is clipped to what the position can
    reduce; clipped to nothing it is rejected (None)."""
    if not order.reduce_only:
        return order
    if market_assets(tx.rules.venue, order.symbol).market_type != MarketType.PERP:
        return order
    draft = tx.account(order.account)
    position = draft.positions.get(order.symbol) if draft is not None else None
    room = reducible(position.size if position else ZERO, order.side)
    if room <= 0:
        _close(tx, order, OrderState.REJECTED, MSG_REDUCE_ONLY)
        tx.place_done(order)
        return None
    if order.remaining > room:
        clipped = replace(order, size=order.filled_size + room, updated_at=tx.now)
        tx.put_order(clipped)
        return clipped
    return order


def _post_only_crossed(tx: _Txn, order: PaperOrder, estimate: Decimal) -> None:
    """A crossing post-only order ends the way its venue ends it (§8.5). Binance's two
    products differ: spot post-only is a LIMIT_MAKER order, rejected with -2010 and never
    expired (the EXPIRED test hook is not used up by it); futures post-only is GTX, rejected
    with -5022, or EXPIRED through the test hook."""
    side = "ask" if order.side == Side.BUY else "bid"
    price = decimal_to_plain_str(estimate)
    venue = tx.rules.venue
    if venue == VenueId.LIGHTER:
        _close(tx, order, OrderState.CANCELLED, MSG_LIGHTER_CROSSED)
    elif venue == VenueId.HYPERLIQUID:
        _close(
            tx, order, OrderState.REJECTED, MSG_HYPERLIQUID_CROSSED.format(side=side, price=price)
        )
    elif (
        venue == VenueId.BINANCE
        and market_assets(venue, order.symbol).market_type == MarketType.SPOT
    ):
        reason = MSG_BINANCE_SPOT_CROSSED.format(side=side, price=price)
        _close(tx, order, OrderState.REJECTED, reason)
    elif venue == VenueId.BINANCE and tx.post_only_expired_left > 0:
        tx.post_only_expired_left -= 1
        _close(tx, order, OrderState.CANCELLED, MSG_BINANCE_EXPIRED)
    else:
        _close(tx, order, OrderState.REJECTED, MSG_BINANCE_CROSSED.format(side=side, price=price))


def _rest(tx: _Txn, order: PaperOrder) -> None:
    """The order starts resting now; its queue starts from a fresh book (§8.6)."""
    market = tx.market(order.symbol)
    state = OrderState.PARTIALLY_FILLED if order.filled_size > 0 else OrderState.RESTING
    live = replace(
        order,
        state=state,
        live_at=tx.now,
        updated_at=tx.now,
        activate_on_book=False,
        walk_deadline=None,
    )
    queued = start_queue(
        live.resting_view(),
        market.book,
        tx.rules.depth_cap,
        fresh_book_s=tx.rules.config.fresh_book_s,
    )
    live = replace(
        live,
        queue_ahead=queued.queue_ahead,
        queue_book_ts=queued.queue_book_ts,
        queue_wait_fresh=queued.queue_wait_fresh,
    )
    tx.put_order(live)
    tx.emit(order.account, live.to_order())


def _walk_ioc(tx: _Txn, order: PaperOrder, prints: list[Trade] | None = None) -> None:
    """An IOC takes effect: walk the book at or better than its limit; the rest is cancelled.
    On a snapshot-only book (Hyperliquid) it walks the first book received at or after its
    effective time, waiting up to ``snapshot_wait_s``; elsewhere the live book now.

    ``prints``: the print evidence the walk is adjusted by; None = the prints since the
    market's current book. ``_on_book`` passes the prints since the PREVIOUS book to an IOC
    that waited for the new one (§8.7)."""
    market = tx.market(order.symbol)
    book = market.book
    due = order.due_at or tx.now
    if tx.rules.snapshot_only:
        if book is None or book.received_at < due:
            if order.walk_deadline is None:
                deadline = due + timedelta(seconds=tx.rules.config.snapshot_wait_s)
                waiting = replace(order, walk_deadline=deadline)
                tx.put_order(waiting, persist=False)
                tx.timer(
                    deadline,
                    TimerInput("walk_deadline", order.account, order.venue_order_id, deadline),
                )
            return
    elif book is None:
        _close(tx, order, OrderState.CANCELLED, MSG_NO_LIVE_BOOK)
        tx.place_done(order)
        return
    clipped = _clip_reduce_only(tx, order)
    if clipped is None:
        return
    walked = _taker_walk(tx, clipped, book, prints)
    if walked.live:  # what the walk did not fill is cancelled (immediate or cancel)
        walked = _close(tx, walked, OrderState.CANCELLED, None)
    tx.place_done(walked)


def _taker_walk(
    tx: _Txn, order: PaperOrder, book: OrderBook, prints: list[Trade] | None = None
) -> PaperOrder:
    """Walk ``book`` for the order's remaining size at or better than its price, as taker
    fills, adjusted by ``prints`` (None = the prints since that book); record the impact
    (§8.7). Returns the order after its fills (still live unless fully filled)."""
    market = tx.market(order.symbol)
    if market.meta is None:
        return _close(tx, order, OrderState.CANCELLED, MSG_NO_RULES)
    impact = market.impact.copy()
    fills = walk_book_levels(
        order.side,
        order.price,
        order.remaining,
        book,
        prints if prints is not None else market.print_evidence,
        impact,
        market.meta.lot_size,
        tx.now,
    )
    book_side: Literal["bids", "asks"] = "bids" if order.side == Side.SELL else "asks"
    for fill in fills:
        impact.record(book_side, fill.level_price, fill.qty, fill.level_size, tx.now)
    tx.set_market(replace(tx.market(order.symbol), impact=impact))
    for fill in fills:
        order = _apply_fill(
            tx, order, fill.qty, fill.price, Liquidity.TAKER, None, emit_order=False
        )
        if not order.live:
            break
    # Every fill went out; the order event follows once its state is final here: filled now,
    # or (still live) when the caller rests or cancels the rest.
    if order.state == OrderState.FILLED:
        tx.emit(order.account, order.to_order())
    return order


# --------------------------------------------------------------------------- fills


def _apply_fill(
    tx: _Txn,
    order: PaperOrder,
    qty: Decimal,
    price: Decimal,
    liquidity: Liquidity,
    trade_id: str | None,
    *,
    emit_order: bool = True,
) -> PaperOrder:
    """One fill of ``qty`` at ``price``: fee, ledger, the fill row and event, the order's new
    state. A reduce-only fill never takes a position past zero: it is clipped to what the
    position can reduce, and an order with nothing left to reduce is cancelled."""
    rules, now = tx.rules, tx.now
    draft = tx.draft(order.account)
    assets = market_assets(rules.venue, order.symbol)
    position = draft.positions.get(order.symbol) or PositionState(symbol=order.symbol)
    if order.reduce_only and assets.market_type == MarketType.PERP:
        qty = min(qty, reducible(position.size, order.side))
        if qty <= 0:
            return _close(tx, order, OrderState.CANCELLED, MSG_REDUCE_ONLY_EMPTIED)
    rate = rules.fees[assets.market_type]
    fee = fee_amount(price, qty, rate.maker if liquidity == Liquidity.MAKER else rate.taker)
    effect = apply_fill(rules.venue, position, order.side, qty, price, fee)
    draft.positions[order.symbol] = replace(effect.position, updated_at=now)
    tx.positions_changed.add((order.account, order.symbol))
    for asset, delta in effect.balance_deltas.items():
        draft.balances[asset] = draft.balances.get(asset, ZERO) + delta
    tx.balance_touched.add(order.account)
    fill = PaperFill(
        venue=rules.venue,
        account=order.account,
        fill_id=tx.next_fill_id(draft),
        venue_order_id=order.venue_order_id,
        client_id=order.client_id,
        venue_client_id=order.venue_client_id,
        symbol=order.symbol,
        side=order.side,
        price=price,
        size=qty,
        fee=fee,
        fee_asset=assets.quote,
        liquidity=liquidity,
        trade_id=trade_id,
        ts=now,
    )
    tx.changes.fills.append(fill)
    draft.recent_fills.append(fill)
    with localcontext() as ctx:
        ctx.prec = 50
        filled = order.filled_size + qty
        notional = order.filled_notional + computed_notional(price, qty)
    state = OrderState.FILLED if filled >= order.size else OrderState.PARTIALLY_FILLED
    if order.accepted and state == OrderState.PARTIALLY_FILLED:
        state = OrderState.PENDING  # an IOC mid-walk: it is closed at the walk's end
    updated = replace(
        order,
        filled_size=filled,
        filled_notional=notional,
        state=state,
        updated_at=now,
        closed_at=now if state == OrderState.FILLED else order.closed_at,
    )
    tx.put_order(updated)
    # The fill goes out BEFORE the order update it causes (§8.12).
    tx.emit(order.account, fill.to_fill())
    if emit_order and updated.state != OrderState.PENDING:
        tx.emit(order.account, updated.to_order())
    return updated


def _close(tx: _Txn, order: PaperOrder, state: OrderState, reason: str | None) -> PaperOrder:
    """End an order (cancelled or rejected) keeping its fills; emit it."""
    if state == OrderState.REJECTED and order.filled_size > 0:
        state = OrderState.CANCELLED  # a partly filled order cannot be "rejected"
    closed = replace(
        order,
        state=state,
        reject_reason=reason if reason is not None else order.reject_reason,
        closed_at=tx.now,
        updated_at=tx.now,
        walk_deadline=None,
        activate_on_book=False,
    )
    tx.put_order(closed)
    tx.emit(order.account, closed.to_order())
    return closed


# --------------------------------------------------------------------------- cancels


def _cancel(tx: _Txn, item: CancelInput) -> None:
    rules = tx.rules
    draft = tx.account(item.account)
    if draft is None:
        error = ValueError(MSG_NO_ACCOUNT.format(account=item.account, venue=rules.name))
        tx.reply(item.ticket, error=error)
        return
    new_log, retry = _rate_check(draft.rate_log, RequestKind.CANCEL, rules, tx.ctx)
    if new_log is None:
        tx.reply(item.ticket, error=VenueRateLimited(retry, venue=rules.venue))
        return
    draft.rate_log = new_log
    order = None
    if item.venue_order_id is not None:
        order = draft.orders.get(item.venue_order_id)
    elif item.client_id is not None:
        order = next(
            (o for o in reversed(list(draft.orders.values())) if o.client_id == item.client_id),
            None,
        )
    if order is None or order.symbol != item.symbol:
        known = draft.base.find_order(client_id=item.client_id, venue_order_id=item.venue_order_id)
        detail = f"it is {known.state.value}" if known is not None else "unknown order"
        tx.reply(
            item.ticket,
            error=OrderNotOpen(
                rules.venue,
                item.symbol,
                client_id=item.client_id,
                venue_order_id=item.venue_order_id,
                detail=detail,
            ),
        )
        return
    _schedule_cancel(tx, order, tx.key_slot(draft, tx.now + rules.latency.cancel_delay))
    tx.reply(item.ticket, None, at=tx.now + rules.latency.ack_delay)


def _schedule_cancel(tx: _Txn, order: PaperOrder, due: datetime) -> None:
    """Accept a cancel now; it takes effect at ``due``: after the cancel latency, and on a
    per-key queue not before the account's earlier transactions (``_Txn.key_slot``). An
    earlier pending cancel of the same order keeps its time."""
    if order.cancel_due_at is not None and order.cancel_due_at <= due:
        return
    updated = replace(order, cancel_due_at=due, updated_at=tx.now)
    tx.put_order(updated)
    tx.timer(due, TimerInput("cancel", order.account, order.venue_order_id, due))


def _cancel_all(tx: _Txn, item: CancelAllInput) -> None:
    rules = tx.rules
    draft = tx.account(item.account)
    if draft is None:
        error = ValueError(MSG_NO_ACCOUNT.format(account=item.account, venue=rules.name))
        tx.reply(item.ticket, error=error)
        return
    new_log, retry = _rate_check(draft.rate_log, RequestKind.CANCEL_ALL, rules, tx.ctx)
    if new_log is None:
        tx.reply(item.ticket, error=VenueRateLimited(retry, venue=rules.venue))
        return
    draft.rate_log = new_log
    targets = [o for o in draft.orders.values() if item.symbol is None or o.symbol == item.symbol]
    due = tx.key_slot(draft, tx.now + rules.latency.cancel_delay)  # one transaction for all
    for order in targets:
        _schedule_cancel(tx, order, due)
    tx.reply(item.ticket, len(targets), at=tx.now + rules.latency.ack_delay)


def _cancel_now(tx: _Txn, order: PaperOrder) -> None:
    """A cancel takes effect: the order (still open or accepted) is cancelled, keeping what
    filled. One cancelled before activation ends its place call too."""
    was_accepted = order.accepted
    closed = _close(tx, order, OrderState.CANCELLED, order.reject_reason)
    if was_accepted:
        tx.place_done(closed)


# --------------------------------------------------------------------------- market data


def _on_book(tx: _Txn, item: BookInput) -> None:
    book = item.book
    market = tx.market(book.symbol)
    # The prints since the PREVIOUS book (or since it was invalidated). The new book starts
    # with none of its own, but on a snapshot-only venue an IOC that waited for it walks it
    # with these (§8.7, D-137): taker prints before the IOC's effective time prove which bids
    # (asks) were swept then, and those that arrived while it waited still adjust its prices.
    # A snapshot that shows the levels back (a wick that recovered) never hides that. A live
    # diff book (Binance, Lighter) already reflects the prints before it: its walks (an IOC
    # loaded after a restart) use only the prints since the new book.
    kept = market.prints.evidence() if tx.rules.snapshot_only else None
    impact = market.impact.copy()
    impact.on_book(book, tx.now)
    tx.set_market(
        replace(
            market,
            book=book,
            prints=NO_PRINTS,
            impact=impact,
            meta=item.meta if item.meta is not None else market.meta,
        )
    )
    depth = tx.rules.depth_cap
    for name in tx.accounts_with_orders_on(book.symbol):
        draft = tx.draft(name)
        for order in list(draft.orders.values()):
            if order.symbol != book.symbol:
                continue
            if order.open:
                view = update_queue(order.resting_view(), book, depth)
                changed = (
                    view.queue_ahead != order.queue_ahead
                    or view.queue_wait_fresh != order.queue_wait_fresh
                )
                updated = replace(
                    order,
                    queue_ahead=view.queue_ahead,
                    queue_book_ts=view.queue_book_ts,
                    queue_wait_fresh=view.queue_wait_fresh,
                )
                # Only a change of the queue itself is committed: queue_book_ts alone moves
                # with every book and is refreshed with the next write of the order (a stale
                # value after a restart is harmless: prints before the start never count).
                tx.put_order(updated, persist=changed, affects_balance=False)
            elif (
                order.accepted
                and order.activate_on_book
                and order.time_in_force not in (TimeInForce.IOC, TimeInForce.FOK)
                and (order.due_at is None or order.due_at <= tx.now)
            ):
                # Accepted before a restart and due already: it reached the venue, and this
                # is the market's first live book since (§8.14). Not before its due time.
                _activate(tx, order)
            elif _walks_this_book(tx, order, book):
                _walk_ioc(tx, order, kept)


def _walks_this_book(tx: _Txn, order: PaperOrder, book: OrderBook) -> bool:
    """Does the accepted IOC ``order`` walk ``book`` now?

    - It waits for a book received at or after its effective time (``walk_deadline`` set: a
      snapshot-only venue, or an IOC loaded after a restart), and this is one.
    - Or, on a snapshot-only venue, its effective time has come by this book but its
      activation has not run yet (the timer is still queued behind this book). It walks this
      book now, with the prints since the previous one: walking it later would lose them."""
    if not order.accepted or order.time_in_force not in (TimeInForce.IOC, TimeInForce.FOK):
        return False
    if order.walk_deadline is not None:
        return book.received_at >= (order.due_at or book.received_at)
    due = order.due_at
    return tx.rules.snapshot_only and due is not None and due <= book.received_at and due <= tx.now


def _on_book_invalid(tx: _Txn, item: BookInvalidInput) -> None:
    """The hub says the book is gone (a resync, a disconnect, or no listener feeds it any
    more): it is never used again. On a snapshot-only venue its prints stay while an IOC on
    this market is accepted and still to walk: they prove what was swept before its effective
    time and still adjust its walk on the next book (§8.7). Otherwise they go with the book
    (a live diff book walks only the prints since the next book, which reflects the older
    ones), even when the book is already gone: prints kept for an IOC that has ended since
    (say with no fresh book) must not price a later walk."""
    market = tx.markets.get(item.symbol)
    if market is None:
        return
    walk_pending = tx.rules.snapshot_only and any(
        order.accepted and order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK)
        for order in tx.old.live_orders_on(item.symbol)
    )
    prints = market.prints if walk_pending else NO_PRINTS
    if market.book is None and prints is market.prints:
        return  # nothing to drop
    tx.set_market(replace(market, book=None, prints=prints))


def _on_trade(tx: _Txn, item: TradeInput) -> None:
    trade = item.trade
    market = tx.market(trade.symbol)
    if item.meta is not None and market.meta is None:
        market = replace(market, meta=item.meta)
    if not print_is_new(
        trade,
        started_at=tx.old.started_at,
        hwm_ts=market.hwm_ts,
        hwm_trade_ids=market.hwm_trade_ids,
    ):
        tx.set_market(market)
        return
    prints = market.prints.add(trade, item.received_at, tx.rules.config.prints_kept)
    if market.hwm_ts is None or trade.ts > market.hwm_ts:
        hwm_ts, ids = trade.ts, ((trade.trade_id,) if trade.trade_id else ())
    else:  # trade.ts == hwm_ts (print_is_new refused anything older)
        hwm_ts, ids = market.hwm_ts, (*market.hwm_trade_ids, trade.trade_id or "")
    market = replace(market, prints=prints, hwm_ts=hwm_ts, hwm_trade_ids=ids, hwm_dirty=True)
    tx.set_market(market)
    if market.meta is None:
        tx.warn(f"{trade.symbol}: a print arrived before the market's rules; not matched")
        return
    by_key: dict[str, PaperOrder] = {}
    for name in tx.accounts_with_orders_on(trade.symbol):
        draft = tx.draft(name)
        for order in draft.orders.values():
            if order.open and order.symbol == trade.symbol:
                by_key[order.key] = order
    if not by_key:
        return
    results = match_trade(
        trade,
        item.received_at,
        [order.resting_view() for order in by_key.values()],
        market.meta.lot_size,
        print_margin=timedelta(milliseconds=tx.rules.config.print_margin_ms),
        mode=tx.rules.config.match_mode,
    )
    for result in results:
        order = by_key[result.key]
        if result.queue_ahead != order.queue_ahead:
            order = replace(order, queue_ahead=result.queue_ahead)
            tx.put_order(order, affects_balance=False)
        if result.fill_qty > 0:
            _apply_fill(tx, order, result.fill_qty, order.price, Liquidity.MAKER, trade.trade_id)
    tx.touch_market(trade.symbol)


# --------------------------------------------------------------------------- funding


def _on_funding(tx: _Txn, item: FundingInput) -> None:
    """Remember the rates seen; record every funding time that has passed (§8.11)."""
    now = tx.now
    seen = {symbol: dict(times) for symbol, times in tx.funding_seen.items()}
    unread: list[FundingObservation] = []
    for obs in item.observations:
        if obs.funding_time >= now:  # a rate for a funding time still to come
            seen.setdefault(obs.symbol, {})[obs.funding_time] = FundingSeen(
                funding_time=obs.funding_time, rate=obs.rate, mark=obs.mark, seen_at=now
            )
        elif obs.funding_time not in seen.get(obs.symbol, {}):
            unread.append(obs)  # already passed, and no rate for it was read before it
    done = set(tx.funding_done)
    venue = tx.rules.venue
    applied = funding_applied(venue)
    _check_missed_funding(tx, item, seen, done, applied)
    _check_unread_funding(tx, unread, done, applied)
    for symbol in sorted(seen):
        if market_assets(venue, symbol).market_type != MarketType.PERP:
            continue
        for funding_time in sorted(seen[symbol]):
            if funding_time > now:
                continue
            record = seen[symbol][funding_time]
            for name in tx.all_accounts():
                key = (name, symbol, funding_time)
                if key in done:
                    continue
                draft = tx.draft(name)
                position = draft.positions.get(symbol)
                if position is None:
                    continue
                done.add(key)
                fills = [(f.side, f.size, f.ts) for f in draft.recent_fills if f.symbol == symbol]
                size_then = size_at(position.size, fills, funding_time)
                if size_then == 0:
                    continue
                if not record.fresh_for() or record.mark is None:
                    tx.warn(
                        f"Paper funding not recorded for {symbol} at "
                        f"{funding_time.isoformat()}: no fresh rate"
                    )
                    continue
                amount = funding_amount(size_then, record.mark, record.rate)
                if applied:
                    position = replace(
                        position, funding_pnl=position.funding_pnl + amount, updated_at=now
                    )
                    settle = market_assets(venue, symbol).quote
                    draft.balances[settle] = draft.balances.get(settle, ZERO) + amount
                    tx.balance_touched.add(name)
                else:
                    position = replace(
                        position,
                        funding_estimate=position.funding_estimate + amount,
                        updated_at=now,
                    )
                draft.positions[symbol] = position
                tx.positions_changed.add((name, symbol))
                tx.changes.funding.append(
                    PaperFundingRecord(
                        venue=venue,
                        account=name,
                        symbol=symbol,
                        funding_time=funding_time,
                        rate=record.rate,
                        mark=record.mark,
                        position_size=size_then,
                        payment=amount,
                        applied=applied,
                        created_at=now,
                    )
                )
        # Forget funding times long gone.
        for funding_time in [t for t in seen[symbol] if t < now - FUNDING_SEEN_KEPT]:
            del seen[symbol][funding_time]
    tx.funding_seen = {symbol: times for symbol, times in seen.items() if times}
    tx.funding_done = frozenset(key for key in done if key[2] >= now - FUNDING_DONE_KEPT)


def _check_missed_funding(
    tx: _Txn,
    item: FundingInput,
    seen: Mapping[str, Mapping[datetime, FundingSeen]],
    done: set[tuple[str, str, datetime]],
    applied: bool,
) -> None:
    """The first rate seen for a market since this state was loaded (a start or a halt
    reload): was the funding time before it charged?

    A funding time ``T`` is only recorded when the venue was running across it (the rate is
    remembered in memory). One that passed while the engine was stopped, or while the venue was
    halted with no rate seen before, is never charged: on a venue whose funding is APPLIED
    (Binance), every position open at ``T`` gets one alert saying so, instead of a silent gap.
    Only ``T`` within ``FUNDING_DONE_KEPT`` is checked (older ones cannot be told from recorded
    ones: the store reloads that far back)."""
    if not applied:
        return  # Hyperliquid, Lighter: only an estimate is ever kept, nothing is missing
    now = tx.now
    checked = set(tx.funding_checked)
    for obs in item.observations:
        if obs.symbol in checked:
            continue
        checked.add(obs.symbol)
        if obs.interval_hours is None or obs.interval_hours <= 0:
            continue
        previous = obs.funding_time - timedelta(hours=obs.interval_hours)
        if previous > now or previous < now - FUNDING_DONE_KEPT:
            continue
        if previous in seen.get(obs.symbol, {}):
            continue  # its rate was seen in time: recorded the usual way
        for name in tx.all_accounts():
            key = (name, obs.symbol, previous)
            if key in done:
                continue
            draft = tx.draft(name)
            position = draft.positions.get(obs.symbol)
            if position is None:
                continue
            fills = [(f.side, f.size, f.ts) for f in draft.recent_fills if f.symbol == obs.symbol]
            size_then = size_at(position.size, fills, previous)
            if size_then == 0:
                continue
            done.add(key)  # said once per (account, market, funding time)
            _alert_funding_missed(tx, name, obs.symbol, previous, size_then, MSG_FUNDING_MISSED)
    tx.funding_checked = frozenset(checked)


def _check_unread_funding(
    tx: _Txn,
    unread: list[FundingObservation],
    done: set[tuple[str, str, datetime]],
    applied: bool,
) -> None:
    """Readings for a funding time ``T`` that has already passed, with no rate for ``T`` read
    before it: the market was not followed when ``T`` came (say a position opened between two
    funding jobs, just before ``T``, on a market nothing else held), or the hub's ticker had
    no rate then. ``T`` cannot be charged: its rate was not seen in time, and inventing one
    would be a silent fiction in the paper PnL. So on a venue whose funding is applied
    (Binance) every position open at ``T`` gets one ``paper_funding_missed`` warning instead
    of a silent gap. A recorded funding time is in ``done`` and is never reported."""
    if not applied:
        return  # Hyperliquid, Lighter: only an estimate is ever kept, nothing is missing
    venue = tx.rules.venue
    for obs in unread:
        if market_assets(venue, obs.symbol).market_type != MarketType.PERP:
            continue
        for name in tx.all_accounts():
            key = (name, obs.symbol, obs.funding_time)
            if key in done:
                continue
            draft = tx.draft(name)
            position = draft.positions.get(obs.symbol)
            if position is None:
                continue
            done.add(key)  # looked at once per (account, market, funding time)
            fills = [(f.side, f.size, f.ts) for f in draft.recent_fills if f.symbol == obs.symbol]
            size_then = size_at(position.size, fills, obs.funding_time)
            if size_then == 0:
                continue
            _alert_funding_missed(
                tx, name, obs.symbol, obs.funding_time, size_then, MSG_FUNDING_UNREAD
            )


def _alert_funding_missed(
    tx: _Txn, account: str, symbol: str, funding_time: datetime, size: Decimal, template: str
) -> None:
    """One ``paper_funding_missed`` warning (logged and alerted) for one account, market and
    funding time that was not charged."""
    detail = template.format(
        venue=tx.rules.name,
        symbol=symbol,
        time=funding_time.strftime("%Y-%m-%d %H:%M"),
        size=_fmt(size),
    )
    tx.warn(detail)
    tx.alert(
        PaperAlert(
            kind="paper_funding_missed",
            severity="warning",
            title=f"Paper funding missed: {tx.rules.name} {symbol}",
            detail=detail,
            key=f"paper_funding_missed:{tx.rules.venue.value}:{account}:{symbol}:"
            f"{funding_time.isoformat()}",
        )
    )
