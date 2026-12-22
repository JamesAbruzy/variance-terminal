"""One serial worker per paper venue: commit before emit, halt on failure (contract §8.3, D-109).

Every input of a paper venue only ENQUEUES here: each paper adapter call is a job with a future
(``submit``), and every book, print, invalid book and timer is an event (``post``). The worker
takes them one at a time, strictly in arrival order, and for each one:

1. computes ``new_state, events = step(state, input)`` on a copy (``exchange.step``, pure);
2. commits the change in ONE transaction (the rows, the sequence numbers it consumed, the
   touched markets' high-water marks);
3. swaps the new state in;
4. delivers the events to the accounts' handlers, in order (a fill before the order update it
   causes), awaiting each;
5. resolves the job's future.

**Fail closed.** A step that raises (an arithmetic error, a broken invariant) or a commit that
fails discards the new state and HALTS the venue: the reason is recorded and alerted
(``paper_store_failed``). While halted, a place gets a definite ``rejected`` order, a cancel
raises ``CancelOutcomeUnknown``, a read raises ``VenueUnavailable``, and prints and books are
counted and dropped (prints during a halt are lost, as while the engine is stopped); an
invalid book still clears the market's book at once. A place whose commit FAILED after its step
had accepted the order is not "rejected": the commit may have landed (an ambiguous COMMIT on
Postgres), so it is answered ``pending`` (unknown) and the order manager looks it up after the
reload. After ``reload_after_halt_s`` the worker reloads its state from the store; on success
it resumes (``paper_store_recovered``), takes every market's book from the market data hub
(None when the hub has none: the books it dropped while halted are not replaced by the one from
before the halt), keeps the impact memory and the funding rates seen, re-sets every timer from
the reloaded orders, and tells the order manager to reconcile (``account_reconnected``). A
failed reload is retried every ``reload_retry_s``.

Time is the injectable scheduler's: the worker never sleeps on its own, so a replay on a
``VirtualScheduler`` is deterministic. Its task is created by ``PaperBroker.start()``, outside
any order context, and scheduler callbacks run in a fresh context (D-104).
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.core.scheduler import Cancellable, Scheduler
from app.domain.enums import MarketType, OrderState, OrderType, TimeInForce, VenueId
from app.domain.models import (
    Balance,
    Fill,
    MarketMeta,
    Order,
    OrderBook,
    OrderRequest,
    Position,
    RateLimitBudget,
)
from app.engine.market_data.listeners import MarketView
from app.orders.types import AlertSink, RequestKind
from app.paper import exchange
from app.paper.exchange import (
    BookInput,
    BookInvalidInput,
    CancelAllInput,
    CancelInput,
    FundingInput,
    FundingObservation,
    PaperInput,
    PlaceInput,
    StepContext,
    StepResult,
    TimerInput,
    TradeInput,
    VenueRules,
)
from app.paper.impact import ImpactMemory
from app.paper.ledger import locked_by_asset, mark_price, market_assets, unrealized_pnl
from app.paper.state import NO_PRINTS, PaperAccount, PaperMarket, PaperOrder, PaperVenueState
from app.paper.store import LoadedVenue, PaperStore
from app.venues.base import CancelOutcomeUnknown, FillHandler, OrderHandler, VenueAdapter
from app.venues.common.logthrottle import ThrottledLog
from app.venues.errors import VenueUnavailable
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_BUFFERED_EVENTS",
    "PaperResetRefused",
    "PaperVenueWorker",
]

MAX_BUFFERED_EVENTS = 10_000  # events kept for an account nobody subscribed to yet (§8.12)
MSG_HALTED = "Paper venue {venue} is halted: {reason}."
MSG_STOPPED = "Paper venue {venue} is stopped."


class PaperResetRefused(Exception):
    """A paper reset was refused; ``reasons`` says why (one sentence each)."""

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = tuple(reasons)


# --------------------------------------------------------------------------- jobs


@dataclass(frozen=True)
class PlaceJob:
    account: str
    request: OrderRequest
    meta: MarketMeta


@dataclass(frozen=True)
class CancelJob:
    account: str
    symbol: str
    client_id: str | None
    venue_order_id: str | None


@dataclass(frozen=True)
class CancelAllJob:
    account: str
    symbol: str | None


@dataclass(frozen=True)
class ReadJob:
    account: str
    what: str  # open_orders | order | fills | balances | positions | budget
    symbol: str | None = None
    client_id: str | None = None
    venue_order_id: str | None = None
    since: datetime | None = None


@dataclass(frozen=True)
class SubscribeJob:
    account: str
    on_order: OrderHandler | None  # None = unsubscribe
    on_fill: FillHandler | None


@dataclass(frozen=True)
class ResetJob:
    accounts: tuple[str, ...]
    starting_balance: Decimal


@dataclass(frozen=True)
class _Reload:
    pass


@dataclass(frozen=True)
class _AddExpired:
    count: int


PaperJob = PlaceJob | CancelJob | CancelAllJob | ReadJob | SubscribeJob | ResetJob
_READ_KINDS = {
    "open_orders": RequestKind.READ_OPEN_ORDERS,
    "order": RequestKind.LOOKUP,
    "fills": RequestKind.READ_FILLS,
    "balances": RequestKind.READ_BALANCES,
    "positions": RequestKind.READ_POSITIONS,
}


@dataclass
class _Item:
    payload: Any
    future: asyncio.Future[Any] | None = None


# --------------------------------------------------------------------------- the worker


class PaperVenueWorker:
    def __init__(
        self,
        *,
        rules: VenueRules,
        store: PaperStore,
        scheduler: Scheduler,
        market: MarketView,
        alerts: AlertSink,
        accounts: Sequence[str],
        started_at: datetime,
        on_live_markets: Callable[[VenueId, set[str]], None] | None = None,
        reconnect_targets: Callable[[], Iterable[VenueAdapter]] = lambda: (),
        followed_markets: Callable[[], Iterable[str]] = lambda: (),
        listened_markets: Callable[[], Iterable[str]] = lambda: (),
    ) -> None:
        self.rules = rules
        self.venue = rules.venue
        self._store = store
        self._scheduler = scheduler
        self._market = market
        self._alerts = alerts
        self._accounts = tuple(accounts)
        self._started_at = started_at
        self._on_live_markets = on_live_markets
        self._reconnect_targets = reconnect_targets
        # The markets the broker keeps this venue fed with (holds and listeners): the funding
        # job reads their rates even before a position exists there (§8.11).
        self._followed_markets = followed_markets
        # The markets a registered hub listener feeds right now. Only those may take the hub's
        # book on a halt reload: no listener means nothing would ever update or invalidate it.
        self._listened_markets = listened_markets
        self._log = ThrottledLog(logger)
        self._state: PaperVenueState | None = None
        self._queue: deque[_Item] = deque()
        self._wakeup: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._busy = False
        self._stopped = False
        self._halted: str | None = None
        self._halted_since: datetime | None = None
        self._tickets: dict[int, asyncio.Future[Any]] = {}
        self._next_ticket = 0
        # Answers due later (a cancel's acknowledgement): failed by stop() if still waiting.
        self._later: dict[int, asyncio.Future[Any]] = {}
        self._next_later = 0
        self._place_waiters: dict[tuple[str, str], asyncio.Future[Any]] = {}
        # Timer handles by id(): scheduler handles need not be hashable.
        self._handles: dict[int, Cancellable] = {}
        self._handlers: dict[str, tuple[OrderHandler, FillHandler]] = {}
        self._buffers: dict[str, deque[Order | Fill]] = {}
        self._live_markets: set[str] = set()
        # Test hooks (simulate_*), consumed in order.
        self.cancel_unknown_left = 0
        self.place_unknown_left = 0
        # Counters for System Monitoring and tests.
        self.dropped_while_halted = 0
        self.steps = 0
        self.halts = 0

    # ------------------------------------------------------------------ lifecycle

    @property
    def state(self) -> PaperVenueState:
        """The committed state (an immutable snapshot)."""
        if self._state is None:
            raise RuntimeError(f"paper venue {self.venue.value} is not loaded")
        return self._state

    @property
    def halted_reason(self) -> str | None:
        return self._halted

    @property
    def halted_since(self) -> datetime | None:
        return self._halted_since

    async def load(self) -> None:
        """Read the venue's state from the store (creating missing accounts) and set every
        timer the loaded orders need. Called once by the broker before ``start``."""
        loaded = await self._store.load(
            self.venue,
            self._accounts,
            starting_balance=self.rules.config.starting_balance,
            collateral=self.rules.collateral,
            now=self._scheduler.now(),
        )
        self._install(loaded)

    def start(self) -> None:
        """Create the worker task (outside any order context: called by the broker)."""
        if self._task is not None:
            return
        self._wakeup = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name=f"paper:{self.venue.value}")
        self._schedule_funding()

    async def stop(self) -> None:
        """Stop the worker: pending calls raise VenueUnavailable; orders keep resting in the
        store (the venue is frozen while the engine is stopped)."""
        self._stopped = True
        self._cancel_handles()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        error = VenueUnavailable(MSG_STOPPED.format(venue=self._name), venue=self.venue)
        for item in self._queue:
            if item.future is not None and not item.future.done():
                item.future.set_exception(error)
        self._queue.clear()
        waiting = [*self._tickets.values(), *self._place_waiters.values(), *self._later.values()]
        for future in waiting:
            if not future.done():
                future.set_exception(error)
        self._tickets.clear()
        self._place_waiters.clear()
        self._later.clear()

    def idle(self) -> bool:
        """Nothing queued and nothing in progress (the replay harness's settle probe)."""
        return not self._queue and not self._busy

    @property
    def _name(self) -> str:
        return get_venue(self.venue).name

    # ------------------------------------------------------------------ inputs

    def submit(self, job: PaperJob) -> asyncio.Future[Any]:
        """Queue a job; the future resolves with its answer. Queued BEFORE returning (no
        await), so the order gate's permit check and the enqueue happen together."""
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        if self._stopped:
            future.set_exception(
                VenueUnavailable(MSG_STOPPED.format(venue=self._name), venue=self.venue)
            )
            return future
        self._enqueue(_Item(job, future))
        return future

    def add_post_only_expired(self, count: int) -> None:
        """TEST ONLY (Binance): the next ``count`` crossing post-only orders end cancelled
        with EXPIRED. Queued like any input, so it never races a step."""
        self.post(_AddExpired(count))

    def post(self, event: PaperInput | _Reload | _AddExpired) -> None:
        """Queue a book, print, invalid book, timer or funding event (never blocks)."""
        if self._stopped:
            return
        self._enqueue(_Item(event))

    def _enqueue(self, item: _Item) -> None:
        control = isinstance(item.payload, _Reload | _AddExpired)
        if self._halted is not None and item.future is None and not control:
            # Halted: dropped at once, so the queue drains and the reload gets its turn.
            self._drop_while_halted(item.payload)
            return
        if len(self._queue) >= self.rules.config.queue_capacity and not control:
            self._halt("input queue overflowed", "QueueFull")
            self._answer_halted(item)
            return
        self._queue.append(item)
        if self._wakeup is not None:
            self._wakeup.set()

    # ------------------------------------------------------------------ the loop

    async def _run(self) -> None:
        assert self._wakeup is not None  # noqa: S101 - set by start()
        while True:
            while not self._queue:
                self._wakeup.clear()
                await self._wakeup.wait()
            item = self._queue.popleft()
            self._busy = True
            try:
                await self._process(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let the worker die; the item fails closed
                logger.exception("paper %s: an input failed", self.venue.value)
                if item.future is not None and not item.future.done():
                    item.future.set_exception(
                        VenueUnavailable(
                            f"paper venue error ({type(exc).__name__})", venue=self.venue
                        )
                    )
            finally:
                self._busy = False

    async def _process(self, item: _Item) -> None:
        payload = item.payload
        if isinstance(payload, _Reload):
            await self._reload()
            return
        if isinstance(payload, _AddExpired):
            self._state = replace(
                self.state,
                post_only_expired_left=self.state.post_only_expired_left + payload.count,
            )
            return
        if isinstance(payload, SubscribeJob):
            await self._subscribe(payload)
            _resolve(item.future, None)
            return
        if self._halted is not None:
            self._answer_halted(item)
            return
        if isinstance(payload, PlaceJob):
            answer_now = self.place_unknown_left > 0
            if answer_now:
                self.place_unknown_left -= 1
            ticket = self._ticket(item.future)
            await self._apply(
                PlaceInput(payload.account, payload.request, payload.meta, ticket, answer_now)
            )
        elif isinstance(payload, CancelJob):
            if self.cancel_unknown_left > 0:
                self.cancel_unknown_left -= 1
                _fail(
                    item.future,
                    CancelOutcomeUnknown(
                        self.venue,
                        payload.symbol,
                        client_id=payload.client_id,
                        venue_order_id=payload.venue_order_id,
                        detail="simulated unclear answer",
                    ),
                )
                return
            ticket = self._ticket(item.future)
            await self._apply(
                CancelInput(
                    payload.account,
                    payload.symbol,
                    payload.client_id,
                    payload.venue_order_id,
                    ticket,
                )
            )
        elif isinstance(payload, CancelAllJob):
            if self.cancel_unknown_left > 0:
                self.cancel_unknown_left -= 1
                _fail(
                    item.future,
                    CancelOutcomeUnknown(
                        self.venue, payload.symbol, detail="simulated unclear answer"
                    ),
                )
                return
            ticket = self._ticket(item.future)
            await self._apply(CancelAllInput(payload.account, payload.symbol, ticket))
        elif isinstance(payload, ReadJob):
            await self._read(payload, item.future)
        elif isinstance(payload, ResetJob):
            await self._reset(payload, item.future)
        elif isinstance(payload, BookInput | TradeInput):
            await self._apply(self._with_meta(payload))
        else:
            await self._apply(payload)

    def _ticket(self, future: asyncio.Future[Any] | None) -> int:
        self._next_ticket += 1
        if future is not None:
            self._tickets[self._next_ticket] = future
        return self._next_ticket

    def _with_meta(self, event: BookInput | TradeInput) -> BookInput | TradeInput:
        """Attach the market's rules (lot size, ...) from the market data hub."""
        symbol = event.book.symbol if isinstance(event, BookInput) else event.trade.symbol
        meta: MarketMeta | None
        try:
            meta = self._market.market_meta(self.venue, symbol)
        except Exception:
            meta = None
        return replace(event, meta=meta)

    def step_context(self) -> StepContext:
        """The time and the market-data share of the venue's shared REST window, now."""
        budget = None
        try:
            budget = self._market.rest_budget(self.venue)
        except Exception:
            budget = None
        used = budget.limit - budget.remaining if budget is not None else None
        return StepContext(now=self._scheduler.now(), market_data_used=used)

    async def _apply(self, item: PaperInput) -> None:
        """One step: compute, commit, swap, emit, answer (in that order)."""
        try:
            result = exchange.step(self.state, item, self.rules, self.step_context())
        except Exception as exc:
            self._halt(f"a paper step failed ({type(exc).__name__})", type(exc).__name__)
            self._fail_ticket_of(item)
            return
        if not result.changes.empty():
            try:
                await self._store.commit(result.changes)
            except Exception as exc:
                self._halt(f"its store failed ({type(exc).__name__})", type(exc).__name__)
                # The commit may still have landed (an ambiguous COMMIT): a place whose step
                # accepted the order gets an unknown answer, never a definite "rejected".
                self._fail_ticket_of(item, maybe_accepted=_accepts_place(item, result))
                return
        self._state = result.state
        self.steps += 1
        await self._after_commit(result)

    async def _after_commit(self, result: StepResult) -> None:
        for ticket, account, venue_order_id in result.place_pending:
            future = self._tickets.pop(ticket, None)
            if future is not None:
                self._place_waiters[(account, venue_order_id)] = future
        for when, timer in result.timers:
            self._schedule_timer(when, timer)
        for account, event in result.events:
            await self._deliver(account, event)
        for reply in result.replies:
            future = self._tickets.pop(reply.ticket, None)
            if future is None:
                continue
            if reply.at is not None and reply.at > self._scheduler.now():
                self._resolve_later(reply.at, future, reply.value, reply.error)
            elif reply.error is not None:
                _fail(future, reply.error)
            else:
                _resolve(future, reply.value)
        for account, venue_order_id in result.place_done:
            future = self._place_waiters.pop((account, venue_order_id), None)
            if future is not None:
                order = self._find(account, venue_order_id)
                _resolve(future, order.to_order() if order is not None else None)
        for warning in result.warnings:
            self._log.warning(f"paper:{self.venue.value}:{warning[:40]}", "%s", warning)
        for alert in result.alerts:
            self._alerts.alert(alert.kind, alert.severity, alert.title, alert.detail, key=alert.key)
        self._report_live_markets()

    def _find(self, account: str, venue_order_id: str) -> PaperOrder | None:
        current = self.state.accounts.get(account)
        if current is None:
            return None
        return current.orders.get(venue_order_id) or current.closed.get(venue_order_id)

    def _fail_ticket_of(self, item: PaperInput, *, maybe_accepted: bool = False) -> None:
        """The job whose step or commit failed gets the halted answer. A place answers a
        definite ``rejected`` only when nothing was accepted; ``maybe_accepted`` (its commit
        failed after the step accepted it, so the order may be stored and rest after the
        reload) answers ``pending``: the order manager treats it as unknown and looks it up."""
        ticket = getattr(item, "ticket", None)
        if ticket is None:
            return
        future = self._tickets.pop(ticket, None)
        if future is None:
            return
        if isinstance(item, PlaceInput):
            if maybe_accepted:
                _resolve(future, self._unknown_order(item.account, item.request))
            else:
                _resolve(future, self._halted_order(item.account, item.request))
        elif isinstance(item, CancelInput):
            _fail(
                future,
                CancelOutcomeUnknown(
                    self.venue,
                    item.symbol,
                    client_id=item.client_id,
                    venue_order_id=item.venue_order_id,
                    detail="the paper venue halted",
                ),
            )
        elif isinstance(item, CancelAllInput):
            _fail(future, CancelOutcomeUnknown(self.venue, item.symbol, detail="halted"))
        else:  # pragma: no cover - only jobs carry tickets
            _fail(future, VenueUnavailable(self._halted_text(), venue=self.venue))

    # ------------------------------------------------------------------ events out

    async def _deliver(self, account: str, event: Order | Fill) -> None:
        handlers = self._handlers.get(account)
        if handlers is None:
            buffer = self._buffers.setdefault(account, deque())
            if len(buffer) >= MAX_BUFFERED_EVENTS:
                self._halt("the account event buffer overflowed", "BufferFull")
                return
            buffer.append(event)
            return
        on_order, on_fill = handlers
        try:
            if isinstance(event, Fill):
                await on_fill(event)
            else:
                await on_order(event)
        except Exception as exc:
            self._log.warning(
                f"paper-handler:{self.venue.value}:{type(exc).__name__}",
                "paper %s: an account handler failed (%s)",
                self.venue.value,
                type(exc).__name__,
            )

    async def _subscribe(self, job: SubscribeJob) -> None:
        if job.on_order is None or job.on_fill is None:
            self._handlers.pop(job.account, None)
            return
        self._handlers[job.account] = (job.on_order, job.on_fill)
        buffered = self._buffers.pop(job.account, deque())
        while buffered:  # in order, before anything newer
            await self._deliver(job.account, buffered.popleft())

    # ------------------------------------------------------------------ reads

    async def _read(self, job: ReadJob, future: asyncio.Future[Any] | None) -> None:
        if job.what == "budget":
            account = self.state.accounts.get(job.account)
            if account is None:
                _fail(future, VenueUnavailable("no such paper account", venue=self.venue))
                return
            limit, remaining, window = exchange.rate_budget(
                account, self.rules, self.step_context()
            )
            _resolve(
                future,
                RateLimitBudget(
                    venue=self.venue,
                    limit=limit,
                    remaining=remaining,
                    window_seconds=window,
                    resets_at=None,
                    updated_at=self._scheduler.now(),
                ),
            )
            return
        try:
            self._state = exchange.charge_request(
                self.state, job.account, _READ_KINDS[job.what], self.rules, self.step_context()
            )
        except KeyError:
            _fail(future, VenueUnavailable("no such paper account", venue=self.venue))
            return
        except Exception as exc:  # VenueRateLimited
            _fail(future, exc)
            return
        account = self.state.accounts[job.account]
        try:
            if job.what == "open_orders":
                orders = [o.to_order() for o in account.live_orders(job.symbol)]
                _resolve(future, orders)
            elif job.what == "order":
                order = account.find_order(
                    client_id=job.client_id, venue_order_id=job.venue_order_id
                )
                if order is None:
                    order = await self._store.find_order(
                        self.venue,
                        job.account,
                        client_id=job.client_id,
                        venue_order_id=job.venue_order_id,
                    )
                if order is not None and job.symbol is not None and order.symbol != job.symbol:
                    order = None
                _resolve(future, order.to_order() if order is not None else None)
            elif job.what == "fills":
                fills = await self._store.fills(
                    self.venue, job.account, symbol=job.symbol, since=job.since
                )
                _resolve(future, [f.to_fill() for f in fills])
            elif job.what == "balances":
                _resolve(future, self._balances(account))
            elif job.what == "positions":
                _resolve(future, self._positions(account))
        except Exception as exc:
            _fail(
                future,
                VenueUnavailable(f"paper read failed ({type(exc).__name__})", venue=self.venue),
            )

    def _balances(self, account: PaperAccount) -> list[Balance]:
        now = self._scheduler.now()
        return [
            Balance(
                venue=self.venue,
                account=account.account,
                asset=asset,
                total=total,
                available=total - account.locked.get(asset, Decimal(0)),
                updated_at=now,
            )
            for asset, total in sorted(account.balances.items())
        ]

    def _positions(self, account: PaperAccount) -> list[Position]:
        now = self._scheduler.now()
        result: list[Position] = []
        for symbol, position in sorted(account.positions.items()):
            perp = market_assets(self.venue, symbol).market_type == MarketType.PERP
            if not perp or position.size == 0:
                continue
            mark = self.mark(symbol)
            result.append(
                Position(
                    venue=self.venue,
                    account=account.account,
                    symbol=symbol,
                    size=position.size,
                    entry_price=position.entry_price,
                    mark_price=mark,
                    unrealized_pnl=unrealized_pnl(position, mark),
                    liquidation_price=None,
                    leverage=None,
                    updated_at=now,
                )
            )
        return result

    def mark(self, symbol: str) -> Decimal | None:
        """A market's mark from the market data hub (live book mid, else the ticker)."""
        try:
            book = self._market.live_book(self.venue, symbol)
            ticker = self._market.live_ticker(self.venue, symbol)
        except Exception:
            return None
        return mark_price(book, ticker)

    # ------------------------------------------------------------------ reset

    async def _reset(self, job: ResetJob, future: asyncio.Future[Any] | None) -> None:
        live = sum(
            len(self.state.accounts[name].orders)
            for name in job.accounts
            if name in self.state.accounts
        )
        if live:
            _fail(
                future,
                PaperResetRefused(
                    [f"{live} orders are still open or accepted on paper {self._name}."]
                ),
            )
            return
        before = self.state
        try:
            await self._store.reset(
                self.venue,
                job.accounts,
                starting_balance=job.starting_balance,
                collateral=self.rules.collateral,
                now=self._scheduler.now(),
            )
            loaded = await self._store.load(
                self.venue,
                self._accounts,
                starting_balance=job.starting_balance,
                collateral=self.rules.collateral,
                now=self._scheduler.now(),
            )
        except Exception as exc:
            self._halt(
                f"its store failed during a reset ({type(exc).__name__})", type(exc).__name__
            )
            _fail(future, VenueUnavailable(self._halted_text(), venue=self.venue))
            return
        # Keep the in-memory market view (books, prints, high-water marks) across the reset.
        markets = before.markets
        self._install(loaded)
        self._state = replace(self.state, markets=markets)
        self._schedule_funding()  # _install cancelled every timer, the funding job's too
        _resolve(future, before)

    # ------------------------------------------------------------------ halting

    def _halted_text(self) -> str:
        return MSG_HALTED.format(venue=self._name, reason=self._halted or "unknown")

    def _halted_order(self, account: str, request: OrderRequest) -> Order:
        """The definite refusal a place gets while halted (nothing was accepted)."""
        now = self._scheduler.now()
        return Order(
            client_id=request.client_id,
            venue=self.venue,
            account=account,
            symbol=request.symbol,
            side=request.side,
            order_type=OrderType.LIMIT,
            time_in_force=request.time_in_force,
            price=request.price,
            size=request.size,
            state=OrderState.REJECTED,
            post_only=request.post_only,
            reduce_only=request.reduce_only,
            reject_reason=self._halted_text(),
            created_at=now,
            updated_at=now,
        )

    def _unknown_order(self, account: str, request: OrderRequest) -> Order:
        """The answer to a place whose outcome is unclear: ``pending`` with no venue order id
        (the id the failed step drew is not trustworthy: if its commit did not land, the reload
        hands that id to the next order). The order manager resolves it by client id."""
        now = self._scheduler.now()
        return Order(
            client_id=request.client_id,
            venue=self.venue,
            account=account,
            symbol=request.symbol,
            side=request.side,
            order_type=OrderType.LIMIT,
            time_in_force=request.time_in_force,
            price=request.price,
            size=request.size,
            state=OrderState.PENDING,
            post_only=request.post_only,
            reduce_only=request.reduce_only,
            created_at=now,
            updated_at=now,
        )

    def _forget_book(self, symbol: str) -> None:
        """Clear one market's book and prints in the current state (memory only)."""
        if self._state is None:
            return
        market = self._state.markets.get(symbol)
        if market is None or market.book is None:
            return
        markets = dict(self._state.markets)
        markets[symbol] = replace(market, book=None, prints=NO_PRINTS)
        self._state = replace(self._state, markets=markets)

    def _answer_halted(self, item: _Item) -> None:
        payload, future = item.payload, item.future
        if isinstance(payload, PlaceJob):
            _resolve(future, self._halted_order(payload.account, payload.request))
        elif isinstance(payload, CancelJob):
            _fail(
                future,
                CancelOutcomeUnknown(
                    self.venue,
                    payload.symbol,
                    client_id=payload.client_id,
                    venue_order_id=payload.venue_order_id,
                    detail=self._halted_text(),
                ),
            )
        elif isinstance(payload, CancelAllJob):
            _fail(
                future, CancelOutcomeUnknown(self.venue, payload.symbol, detail=self._halted_text())
            )
        elif future is not None:
            _fail(future, VenueUnavailable(self._halted_text(), venue=self.venue))
        else:  # an event queued before the halt and reached after it, or the one that overflowed
            self._drop_while_halted(payload)

    def _drop_while_halted(self, payload: Any) -> None:
        """A book, print, timer or funding event that arrives (or is reached) while halted is
        dropped: timers are set again from the store by the reload, and the reload takes every
        book from the hub. An invalid book still clears the market's book at once (memory
        only, nothing to commit): a book the hub says is gone is never used again, whichever
        way it reached a halted worker."""
        if isinstance(payload, BookInvalidInput):
            self._forget_book(payload.symbol)
        self.dropped_while_halted += 1

    def _halt(self, reason: str, error_type: str) -> None:
        """Stop matching until a reload from the store succeeds (fail closed, D-109)."""
        if self._halted is not None:
            return
        self._halted = reason
        self._halted_since = self._scheduler.now()
        self.halts += 1
        logger.error("Paper venue %s halted: %s", self._name, reason)
        self._alerts.alert(
            "paper_store_failed",
            "error",
            f"Paper {self._name} halted",
            f"Paper venue {self._name} is halted ({error_type}): {reason}. Orders there are not "
            "matched until it reloads from the store.",
            key=f"paper_store_failed:{self.venue.value}",
        )
        self._cancel_handles()
        # Place calls still waiting: the order was accepted (committed) but its outcome is not
        # final; answer "pending" (unknown) so the order manager looks it up after the reload.
        for (account, venue_order_id), future in list(self._place_waiters.items()):
            order = self._find(account, venue_order_id)
            if order is not None:
                _resolve(future, order.to_order())
            else:
                _fail(future, VenueUnavailable(self._halted_text(), venue=self.venue))
        self._place_waiters.clear()
        self._schedule_reload(self.rules.config.reload_after_halt_s)

    def _schedule_reload(self, after_s: float) -> None:
        when = self._scheduler.now() + timedelta(seconds=after_s)
        self._track(self._scheduler.call_at(when, lambda: self.post(_Reload())))

    async def _reload(self) -> None:
        if self._halted is None:
            return
        try:
            loaded = await self._store.load(
                self.venue,
                self._accounts,
                starting_balance=self.rules.config.starting_balance,
                collateral=self.rules.collateral,
                now=self._scheduler.now(),
            )
        except Exception as exc:
            logger.error(
                "Paper venue %s could not reload (%s); retrying", self._name, type(exc).__name__
            )
            self._schedule_reload(self.rules.config.reload_retry_s)
            return
        previous = self._state
        self._install(loaded)
        if previous is not None:
            self._state = self._carry_over(previous, self.state)
        reason = self._halted
        self._halted = None
        self._halted_since = None
        logger.warning("Paper venue %s reloaded after a halt (%s)", self._name, reason)
        self._alerts.alert(
            "paper_store_recovered",
            "info",
            f"Paper {self._name} recovered",
            f"Paper venue {self._name} reloaded its state from the store and resumed.",
            key=f"paper_store_recovered:{self.venue.value}",
        )
        self._schedule_funding()
        # Events may have been missed while halted: the order manager reconciles.
        for adapter in self._reconnect_targets():
            try:
                adapter.account_reconnected()
            except Exception:
                logger.exception("paper %s: a reconnect listener failed", self.venue.value)
        self._report_live_markets()

    def _carry_over(self, previous: PaperVenueState, reloaded: PaperVenueState) -> PaperVenueState:
        """What a halt reload keeps from memory, on top of the state reloaded from the store.

        - Each market's BOOK comes from the market data hub now (None when the hub has none),
          never the one from before the halt: every book and invalid book of the halt was
          dropped, so the old one may be minutes stale, or gone (a disconnect). Accepted orders
          then wait for a live book, as after a restart. The prints start empty.
        - Only a market a hub listener still feeds takes the hub's book. A released market
          (no holder, no order) gets none: nothing would update or invalidate that copy, and
          a later order there would trade on it (contract §8.7, §8.5). Its next listener
          delivers the hub's book when it registers.
        - The impact memory is kept (what our walks took is still taken), updated by that book.
        - The market rules are kept; the stored high-water marks win where they are newer.
        - The funding rates seen are kept, so a funding time that passed during the halt is
          still recorded with the rate seen before it; and so are the funding times done."""
        now = self._scheduler.now()
        listened = self._listened()
        markets = dict(reloaded.markets)
        for symbol, old in previous.markets.items():
            stored = markets.get(symbol)
            book = self._hub_book(symbol) if symbol in listened else None
            impact = old.impact.copy()
            if book is not None:
                impact.on_book(book, now)
            markets[symbol] = PaperMarket(
                symbol=symbol,
                meta=old.meta,
                book=book,
                hwm_ts=stored.hwm_ts if stored is not None else old.hwm_ts,
                hwm_trade_ids=stored.hwm_trade_ids if stored is not None else old.hwm_trade_ids,
                impact=impact,
            )
        return replace(
            reloaded,
            markets=markets,
            funding_seen=previous.funding_seen,
            funding_done=reloaded.funding_done | previous.funding_done,
        )

    def _listened(self) -> set[str]:
        """The markets a registered hub listener feeds now. Empty when that cannot be read:
        no book is then taken from the hub, and orders wait for their listener's next book
        (fail closed)."""
        try:
            return set(self._listened_markets())
        except Exception:
            self._log.warning(
                f"paper-listened:{self.venue.value}",
                "paper %s: the listened markets could not be read; no book taken from the hub",
                self.venue.value,
            )
            return set()

    def _hub_book(self, symbol: str) -> OrderBook | None:
        """The market data hub's live book of ``symbol`` now (None when it has none)."""
        try:
            return self._market.live_book(self.venue, symbol)
        except Exception:
            return None

    # ------------------------------------------------------------------ state install

    def _install(self, loaded: LoadedVenue) -> None:
        """Make ``loaded`` the state: orders accepted before a crash or halt wait for their
        market's first live book; every timer is set again from the stored times."""
        now = self._scheduler.now()
        accounts: dict[str, PaperAccount] = {}
        for name, account in loaded.accounts.items():
            orders: dict[str, PaperOrder] = {}
            for venue_order_id, order in account.orders.items():
                if order.accepted:
                    if order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK):
                        due = max(order.due_at or now, now)
                        deadline = due + timedelta(seconds=self.rules.config.snapshot_wait_s)
                        order = replace(order, walk_deadline=deadline)
                    else:
                        order = replace(order, activate_on_book=True)
                orders[venue_order_id] = order
            locked = locked_by_asset(
                self.venue,
                [o.reserving() for o in orders.values()],
                account.positions.values(),
                self.rules.taker_fees,
            )
            accounts[name] = replace(
                account,
                orders=orders,
                locked=locked,
                key_free_at=self._key_free_at(orders.values()),
            )
        markets: dict[str, PaperMarket] = {}
        for symbol, (hwm_ts, ids) in loaded.markets.items():
            markets[symbol] = PaperMarket(
                symbol=symbol,
                hwm_ts=hwm_ts,
                hwm_trade_ids=tuple(ids),
                impact=ImpactMemory(self.rules.config.impact_memory_s),
            )
        self._state = PaperVenueState(
            venue=self.venue,
            started_at=self._started_at,
            accounts=accounts,
            markets=markets,
            funding_done=frozenset(loaded.funding_done),
        )
        self._cancel_handles()
        for account in accounts.values():
            for order in account.orders.values():
                if order.accepted and order.due_at is not None:
                    timer = TimerInput(
                        "activate", order.account, order.venue_order_id, order.due_at
                    )
                    self._schedule_timer(order.due_at, timer)
                if order.walk_deadline is not None:
                    timer = TimerInput(
                        "walk_deadline", order.account, order.venue_order_id, order.walk_deadline
                    )
                    self._schedule_timer(order.walk_deadline, timer)
                if order.cancel_due_at is not None:
                    timer = TimerInput(
                        "cancel", order.account, order.venue_order_id, order.cancel_due_at
                    )
                    self._schedule_timer(order.cancel_due_at, timer)
        self._live_markets = set()

    def _key_free_at(self, orders: Iterable[PaperOrder]) -> datetime | None:
        """A per-key-queue venue (Lighter): the latest time a stored transaction of the
        account still takes effect (an accepted order's ``due_at``, a pending cancel's
        ``cancel_due_at``). Later ones queue behind it, after a restart too."""
        if not self.rules.per_key_queue:
            return None
        times = [
            moment
            for order in orders
            for moment in (order.due_at if order.accepted else None, order.cancel_due_at)
            if moment is not None
        ]
        return max(times) if times else None

    # ------------------------------------------------------------------ timers

    def _track(self, handle: Cancellable) -> None:
        self._handles[id(handle)] = handle

    def _cancel_handles(self) -> None:
        for handle in list(self._handles.values()):
            handle.cancel()
        self._handles.clear()

    def _schedule_timer(self, when: datetime, timer: TimerInput) -> None:
        holder: list[Any] = []

        def fire() -> None:
            if holder:
                self._handles.pop(id(holder[0]), None)
            self.post(timer)

        handle = self._scheduler.call_at(when, fire)
        holder.append(handle)
        self._track(handle)

    def _resolve_later(
        self,
        when: datetime,
        future: asyncio.Future[Any],
        value: Any,
        error: BaseException | None,
    ) -> None:
        # Answered at its time, not through the queue: it changes no state. A stop() before
        # then fails the future instead.
        self._next_later += 1
        key = self._next_later
        self._later[key] = future

        def fire() -> None:
            self._later.pop(key, None)
            if error is not None:
                _fail(future, error)
            else:
                _resolve(future, value)

        self._scheduler.call_at(when, fire)

    # ------------------------------------------------------------------ funding

    def _schedule_funding(self) -> None:
        when = self._scheduler.now() + timedelta(seconds=self.rules.config.funding_job_s)
        self._track(self._scheduler.call_at(when, self._funding_tick))

    def _funding_symbols(self, state: PaperVenueState) -> list[str]:
        """The perp markets whose funding rates the job reads: every market with a position,
        with an open or accepted order, or that the broker follows (a running grid's hold, a
        listener). Not only positions: a position opened between two job runs, just before a
        funding time, on a market the job never read, would miss that funding time's rate
        and its charge (§8.11)."""
        symbols = {symbol for account in state.accounts.values() for symbol in account.positions}
        symbols |= state.markets_with_live_orders()
        try:
            symbols |= set(self._followed_markets())
        except Exception:  # the positions and orders alone still cover what can be charged
            self._log.warning(
                f"paper-funding-followed:{self.venue.value}",
                "paper %s: the followed markets could not be read for funding",
                self.venue.value,
            )
        perps: list[str] = []
        for symbol in sorted(symbols):
            try:
                perp = market_assets(self.venue, symbol).market_type == MarketType.PERP
            except Exception as exc:  # pragma: no cover - every symbol here is canonical
                self._log.warning(
                    f"paper-funding-symbol:{self.venue.value}:{symbol}",
                    "paper %s: %s skipped by the funding job (%s)",
                    self.venue.value,
                    symbol,
                    type(exc).__name__,
                )
                perp = False
            if perp:
                perps.append(symbol)
        return perps

    def _funding_tick(self) -> None:
        """Every ``funding_job_s``: read the live funding rates of the perp markets this
        venue follows (``_funding_symbols``), and post them (the step records funding times
        that passed, and reports one that passed before its rate was ever read)."""
        if self._stopped:
            return
        try:
            if self._state is not None and self._halted is None:
                observations: list[FundingObservation] = []
                for symbol in self._funding_symbols(self._state):
                    try:
                        ticker = self._market.live_ticker(self.venue, symbol)
                    except Exception as exc:  # no reading: nothing is charged from it
                        self._log.warning(
                            f"paper-funding-ticker:{self.venue.value}:{symbol}",
                            "paper %s: no ticker for %s's funding (%s)",
                            self.venue.value,
                            symbol,
                            type(exc).__name__,
                        )
                        ticker = None
                    funding = ticker.funding if ticker is not None else None
                    if funding is None or funding.next_funding_time is None:
                        continue
                    observations.append(
                        FundingObservation(
                            symbol=symbol,
                            rate=funding.rate,
                            mark=ticker.mark if ticker is not None else None,
                            funding_time=funding.next_funding_time,
                            interval_hours=funding.interval_hours,
                        )
                    )
                if observations or self._state.funding_seen:
                    self.post(FundingInput(tuple(observations)))
        finally:
            if not self._stopped:
                self._schedule_funding()

    # ------------------------------------------------------------------ live markets

    def _report_live_markets(self) -> None:
        if self._state is None or self._on_live_markets is None:
            return
        live = self._state.markets_with_live_orders()
        if live != self._live_markets:
            self._live_markets = live
            self._on_live_markets(self.venue, set(live))


def _accepts_place(item: PaperInput, result: StepResult) -> bool:
    """Did this step ACCEPT the place ``item`` (stage it as a ``pending`` order)? A refused
    place (a definite ``rejected`` order, or a rate limit) is not an acceptance."""
    if not isinstance(item, PlaceInput):
        return False
    if any(ticket == item.ticket for ticket, _account, _id in result.place_pending):
        return True
    return any(  # simulate_place_unknown answers the accepted order at once
        reply.ticket == item.ticket
        and isinstance(reply.value, Order)
        and reply.value.state == OrderState.PENDING
        for reply in result.replies
    )


def _resolve(future: asyncio.Future[Any] | None, value: Any) -> None:
    if future is not None and not future.done():
        future.set_result(value)


def _fail(future: asyncio.Future[Any] | None, error: BaseException) -> None:
    if future is not None and not future.done():
        future.set_exception(error)


# Re-exported for the adapter's type hints.
Handler = Callable[[Any], Awaitable[None]]
