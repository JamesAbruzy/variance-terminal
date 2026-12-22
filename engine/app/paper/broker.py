"""The paper broker: builds and runs the paper venues (Phase 4 contract §8.1).

One ``PaperBroker`` per engine. For every venue the market data hub serves (and that has a
paper venue: Hyperliquid, Lighter, Binance) it runs one serial worker (``worker.py``) holding
that venue's paper accounts (account ``main``), and hands out one ``PaperVenueAdapter`` per
(venue, account), each with the engine's ``PaperPermit``.

It also keeps the paper venues fed: a market listener on the hub (``add_market_listener``,
every book and print, unthrottled, D-128) for every market a holder needs (a running grid:
``ensure_market(venue, symbol, "grid:3")``) or that has an open or accepted paper order, so the
orders of a grid switched off, or of a deleted one, keep activating and filling. A listener the
hub refused is retried every few seconds. When a market's listener goes, the paper venue drops
that market's book at once: nothing could tell it about a disconnect or a move any more.

Read-only views for the API: ``account_view`` / ``accounts`` (balances, positions, equity,
funding, the rate budget), ``halted`` (venue -> why), and ``reset`` (§8.15).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from app.core.clock import Clock
from app.core.config import LighterAccountTier, Settings
from app.core.scheduler import Scheduler
from app.domain.enums import MarketType, VenueId
from app.domain.models import OrderBook, RateLimitBudget, Trade
from app.domain.symbols import normalize_symbol
from app.engine.market_data.listeners import ListenerHandle, MarketView
from app.orders.limits import rate_limit_spec, venue_order_caps
from app.orders.types import AlertSink
from app.paper.adapter import PaperVenueAdapter, paper_adapter_class
from app.paper.config import (
    DEFAULT_LATENCY_MS,
    PAPER_COLLATERAL,
    PAPER_VENUES,
    SNAPSHOT_ONLY_BOOK_VENUES,
    PaperConfig,
)
from app.paper.exchange import (
    BookInput,
    BookInvalidInput,
    TradeInput,
    VenueRules,
    rate_budget,
)
from app.paper.fees import log_fee_overrides, paper_fee
from app.paper.funding import funding_applied, funding_note
from app.paper.latency import paper_latency
from app.paper.ledger import equity_usd, market_assets, unrealized_pnl
from app.paper.state import PaperAccount, PaperVenueState
from app.paper.store import PaperStore, SqlPaperStore
from app.paper.worker import PaperResetRefused, PaperVenueWorker, ResetJob
from app.venues.base import MAIN_ACCOUNT, AdapterKey, PaperPermit
from app.venues.common.link import describe_error
from app.venues.common.logthrottle import ThrottledLog
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "ORDERS_HOLDER",
    "PaperAccountView",
    "PaperBalanceView",
    "PaperBroker",
    "PaperPositionView",
    "PaperResetRefused",
    "PaperResetReport",
]

ORDERS_HOLDER = "orders"  # the broker's own hold on a market with open or accepted orders
LISTENER_RETRY_S = 5.0  # how often a refused market listener is tried again
# The reason of the invalid book posted when the paper venue stops listening to a market.
LISTENER_RELEASED = "listener released"
ZERO = Decimal("0")
CENT = Decimal("0.01")
MSG_LOW_LATENCY = (
    "PAPER_LATENCY_MS is %d ms, below its %d ms default: paper cancels and maker activations "
    "will look faster than live (set it to at least half the venue ping measured from the VPS)."
)
MSG_RESET_HALTED = "Paper venue {name} is halted: {reason}."


# --------------------------------------------------------------------------- views


@dataclass(frozen=True)
class PaperBalanceView:
    asset: str
    total: Decimal
    available: Decimal  # total - locked
    locked: Decimal  # reserved by open orders, plus the 1x margin of open perp positions


@dataclass(frozen=True)
class PaperPositionView:
    symbol: str
    market_type: MarketType
    size: Decimal
    entry_price: Decimal | None
    mark_price: Decimal | None
    unrealised_pnl: Decimal | None
    realised_pnl: Decimal
    funding_pnl: Decimal
    funding_estimate_usd: Decimal
    funding_simulated: bool  # True = funding is credited (Binance)
    funding_note: str | None
    fees_paid: Decimal


@dataclass(frozen=True)
class PaperAccountView:
    """One paper account for the API (``PaperAccountOut`` in the contract, §11.4)."""

    venue: VenueId
    account: str
    starting_balance: Decimal
    reset_at: datetime | None
    halted: str | None
    balances: tuple[PaperBalanceView, ...]
    positions: tuple[PaperPositionView, ...]
    equity_usd: Decimal
    equity_note: str | None
    realised_pnl_usd: Decimal
    unrealised_pnl_usd: Decimal
    funding_pnl_usd: Decimal
    funding_estimate_usd: Decimal
    fees_usd: Decimal
    rate_budget: RateLimitBudget


@dataclass(frozen=True)
class PaperResetReport:
    venues: tuple[VenueId, ...]
    equity_before_usd: Decimal
    realized_before_usd: Decimal


def _usd(value: Decimal) -> str:
    """ "-$0.01" for display in a note (cents, half-even)."""
    cents = abs(value).quantize(CENT, rounding=ROUND_HALF_EVEN)
    return f"{'-' if value < 0 else ''}${cents}"


# --------------------------------------------------------------------------- market feed


class _Feed:
    """The broker's MarketListener for one venue: every input goes straight into the venue
    worker's queue (it never blocks the hub)."""

    def __init__(self, worker: PaperVenueWorker) -> None:
        self._worker = worker

    def on_book(self, book: OrderBook) -> None:
        self._worker.post(BookInput(book))

    def on_trade(self, trade: Trade, received_at: datetime) -> None:
        self._worker.post(TradeInput(trade, received_at))

    def on_book_invalid(self, venue: VenueId, symbol: str, reason: str) -> None:
        self._worker.post(BookInvalidInput(symbol, reason))


# --------------------------------------------------------------------------- the broker


class PaperBroker:
    def __init__(
        self,
        *,
        settings: Settings,
        config: PaperConfig,
        market: MarketView,
        sessionmaker: Any,
        clock: Clock,
        scheduler: Scheduler,
        alerts: AlertSink,
        store: PaperStore | None = None,
    ) -> None:
        self._settings = settings
        self.config = config
        self._market = market
        self._clock = clock
        self._scheduler = scheduler
        self._alerts = alerts
        self._store: PaperStore = store if store is not None else SqlPaperStore(sessionmaker)
        self._workers: dict[VenueId, PaperVenueWorker] = {}
        self._adapters: dict[AdapterKey, PaperVenueAdapter] = {}
        self._holders: dict[tuple[VenueId, str], set[str]] = {}
        self._handles: dict[tuple[VenueId, str], ListenerHandle] = {}
        self._registering: set[tuple[VenueId, str]] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._retry_handle: Any = None
        self._log = ThrottledLog(logger)
        self.started_at: datetime | None = None
        self._started = False
        self._stopped = False

    # ------------------------------------------------------------------ lifecycle

    @property
    def venues(self) -> list[VenueId]:
        return list(self._workers)

    def rules_for(self, venue: VenueId) -> VenueRules:
        """The fixed rules of ``venue``'s paper venue (latency, fees, rate windows, caps)."""
        venue = VenueId(venue)
        tier: LighterAccountTier = self._settings.lighter_account_tier
        return VenueRules(
            venue=venue,
            config=self.config,
            latency=paper_latency(venue, base_ms=self.config.latency_ms, lighter_tier=tier),
            fees={
                market_type: paper_fee(
                    venue, market_type, lighter_tier=tier, overrides=self.config.fee_overrides
                )
                for market_type in MarketType
            },
            rate_spec=rate_limit_spec(venue, tier if venue == VenueId.LIGHTER else None),
            caps=venue_order_caps(self._settings, venue),
            depth_cap=self._market.book_depth_cap(venue),
            collateral=PAPER_COLLATERAL[venue],
            snapshot_only=venue in SNAPSHOT_ONLY_BOOK_VENUES,
        )

    async def start(self) -> None:
        """Load every paper account (creating missing ones with their starting balances),
        start one worker per venue, and listen to every market with an open or accepted paper
        order. Orders whose activation or cancel fell due while the engine was down are
        handled at once (activations on the market's first live book); their events are
        buffered until the order manager subscribes."""
        if self._started:
            return
        self._started = True
        self.started_at = self._scheduler.now()
        log_fee_overrides(self._settings)
        log_low_latency(self.config)
        for venue in self._market.venues:
            if venue not in PAPER_VENUES:
                continue
            worker = PaperVenueWorker(
                rules=self.rules_for(venue),
                store=self._store,
                scheduler=self._scheduler,
                market=self._market,
                alerts=self._alerts,
                accounts=(MAIN_ACCOUNT,),
                started_at=self.started_at,
                on_live_markets=self._live_markets_changed,
                reconnect_targets=lambda v=venue: [
                    adapter for (key, adapter) in self._adapters.items() if key[0] == v
                ],
                followed_markets=lambda v=venue: self._followed(v),
                listened_markets=lambda v=venue: self._listened(v),
            )
            await worker.load()
            self._workers[venue] = worker
            probe = getattr(self._scheduler, "add_idle_probe", None)
            if callable(probe):  # the replay harness waits for the workers to go idle
                probe(worker.idle)
        for worker in self._workers.values():
            worker.start()
        for venue, worker in self._workers.items():
            for symbol in sorted(worker.state.markets_with_live_orders()):
                await self._ensure_listener(venue, symbol)
        self._schedule_retry()

    async def stop(self) -> None:
        """Stop the workers (pending calls raise VenueUnavailable) and drop the listeners.
        Orders keep resting in the store: nothing is cancelled."""
        if self._stopped:
            return
        self._stopped = True
        if self._retry_handle is not None:
            self._retry_handle.cancel()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for worker in self._workers.values():
            await worker.stop()
        for handle in self._handles.values():
            with contextlib.suppress(Exception):
                self._market.remove_market_listener(handle)
        self._handles.clear()

    # ------------------------------------------------------------------ adapters

    def adapter(
        self, venue: VenueId, account: str = MAIN_ACCOUNT, *, trading_permit: PaperPermit
    ) -> PaperVenueAdapter:
        """The paper adapter of (venue, account), built once with ``trading_permit`` and
        cached. ValueError for a venue without a running paper venue or an unknown account."""
        venue = VenueId(venue)
        key = (venue, account)
        cached = self._adapters.get(key)
        if cached is not None:
            return cached
        worker = self._workers.get(venue)
        if worker is None:
            raise ValueError(f"No paper venue for {get_venue(venue).name} in this engine.")
        if account not in worker.state.accounts:
            raise ValueError(f"No paper account for {get_venue(venue).name} {account}.")
        adapter = paper_adapter_class(venue)(
            self._settings,
            account,
            trading_permit=trading_permit,
            worker=worker,
            market=self._market,
        )
        self._adapters[key] = adapter
        return adapter

    def adapters(self) -> dict[AdapterKey, PaperVenueAdapter]:
        return dict(self._adapters)

    def worker(self, venue: VenueId) -> PaperVenueWorker:
        return self._workers[VenueId(venue)]

    # ------------------------------------------------------------------ market listeners

    async def ensure_market(self, venue: VenueId, symbol: str, holder: str) -> None:
        """Keep ``symbol``'s books and prints flowing into the paper venue while ``holder``
        (e.g. "grid:3") needs them. Raises the hub's refusal (UnknownMarket, ...) when the
        listener cannot be registered now; the hold stays and is retried."""
        key = (VenueId(venue), normalize_symbol(symbol))
        self._holders.setdefault(key, set()).add(holder)
        await self._ensure_listener(*key, raise_errors=True)

    def release_market(self, venue: VenueId, symbol: str, holder: str) -> None:
        """``holder`` no longer needs the market. Its listener stays while any other holder
        remains or any paper order is open or accepted there; when it goes, the paper venue
        drops the market's book (``_forget_book``)."""
        key = (VenueId(venue), normalize_symbol(symbol))
        holders = self._holders.get(key)
        if holders is not None:
            holders.discard(holder)
            if not holders:
                del self._holders[key]
        self._maybe_release(key)

    def _wanted(self, key: tuple[VenueId, str]) -> bool:
        if self._holders.get(key):
            return True
        worker = self._workers.get(key[0])
        return worker is not None and key[1] in worker.state.markets_with_live_orders()

    def _followed(self, venue: VenueId) -> set[str]:
        """The markets of ``venue`` a holder needs or a listener feeds (for the funding job)."""
        return {symbol for (v, symbol) in self._holders if v == venue} | self._listened(venue)

    def _listened(self, venue: VenueId) -> set[str]:
        """The markets of ``venue`` a registered hub listener feeds now (a halt reload takes
        the hub's book for these only)."""
        return {symbol for (v, symbol) in self._handles if v == venue}

    def _forget_book(self, key: tuple[VenueId, str]) -> None:
        """No listener feeds this market any more: the paper venue drops its book at once
        (an invalid book, through the worker's queue, so it lands after every book already
        queued). From now on no disconnect, resync or price move can reach the paper venue, so
        the last book it saw must never be walked or checked again: an IOC there ends 'no live
        order book' (§8.7) and a post-only is rejected for having no book (§8.5) until a new
        listener delivers the hub's current book. (Not at ``stop``: the workers are stopped
        then, and a restart loads no book.)"""
        worker = self._workers.get(key[0])
        if worker is not None:
            worker.post(BookInvalidInput(key[1], LISTENER_RELEASED))

    async def _ensure_listener(
        self, venue: VenueId, symbol: str, *, raise_errors: bool = False
    ) -> None:
        key = (venue, symbol)
        worker = self._workers.get(venue)
        if worker is None or key in self._handles or key in self._registering:
            return
        self._registering.add(key)
        try:
            handle = await self._market.add_market_listener(venue, symbol, _Feed(worker))
        except Exception as exc:
            self._log.warning(
                f"paper-listener:{venue.value}:{symbol}",
                "paper %s %s: market listener not registered (%s); retrying",
                venue.value,
                symbol,
                describe_error(exc),
            )
            if raise_errors:
                raise
            return
        finally:
            self._registering.discard(key)
        if self._stopped or not self._wanted(key):
            # No longer needed by the time it registered. The registration may already have
            # delivered the hub's current book: drop it again with the listener.
            self._market.remove_market_listener(handle)
            if not self._stopped:
                self._forget_book(key)
            return
        self._handles[key] = handle

    def _maybe_release(self, key: tuple[VenueId, str]) -> None:
        handle = self._handles.get(key)
        if handle is None or self._wanted(key):
            return
        del self._handles[key]
        self._market.remove_market_listener(handle)
        self._forget_book(key)

    def _live_markets_changed(self, venue: VenueId, symbols: set[str]) -> None:
        """From a worker: the markets with open or accepted orders changed."""
        if self._stopped:
            return
        for symbol in sorted(symbols):
            if (venue, symbol) not in self._handles:
                self._spawn(self._ensure_listener(venue, symbol))
        for key in [k for k in self._handles if k[0] == venue and k[1] not in symbols]:
            self._maybe_release(key)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _schedule_retry(self) -> None:
        if self._stopped:
            return
        when = self._scheduler.now() + timedelta(seconds=LISTENER_RETRY_S)
        self._retry_handle = self._scheduler.call_at(when, self._retry_listeners)

    def _retry_listeners(self) -> None:
        try:
            wanted = set(self._holders)
            for venue, worker in self._workers.items():
                wanted |= {(venue, symbol) for symbol in worker.state.markets_with_live_orders()}
            for venue, symbol in sorted(wanted):
                if (venue, symbol) not in self._handles and (
                    venue,
                    symbol,
                ) not in self._registering:
                    self._spawn(self._ensure_listener(venue, symbol))
        finally:
            self._schedule_retry()

    # ------------------------------------------------------------------ views

    def halted(self) -> dict[VenueId, str]:
        """Venue -> why it is halted, for the status and System Monitoring."""
        return {
            venue: worker.halted_reason
            for venue, worker in self._workers.items()
            if worker.halted_reason is not None
        }

    def halted_since(self, venue: VenueId) -> datetime | None:
        worker = self._workers.get(VenueId(venue))
        return worker.halted_since if worker is not None else None

    def accounts(self) -> list[PaperAccountView]:
        return [
            self.account_view(venue, name)
            for venue, worker in self._workers.items()
            for name in worker.state.accounts
        ]

    def account_view(self, venue: VenueId, account: str) -> PaperAccountView:
        """One paper account now: balances, positions valued at the live marks, equity (the
        note says what it leaves out: positions without a price, estimated funding), the
        PnL totals and the most constrained rate window."""
        venue = VenueId(venue)
        worker = self._workers[venue]
        return _view(worker, worker.state, account, self._scheduler.now())

    async def reset(self, venue: VenueId | None = None) -> PaperResetReport:
        """Reset the paper accounts of ``venue`` (all when None): refused while any order is
        open or accepted there (``PaperResetRefused``). Deletes their orders, fills, positions,
        balances and funding, re-creates the starting balances and sets ``reset_at``, in one
        transaction per venue; the id sequences and the high-water marks stay (ids are never
        reused). The engine-level conditions (DISARMED, every grid off, no live order record)
        are the control layer's."""
        venues = [VenueId(venue)] if venue is not None else list(self._workers)
        reasons: list[str] = []
        for one in venues:
            worker = self._workers.get(one)
            if worker is None:
                reasons.append(f"No paper venue for {get_venue(one).name} in this engine.")
                continue
            # Checked for EVERY venue before any is reset: a halted venue would refuse its
            # reset, and with venue=None the venues before it would already be wiped.
            if worker.halted_reason is not None:
                reasons.append(
                    MSG_RESET_HALTED.format(name=get_venue(one).name, reason=worker.halted_reason)
                )
                continue
            live = sum(len(acct.orders) for acct in worker.state.accounts.values())
            if live:
                reasons.append(
                    f"{live} orders are still open or accepted on paper {get_venue(one).name}."
                )
        if reasons:
            raise PaperResetRefused(reasons)
        equity_before = ZERO
        realized_before = ZERO
        for one in venues:
            for view in (
                self.account_view(one, name) for name in self._workers[one].state.accounts
            ):
                equity_before += view.equity_usd
                realized_before += view.realised_pnl_usd
        for one in venues:
            worker = self._workers[one]
            await worker.submit(
                ResetJob(tuple(worker.state.accounts), self.config.starting_balance)
            )
        return PaperResetReport(
            venues=tuple(venues),
            equity_before_usd=equity_before,
            realized_before_usd=realized_before,
        )


def log_low_latency(config: PaperConfig) -> bool:
    """One warning at start when ``PAPER_LATENCY_MS`` is below its default (like a
    below-default ``PAPER_FEES``): paper would look faster than live. True when it warned."""
    if config.latency_ms >= DEFAULT_LATENCY_MS:
        return False
    logger.warning(MSG_LOW_LATENCY, config.latency_ms, DEFAULT_LATENCY_MS)
    return True


def _view(
    worker: PaperVenueWorker, state: PaperVenueState, name: str, now: datetime
) -> PaperAccountView:
    venue = state.venue
    account: PaperAccount = state.accounts[name]
    rules = worker.rules
    applied = funding_applied(venue)
    note = funding_note(venue)
    balances = tuple(
        PaperBalanceView(
            asset=asset,
            total=total,
            available=total - account.locked.get(asset, ZERO),
            locked=account.locked.get(asset, ZERO),
        )
        for asset, total in sorted(account.balances.items())
    )
    positions: list[PaperPositionView] = []
    perp_marks: dict[str, Decimal | None] = {}
    asset_marks: dict[str, Decimal | None] = {}
    realised = unrealised = funding_paid = funding_estimate = fees = ZERO
    for symbol, position in sorted(account.positions.items()):
        assets = market_assets(venue, symbol)
        mark = worker.mark(symbol)
        realised += position.realized_pnl
        funding_paid += position.funding_pnl
        funding_estimate += position.funding_estimate
        fees += position.fees_paid
        # size × (mark − average entry), for a perp and for spot inventory alike: a spot
        # account holding base bought above the price shows that loss too. (Equity already
        # values the spot base at the mark, so it is not added there twice.)
        pnl = unrealized_pnl(position, mark)
        if pnl is not None:
            unrealised += pnl
        if assets.market_type == MarketType.PERP:
            perp_marks[symbol] = mark
        elif mark is not None and asset_marks.get(assets.base) is None:
            asset_marks[assets.base] = mark
        if position.size == 0 and position.realized_pnl == 0 and position.fees_paid == 0:
            continue
        positions.append(
            PaperPositionView(
                symbol=symbol,
                market_type=assets.market_type,
                size=position.size,
                entry_price=position.entry_price,
                mark_price=mark,
                unrealised_pnl=pnl,
                realised_pnl=position.realized_pnl,
                funding_pnl=position.funding_pnl,
                funding_estimate_usd=position.funding_estimate,
                funding_simulated=applied,
                funding_note=note if assets.market_type == MarketType.PERP else None,
                fees_paid=position.fees_paid,
            )
        )
    equity, missing = equity_usd(
        collateral=rules.collateral,
        balances=account.balances,
        perp_positions=[
            p
            for s, p in account.positions.items()
            if market_assets(venue, s).market_type == MarketType.PERP
        ],
        perp_marks=perp_marks,
        asset_marks=asset_marks,
    )
    notes: list[str] = []
    if missing:
        notes.append(f"Equity leaves out {', '.join(missing)}: no live price.")
    if funding_estimate != 0:
        notes.append(f"Equity excludes estimated funding ({_usd(funding_estimate)}, unverified).")
    budget = rate_budget(account, rules, worker.step_context())
    return PaperAccountView(
        venue=venue,
        account=name,
        starting_balance=account.starting_balance,
        reset_at=account.reset_at,
        halted=worker.halted_reason,
        balances=balances,
        positions=tuple(positions),
        equity_usd=equity,
        equity_note=" ".join(notes) or None,
        realised_pnl_usd=realised,
        unrealised_pnl_usd=unrealised,
        funding_pnl_usd=funding_paid,
        funding_estimate_usd=funding_estimate,
        fees_usd=fees,
        rate_budget=RateLimitBudget(
            venue=venue,
            limit=budget[0],
            remaining=budget[1],
            window_seconds=budget[2],
            resets_at=None,
            updated_at=now,
        ),
    )
