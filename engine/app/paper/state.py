"""The paper venue's state: immutable snapshots, replaced as a whole by each worker step.

Why immutable (D-109): every input is processed as ``new_state = step(state, input)`` on a
copy; the change is committed to the database; only then does the worker swap the new state in
and emit its events. A step that fails, or a commit that fails, leaves the old state exactly as
it was, so memory, the store and the order manager never disagree. "Changing" a record here
always means building a new one (``dataclasses.replace``).

The pieces:

- ``PaperOrder``: one order as the paper venue sees it (a row of ``paper_orders``, plus two
  memory-only flags used after a restart).
- ``PaperFill``: one fill (a row of ``paper_fills``).
- ``PaperAccount``: balances, positions, orders and the request log of the account's rate
  windows (in memory only: a restart starts with empty windows, like a new connection).
- ``PaperMarket``: the latest book, the prints since it (``PrintsSince``), the high-water mark
  of matched prints (persisted) and the market impact of our taker walks (in memory only).
- ``PaperVenueState``: all of the above for one venue, plus the funding bookkeeping.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal, localcontext

from app.domain.enums import Liquidity, OrderState, OrderType, Side, TimeInForce, VenueId
from app.domain.models import Fill, MarketMeta, Order, OrderBook, Trade
from app.paper.funding import FundingSeen
from app.paper.impact import ImpactMemory
from app.paper.ledger import PositionState, ReservingOrder, average_price
from app.paper.matching import RestingOrder

__all__ = [
    "LIVE_STATES",
    "NO_PRINTS",
    "OPEN_STATES",
    "PaperAccount",
    "PaperFill",
    "PaperFundingRecord",
    "PaperMarket",
    "PaperOrder",
    "PaperVenueState",
    "PrintsSince",
    "order_key",
]

ZERO = Decimal("0")
# Resting at the venue (they can fill).
OPEN_STATES = frozenset({OrderState.RESTING, OrderState.PARTIALLY_FILLED})
# Accepted and not yet active (pending), or resting: "open or accepted" in the contract.
LIVE_STATES = frozenset({OrderState.PENDING, *OPEN_STATES})


def order_key(account: str, venue_order_id: str) -> str:
    """The matcher's key for an order: unique across the venue's accounts."""
    return f"{account}/{venue_order_id}"


@dataclass(frozen=True)
class PaperOrder:
    venue: VenueId
    account: str
    venue_order_id: str
    client_id: str | None
    venue_client_id: str | None
    symbol: str
    side: Side
    time_in_force: TimeInForce
    post_only: bool
    reduce_only: bool
    price: Decimal
    size: Decimal
    state: OrderState
    accepted_at: datetime
    updated_at: datetime
    filled_size: Decimal = ZERO
    # Σ price × size of the fills (exact), for the average fill price. Not stored: a reload
    # recomputes it from the order's fills.
    filled_notional: Decimal = ZERO
    reject_reason: str | None = None
    queue_ahead: Decimal | None = None
    queue_book_ts: datetime | None = None
    queue_wait_fresh: bool = False
    due_at: datetime | None = None  # when the placement takes effect (activation / walk)
    live_at: datetime | None = None  # when it started resting
    cancel_due_at: datetime | None = None  # when an accepted cancel takes effect
    closed_at: datetime | None = None
    # Memory only, set when an order is loaded after a restart: an accepted order whose
    # activation was due while the engine was down activates on its market's first live book
    # (it reached the venue before the crash) instead of being refused for having no book.
    activate_on_book: bool = False
    # Memory only: an IOC on a snapshot-only book waits until then for a fresh book (§8.7).
    walk_deadline: datetime | None = None

    @property
    def key(self) -> str:
        return order_key(self.account, self.venue_order_id)

    @property
    def accepted(self) -> bool:
        """Accepted but not active yet (``pending``)."""
        return self.state == OrderState.PENDING

    @property
    def open(self) -> bool:
        """Resting: it can fill."""
        return self.state in OPEN_STATES

    @property
    def live(self) -> bool:
        """Open or accepted: it counts for caps and reservations and can still be cancelled."""
        return self.state in LIVE_STATES

    @property
    def remaining(self) -> Decimal:
        return self.size - self.filled_size

    @property
    def avg_fill_price(self) -> Decimal | None:
        if self.filled_size <= 0:
            return None
        with localcontext() as ctx:  # one rounding rule for every average (D-135)
            ctx.prec = 50
            return average_price(self.filled_notional / self.filled_size)

    def to_order(self) -> Order:
        """The order as the venue reports it to the order manager."""
        return Order(
            client_id=self.client_id,
            venue=self.venue,
            account=self.account,
            symbol=self.symbol,
            side=self.side,
            order_type=OrderType.LIMIT,
            time_in_force=self.time_in_force,
            price=self.price,
            size=self.size,
            filled_size=self.filled_size,
            avg_fill_price=self.avg_fill_price,
            state=self.state,
            post_only=self.post_only,
            reduce_only=self.reduce_only,
            venue_order_id=self.venue_order_id,
            venue_client_id=self.venue_client_id,
            reject_reason=self.reject_reason,
            created_at=self.accepted_at,
            updated_at=self.updated_at,
        )

    def resting_view(self) -> RestingOrder:
        """What the matcher needs (only for an open order)."""
        if self.live_at is None:  # pragma: no cover - an open order always has live_at
            raise ValueError(f"{self.venue_order_id} is not live")
        return RestingOrder(
            key=self.key,
            side=self.side,
            price=self.price,
            remaining=self.remaining,
            queue_ahead=self.queue_ahead,
            queue_book_ts=self.queue_book_ts,
            queue_wait_fresh=self.queue_wait_fresh,
            live_at=self.live_at,
        )

    def reserving(self) -> ReservingOrder:
        return ReservingOrder(
            symbol=self.symbol,
            side=self.side,
            price=self.price,
            remaining=self.remaining,
            reduce_only=self.reduce_only,
        )


@dataclass(frozen=True)
class PaperFill:
    venue: VenueId
    account: str
    fill_id: str
    venue_order_id: str
    client_id: str | None
    venue_client_id: str | None
    symbol: str
    side: Side
    price: Decimal
    size: Decimal
    fee: Decimal
    fee_asset: str
    liquidity: Liquidity
    trade_id: str | None  # the print that caused it; None for a taker walk
    ts: datetime

    def to_fill(self) -> Fill:
        return Fill(
            fill_id=self.fill_id,
            venue=self.venue,
            account=self.account,
            symbol=self.symbol,
            side=self.side,
            price=self.price,
            size=self.size,
            fee=self.fee,
            fee_asset=self.fee_asset,
            liquidity=self.liquidity,
            client_id=self.client_id,
            venue_client_id=self.venue_client_id,
            venue_order_id=self.venue_order_id,
            ts=self.ts,
        )


@dataclass(frozen=True)
class PaperFundingRecord:
    """One funding time of one position (a row of ``paper_funding``)."""

    venue: VenueId
    account: str
    symbol: str
    funding_time: datetime
    rate: Decimal
    mark: Decimal
    position_size: Decimal
    payment: Decimal
    applied: bool  # True = credited (Binance); False = an estimate (Hyperliquid, Lighter)
    created_at: datetime


@dataclass(frozen=True)
class PaperAccount:
    venue: VenueId
    account: str
    starting_balance: Decimal
    created_at: datetime
    reset_at: datetime | None
    next_order_seq: int  # the next paper-{venue}-{seq} order id (never reused)
    next_fill_seq: int
    balances: Mapping[str, Decimal]  # asset -> total
    locked: Mapping[str, Decimal]  # asset -> reserved (recomputed after every step)
    positions: Mapping[str, PositionState]  # symbol -> position
    # venue_order_id -> order: every live (open or accepted) order.
    orders: Mapping[str, PaperOrder]
    # venue_order_id -> order: the most recent closed orders (bounded; the store keeps all of
    # them, and get_order falls back to it).
    closed: Mapping[str, PaperOrder] = field(default_factory=dict)
    # The newest fills (for funding's size at a funding time).
    recent_fills: tuple[PaperFill, ...] = ()
    # The rate windows' request log, window name -> ((time in seconds, units), ...): in memory
    # only (a restart starts with empty windows, like a new connection).
    rate_log: Mapping[str, tuple[tuple[float, int], ...]] = field(default_factory=dict)
    # Venues that queue every transaction of an API key in order (Lighter; one key per account
    # here): the time the key's last accepted transaction takes effect. A later place, cancel
    # or cancel-all cannot take effect before it. Memory only: a load derives it from the
    # stored due_at / cancel_due_at of the live orders.
    key_free_at: datetime | None = None

    def live_orders(self, symbol: str | None = None) -> list[PaperOrder]:
        """Open and accepted orders, oldest first (optionally of one market)."""
        return [
            order
            for order in self.orders.values()
            if order.live and (symbol is None or order.symbol == symbol)
        ]

    def find_order(
        self, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> PaperOrder | None:
        """An order kept in memory (live first, then recently closed), by venue order id or
        client id."""
        if venue_order_id is not None:
            order = self.orders.get(venue_order_id) or self.closed.get(venue_order_id)
            if order is not None or client_id is None:
                return order
        if client_id is not None:
            for pool in (self.orders, self.closed):
                for order in reversed(list(pool.values())):
                    if order.client_id == client_id:
                        return order
        return None

    def available(self, asset: str) -> Decimal:
        """``total − locked`` (locked includes the 1x margin of open perp positions)."""
        return self.balances.get(asset, ZERO) - self.locked.get(asset, ZERO)


def _edge_print(edge: Trade | None, trade: Trade, *, lowest: bool) -> Trade:
    """The extreme print of one taker side (the lowest price when ``lowest``, else the
    highest), its size the TOTAL printed at that price so far."""
    if edge is None or (trade.price < edge.price if lowest else trade.price > edge.price):
        return trade
    if trade.price == edge.price:
        with localcontext() as ctx:  # sizes are exact; keep the sum exact too
            ctx.prec = 50
            total = edge.size + trade.size
        return edge.model_copy(update={"size": total})
    return edge


def _far_print(far: Trade | None, trade: Trade, *, lowest: bool) -> Trade:
    """The other extreme of one taker side: only its price is ever read."""
    if far is None or (trade.price < far.price if lowest else trade.price > far.price):
        return trade
    return far


@dataclass(frozen=True)
class PrintsSince:
    """The taker prints received since a market's latest book (contract §8.6, §8.7).

    ``recent`` holds the newest ``prints_kept`` of them with their receive times (for display
    and tests). What a post-only crossing check or a taker walk reads from the prints
    (``best_opposite_estimate``, ``levels_after_prints``, ``walk_book_levels``) is only their
    extremes: the lowest and the highest taker-SELL price, the highest and the lowest taker-BUY
    price, and the total size printed at the lowest SELL and at the highest BUY price. Those are
    kept EXACTLY here, however many prints arrive. In a long burst (a crash on a 5 s snapshot)
    the lowest print would otherwise fall out of ``recent``, and a stop exit would be priced
    above where the market really traded. ``evidence()`` is at most four trades that give
    those functions the same answers as every print since the book would."""

    recent: tuple[tuple[Trade, datetime], ...] = ()
    sell_low: Trade | None = None  # the lowest taker SELL; size = all SELL size at that price
    sell_high: Trade | None = None  # the highest taker SELL (price only)
    buy_high: Trade | None = None  # the highest taker BUY; size = all BUY size at that price
    buy_low: Trade | None = None  # the lowest taker BUY (price only)

    def __bool__(self) -> bool:
        return self.sell_low is not None or self.buy_high is not None

    def add(self, trade: Trade, received_at: datetime, keep: int) -> PrintsSince:
        """These prints plus ``trade`` (``recent`` trimmed to the newest ``keep``)."""
        recent = (*self.recent, (trade, received_at))[-keep:]
        if Side(trade.side) == Side.SELL:
            return replace(
                self,
                recent=recent,
                sell_low=_edge_print(self.sell_low, trade, lowest=True),
                sell_high=_far_print(self.sell_high, trade, lowest=False),
            )
        return replace(
            self,
            recent=recent,
            buy_high=_edge_print(self.buy_high, trade, lowest=False),
            buy_low=_far_print(self.buy_low, trade, lowest=True),
        )

    def evidence(self) -> list[Trade]:
        """At most four trades equivalent, for the crossing check and the walks, to every print
        since the book: each side's edge print (with the total size at its price) and, when its
        price differs, the side's other extreme."""
        out: list[Trade] = []
        for edge, far in ((self.sell_low, self.sell_high), (self.buy_high, self.buy_low)):
            if edge is None:
                continue
            out.append(edge)
            if far is not None and far.price != edge.price:
                out.append(far)
        return out


NO_PRINTS = PrintsSince()


@dataclass(frozen=True)
class PaperMarket:
    symbol: str
    meta: MarketMeta | None = None
    book: OrderBook | None = None  # the latest live book (None after on_book_invalid)
    # The prints received since that book (the newest prints_kept with their receive times,
    # and their extremes exactly). After an invalid book they are kept only while an IOC there
    # is still to walk (exchange._on_book_invalid).
    prints: PrintsSince = NO_PRINTS
    hwm_ts: datetime | None = None  # the newest matched print's venue time
    hwm_trade_ids: tuple[str, ...] = ()  # the trade ids matched at exactly hwm_ts
    hwm_dirty: bool = False  # changed since it was last stored
    impact: ImpactMemory = field(default_factory=ImpactMemory)

    @property
    def print_trades(self) -> list[Trade]:
        """The newest prints since the book (at most ``prints_kept``), oldest first."""
        return [trade for trade, _received in self.prints.recent]

    @property
    def print_evidence(self) -> list[Trade]:
        """What the crossing check and the taker walks read: ``PrintsSince.evidence``."""
        return self.prints.evidence()


@dataclass(frozen=True)
class PaperVenueState:
    venue: VenueId
    started_at: datetime  # the broker's start: prints before it never fill
    accounts: Mapping[str, PaperAccount]
    markets: Mapping[str, PaperMarket] = field(default_factory=dict)
    # symbol -> funding time -> the latest rate seen for it before it (in memory only).
    funding_seen: Mapping[str, Mapping[datetime, FundingSeen]] = field(default_factory=dict)
    # (account, symbol, funding time) already recorded, or skipped for a stale rate, or
    # reported as missed.
    funding_done: frozenset[tuple[str, str, datetime]] = frozenset()
    # Symbols whose previous funding time was checked for a miss since this state was loaded
    # (memory only: a restart or a halt reload checks again).
    funding_checked: frozenset[str] = frozenset()
    # Test hook (Binance): the next n post-only crossings end cancelled with EXPIRED.
    post_only_expired_left: int = 0

    def live_orders_on(self, symbol: str) -> list[PaperOrder]:
        """Every open or accepted order on ``symbol``, across the venue's accounts."""
        return [
            order
            for account in self.accounts.values()
            for order in account.orders.values()
            if order.symbol == symbol
        ]

    def markets_with_live_orders(self) -> set[str]:
        return {
            order.symbol for account in self.accounts.values() for order in account.orders.values()
        }
