"""The order manager (Phase 4 contract §6; DECISIONS D-112, D-117 to D-119, D-129 to D-132).

Everything that sends, cancels or tracks an order goes through ``OrderManager``:

- ``place``: risk check, rate gate, risk check + reservation (one synchronous step), the
  client id and the order's row committed (write-ahead), then ONE send that is never cancelled
  or retried, with a 15 s deadline after which the outcome is "unknown" (§6.4);
- ``cancel``: a persisted request kept until the order is terminal (§6.5, ``cancels``);
- the account streams, fill attribution (late included), unknown outcomes (``unknown``),
  reconciliation (``reconcile``), the rate gates (``rate``) and the kill loop (``kill``).

Records are written only by each account's worker (``worker``); everything here reads memory
and hands changes to the worker as jobs.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import Counter
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal, Protocol

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import LighterAccountTier
from app.core.scheduler import Cancellable, Scheduler
from app.db.event_log import log_event
from app.domain.enums import OrderState, OrderType, TradingMode, VenueId
from app.domain.models import OrderRequest
from app.domain.order_state import TERMINAL_STATES
from app.orders.cancels import AttemptOutcome, CancelKeeper
from app.orders.client_ids import ClientIdAllocator, ClientIdsExhausted, ClientIdsUnavailable
from app.orders.context import CURRENT_ORDER_CONTEXT, order_context
from app.orders.kill import KillProgress, kill_cancel_all
from app.orders.limits import rate_limit_spec
from app.orders.rate import OrderRateGate, RateGateSnapshot
from app.orders.reconcile import Mismatch, Reconciler, ReconcileReport
from app.orders.records import FillRecord, ManagedOrder
from app.orders.store import AccountKey, AccountStore, BusyCounter
from app.orders.types import (
    AlertSink,
    CancelReason,
    OrderPurpose,
    PlaceIntent,
    Priority,
    RequestKind,
    RiskCheck,
)
from app.orders.unknown import UnknownResolver, lookup_priority
from app.orders.worker import (
    AccountWorker,
    AdvanceCounter,
    ApplyAmend,
    ApplyLookup,
    ApplyPlaceOutcome,
    BootLoad,
    InsertPending,
    JobOutcome,
    MarkUnknown,
    NoteCancelAttempt,
    RequestCancel,
    SetAmendUnconfirmed,
    StreamFill,
    StreamOrder,
    WorkerHooks,
)
from app.venues.base import (
    AdapterKey,
    AmendOutcomeUnknown,
    NotSupportedError,
    OrderNotOpen,
    OrderRejectedLocally,
    VenueAdapter,
)
from app.venues.errors import VenueRateLimited
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "CancelResult",
    "OrderListener",
    "OrderManager",
    "OrderManagerConfig",
    "OrderRefused",
]

MSG_NOT_RECORDED = "The order could not be recorded, so it was not sent: database error."
MSG_IDS_EXHAUSTED = "Client IDs for {venue} {account} are exhausted."
MSG_IDS_UNAVAILABLE = "Client IDs for {venue} {account} could not be reserved."
MSG_NO_ACCOUNT = "No paper account for {venue} {account}."
MSG_NOT_RUNNING = "The order manager is not running."
STOP_WAIT_S = 2.0  # stop(): how long in-flight places get to finish (real time, shutdown only)
LISTENER_ERROR_LOG_EVERY_S = 60.0


class OrderRefused(Exception):
    """The order was refused before anything was sent (risk, client ids, the database)."""

    def __init__(self, reasons: Iterable[str]) -> None:
        self.reasons: tuple[str, ...] = tuple(reasons) or ("Refused.",)
        super().__init__("; ".join(self.reasons))


@dataclass(frozen=True)
class CancelResult:
    client_id: str
    outcome: Literal["acknowledged", "not_open", "unknown", "already_closed", "requested"]
    detail: str | None


class OrderListener(Protocol):
    """Called inline by the worker after the event's transaction committed: return at once,
    never do I/O. A listener that raises is logged (throttled) and never stops delivery."""

    def on_order(self, order: ManagedOrder, previous: OrderState | None) -> None: ...

    def on_fill(self, fill: FillRecord) -> None: ...

    def on_reconciled(self, report: ReconcileReport) -> None: ...


@dataclass(frozen=True)
class OrderManagerConfig:
    reconcile_interval_s: float = 15.0
    place_timeout_s: float = 15.0
    client_id_block: int = 64
    closed_kept_in_memory: int = 500
    cancel_ack_wait_s: float = 5.0
    foreign_fill_grace_s: float = 30.0
    kill_round_s: float = 1.0
    kill_slow_after_s: float = 10.0
    kill_slow_round_s: float = 2.0


@dataclass
class _SendCall:
    """One place call in progress."""

    key: AdapterKey
    row_id: int
    call_id: int
    waiter: asyncio.Future[None]
    deadline: Cancellable | None = None
    send_done: bool = False


@dataclass
class _ListenerErrors:
    last_logged: dict[int, float] = field(default_factory=dict)


class OrderManager:
    def __init__(
        self,
        *,
        adapters: Mapping[AdapterKey, VenueAdapter],
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        scheduler: Scheduler,
        mode: TradingMode,
        risk: RiskCheck,
        alerts: AlertSink,
        config: OrderManagerConfig = OrderManagerConfig(),
        lighter_tier: LighterAccountTier = LighterAccountTier.STANDARD,
        market_usage: Callable[[VenueId, str], int | None] = lambda venue, window: None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.mode = TradingMode(mode)
        self.sessionmaker = sessionmaker
        self.clock = clock
        self.scheduler = scheduler
        self.alerts = alerts
        self.config = config
        self.lighter_tier = LighterAccountTier(lighter_tier)
        self._risk = risk
        self._adapters: dict[AdapterKey, VenueAdapter] = {}
        for (venue, account), adapter in adapters.items():
            venue = VenueId(venue)
            if adapter.venue_id != venue or adapter.account != account:
                raise ValueError(f"adapter for {venue} {account} is keyed wrongly")
            # Fail closed: in PAPER mode only simulated (paper) adapters may ever be given to
            # the order manager, so no real order can leave the process (Phase 4 rule 3).
            if self.mode == TradingMode.PAPER and type(adapter).simulated is not True:
                raise ValueError(
                    f"{get_venue(venue).name} {account}: PAPER mode trades on paper adapters only"
                )
            self._adapters[(venue, account)] = adapter
        self.allocator = ClientIdAllocator(sessionmaker, clock, block=config.client_id_block)
        # Database work outside the workers (client ids, reconciliation writes, the event log):
        # an idle probe for the replay harness (``app.core.scheduler.VirtualScheduler``).
        self.db_busy = BusyCounter()
        self._stores: dict[AdapterKey, AccountStore] = {}
        self._workers: dict[AdapterKey, AccountWorker] = {}
        self._gates: dict[AdapterKey, OrderRateGate] = {}
        for key in self._adapters:
            venue, account = key
            store = AccountStore(sessionmaker, AccountKey(self.mode, venue, account), self.db_busy)
            self._stores[key] = store
            self._workers[key] = AccountWorker(
                key=store.key,
                store=store,
                clock=clock,
                scheduler=scheduler,
                alerts=alerts,
                hooks=WorkerHooks(
                    on_committed=self._on_committed,
                    advance_counter=self._advance_counter_for(key),
                    send_in_flight=self.send_in_flight,
                ),
                closed_kept_in_memory=config.closed_kept_in_memory,
            )
            tier = self.lighter_tier if venue == VenueId.LIGHTER else None
            self._gates[key] = OrderRateGate(
                venue,
                account,
                rate_limit_spec(venue, tier),
                scheduler=scheduler,
                monotonic=monotonic,
                market_usage=self._market_usage_for(venue, market_usage),
            )
        self._listeners: list[OrderListener] = []
        self._owners: dict[int, OrderListener] = {}
        self._listener_errors = _ListenerErrors()
        self._call_ids = itertools.count(1)
        self._active_calls: set[int] = set()
        self._in_flight: dict[AdapterKey, int] = dict.fromkeys(self._adapters, 0)
        self._sending_rows: set[int] = set()
        self._send_tasks: set[asyncio.Task[Any]] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._attempting: set[tuple[AdapterKey, int]] = set()
        # Orders with a cancel() between persisting the request and its first attempt (how
        # many such calls): nobody else needs to hand that request to the keeper
        # (``_ensure_kept``).
        self._requesting: Counter[tuple[AdapterKey, int]] = Counter()
        # At most one single-order lookup in flight per order: a cancel answered "not open"
        # again and again must not pile lookups up on the rate gate.
        self._looking_up: set[tuple[AdapterKey, int]] = set()
        self.keeper = CancelKeeper(
            scheduler=scheduler,
            attempt=self._start_cancel_attempt,
            reconcile=self._reconcile_account_key,
            ack_wait_s=config.cancel_ack_wait_s,
        )
        self.resolver = UnknownResolver(self)
        self.reconciler = Reconciler(self)
        self._started = False
        self._stopping = False
        self.stale_updates = 0
        self.anomalies = 0

    @staticmethod
    def _market_usage_for(
        venue: VenueId, market_usage: Callable[[VenueId, str], int | None]
    ) -> Callable[[str], int | None]:
        def usage(window: str) -> int | None:
            try:
                return market_usage(venue, window)
            except Exception:  # unknown counts as "market data used its whole share"
                return None

        return usage

    def _advance_counter_for(self, key: AdapterKey) -> Callable[[int], Coroutine[Any, Any, None]]:
        async def advance(n: int) -> None:
            await self.allocator.advance_above(self.mode, key[0], key[1], n)

        return advance

    # --- lifecycle -------------------------------------------------------------------------

    async def start(self) -> None:
        """Boot: start the workers, load the records (every ``pending`` row becomes unknown),
        read the client-id counters, subscribe the account streams, resume kept cancels and
        the background jobs; the boot reconciliation runs in the background."""
        if self._started:
            return
        if CURRENT_ORDER_CONTEXT.get() is not None:
            raise RuntimeError("OrderManager.start() must not run inside an order context")
        add_probe = getattr(self.scheduler, "add_idle_probe", None)
        if add_probe is not None:
            add_probe(self.db_busy.idle)
        for worker in self._workers.values():
            worker.start()
            if add_probe is not None:
                add_probe(worker.idle)
        try:
            for venue, account in self._adapters:
                async with self.db_busy.track():
                    await self.allocator.load(self.mode, venue, account)
            boot_time = self.scheduler.now()
            for worker in self._workers.values():
                # A boot load that keeps failing (an unreadable order row) RAISES here after a
                # few attempts: the engine then starts without trading (UI and kill switch
                # reachable, arming refused) instead of never finishing its start.
                await worker.run(
                    BootLoad(boot_time=boot_time, closed_limit=self.config.closed_kept_in_memory)
                )
            await self.reconciler.load_open()
        except BaseException:
            # Nothing else started yet: stop the workers so no task outlives this failed start
            # (``stop()`` only stops a manager that started).
            for worker in self._workers.values():
                await worker.stop()
            raise
        for key, adapter in self._adapters.items():
            adapter.set_reconnect_listener(self._reconnect_listener_for(key))
            try:
                await adapter.subscribe_account(
                    self._order_handler_for(key), self._fill_handler_for(key)
                )
            except Exception as exc:
                # Reconciliation still corrects the records; the account stays usable.
                logger.error(
                    "Could not subscribe to %s %s's own orders (%s)",
                    key[0].value,
                    key[1],
                    type(exc).__name__,
                )
        self._started = True
        for key, worker in self._workers.items():
            self.keeper.resume(key, worker.live_records())
        self.resolver.start()
        self.reconciler.start_timers()
        for key in self._adapters:
            self.spawn(self.reconciler.run(key, "boot"))

    async def stop(self) -> None:
        """Stop the background jobs, unsubscribe, give in-flight places at most 2 s; NEVER
        cancels an order (resting orders outlive the process, D-103)."""
        if not self._started or self._stopping:
            return
        self._stopping = True
        self.resolver.stop()
        self.reconciler.stop()
        self.keeper.stop()
        for key, adapter in self._adapters.items():
            adapter.set_reconnect_listener(None)
            try:
                await adapter.unsubscribe_account()
            except Exception as exc:
                logger.warning(
                    "Could not unsubscribe from %s %s (%s)",
                    key[0].value,
                    key[1],
                    type(exc).__name__,
                )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STOP_WAIT_S
        if self._send_tasks:
            await asyncio.wait(set(self._send_tasks), timeout=STOP_WAIT_S)
        # Let each worker apply what has arrived (a no-op job is a barrier), within the budget.
        remaining = max(0.0, deadline - loop.time())
        barriers = [worker.enqueue(MarkUnknown(row_ids=())) for worker in self._workers.values()]
        if barriers:
            try:
                await asyncio.wait_for(asyncio.gather(*barriers), timeout=remaining or 0.01)
            except (TimeoutError, asyncio.CancelledError):
                logger.warning("Order workers did not finish their queue before shutdown")
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for worker in self._workers.values():
            await worker.stop()
        self._started = False

    # --- reads -----------------------------------------------------------------------------

    def trading_adapters(self) -> Mapping[AdapterKey, VenueAdapter]:
        return MappingProxyType(self._adapters)

    def workers(self) -> Mapping[AdapterKey, AccountWorker]:
        return MappingProxyType(self._workers)

    def store(self, key: AdapterKey) -> AccountStore:
        return self._stores[key]

    def gate(self, key: AdapterKey) -> OrderRateGate:
        return self._gates[key]

    def open_orders(
        self,
        *,
        venue: VenueId | None = None,
        account: str | None = None,
        symbol: str | None = None,
        grid_id: int | None = None,
    ) -> list[ManagedOrder]:
        found: list[ManagedOrder] = []
        for (v, a), worker in self._workers.items():
            if venue is not None and v != VenueId(venue):
                continue
            if account is not None and a != account:
                continue
            for record in worker.live_records():
                if symbol is not None and record.symbol != symbol:
                    continue
                if grid_id is not None and record.owner.grid_id != grid_id:
                    continue
                found.append(record)
        return sorted(found, key=lambda r: r.row_id)

    def order(self, venue: VenueId, account: str, client_id: str) -> ManagedOrder | None:
        worker = self._workers.get((VenueId(venue), account))
        return worker.by_client_id(client_id) if worker is not None else None

    def owned(self, grid_id: int, *, live_only: bool = True) -> list[ManagedOrder]:
        found = [
            record
            for worker in self._workers.values()
            for record in worker.records()
            if record.owner.grid_id == grid_id and (record.live or not live_only)
        ]
        return sorted(found, key=lambda r: r.row_id)

    def foreign_open_count(self, venue: VenueId, account: str, symbol: str | None = None) -> int:
        worker = self._workers.get((VenueId(venue), account))
        if worker is None:
            return 0
        return sum(1 for o in worker.foreign_open.values() if symbol is None or o.symbol == symbol)

    def in_flight(self, venue: VenueId, account: str) -> int:
        return self._in_flight.get((VenueId(venue), account), 0)

    def is_active_call(self, call_id: int) -> bool:
        return call_id in self._active_calls

    def send_in_flight(self, row_id: int) -> bool:
        """Is a place call for this order row still running?"""
        return row_id in self._sending_rows

    def rate_snapshot(self) -> list[RateGateSnapshot]:
        now = self.scheduler.now()
        return [gate.snapshot(now) for gate in self._gates.values()]

    # --- listeners -------------------------------------------------------------------------

    def add_listener(self, listener: OrderListener) -> None:
        """Every event (alerts, counters)."""
        self._listeners.append(listener)

    def remove_listener(self, listener: OrderListener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def register_owner(self, grid_id: int, listener: OrderListener) -> None:
        """Only that grid's events."""
        self._owners[grid_id] = listener

    def unregister_owner(self, grid_id: int) -> None:
        self._owners.pop(grid_id, None)

    def _safe_call(self, listener: object, method: str, *args: Any) -> None:
        try:
            getattr(listener, method)(*args)
        except Exception:
            now = time.monotonic()
            ident = id(listener)
            last = self._listener_errors.last_logged.get(ident)
            if last is None or now - last >= LISTENER_ERROR_LOG_EVERY_S:
                self._listener_errors.last_logged[ident] = now
                logger.exception("An order listener raised in %s (logged once a minute)", method)

    def _deliver_order(self, record: ManagedOrder, previous: OrderState | None) -> None:
        for listener in list(self._listeners):
            self._safe_call(listener, "on_order", record, previous)
        grid_id = record.owner.grid_id
        owner = self._owners.get(grid_id) if grid_id is not None else None
        if owner is not None:
            self._safe_call(owner, "on_order", record, previous)

    def _deliver_fill(self, fill: FillRecord) -> None:
        for listener in list(self._listeners):
            self._safe_call(listener, "on_fill", fill)
        grid_id = fill.owner.grid_id if fill.owner is not None else None
        owner = self._owners.get(grid_id) if grid_id is not None else None
        if owner is not None:
            self._safe_call(owner, "on_fill", fill)

    def deliver_reconciled(self, report: ReconcileReport) -> None:
        for listener in [*self._listeners, *self._owners.values()]:
            self._safe_call(listener, "on_reconciled", report)

    def _on_committed(self, worker: AccountWorker, outcome: JobOutcome) -> None:
        """After every committed job (the worker calls this inline)."""
        key = (worker.key.venue, worker.key.account)
        self.stale_updates += outcome.stale
        for detail in outcome.anomalies:
            self.anomalies += 1
            logger.warning("Order anomaly on %s %s: %s", key[0].value, key[1], detail)
            self.reconciler.request(key, "anomaly")
        if outcome.replace_memory:
            return  # the boot load: nobody is listening yet, and nothing "changed"
        for fill in outcome.fills:  # a fill before the order update it caused
            self._deliver_fill(fill)
        for row_id, record in sorted(outcome.orders.items()):
            previous = outcome.previous.get(row_id)
            self._deliver_order(record, previous)
            if previous in TERMINAL_STATES and record.cancel_wanted:
                # Reopened by reconciliation (``terminal_but_open``) while it still carries the
                # cancel request it had before it went terminal: the keeper dropped that request
                # when the record went terminal, so it takes it back now, with an attempt at
                # once. Nobody else would send it: ``cancel()`` answers "requested" for a record
                # that has one, and the runners read ``cancel_wanted`` (D-130).
                self.keeper.resume(key, [record])
            else:
                self.keeper.on_record(key, record, row_id in outcome.venue_updates)

    # --- streams ---------------------------------------------------------------------------

    def _order_handler_for(self, key: AdapterKey) -> Callable[[Any], Coroutine[Any, Any, None]]:
        worker = self._workers[key]

        async def on_order(order: Any) -> None:
            worker.enqueue(StreamOrder(order=order))  # only enqueue: never block the stream

        return on_order

    def _fill_handler_for(self, key: AdapterKey) -> Callable[[Any], Coroutine[Any, Any, None]]:
        worker = self._workers[key]

        async def on_fill(fill: Any) -> None:
            worker.enqueue(StreamFill(fill=fill, received_at=self.clock()))

        return on_fill

    def _reconnect_listener_for(self, key: AdapterKey) -> Callable[[], None]:
        def reconnected() -> None:
            self.reconciler.request(key, "reconnect")

        return reconnected

    # --- background tasks ------------------------------------------------------------------

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Run ``coro`` as a tracked background task (cancelled at stop; errors logged)."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Order manager background task failed (%s): %s", type(exc).__name__, exc)

    # --- place (the write-ahead protocol, §6.4) ----------------------------------------------

    async def place(self, intent: PlaceIntent) -> ManagedOrder:
        """Place one order: refused with ``OrderRefused`` (nothing sent), or the record after
        the place answer was applied, or at the 15 s deadline (then ``pending`` and unknown:
        the send is never cancelled, never re-sent, and its late answer is still applied)."""
        venue = VenueId(intent.venue)
        key = (venue, intent.account)
        name = get_venue(venue).name
        if not self._started or self._stopping:
            raise OrderRefused([MSG_NOT_RUNNING])
        adapter = self._adapters.get(key)
        if adapter is None:
            raise OrderRefused([MSG_NO_ACCOUNT.format(venue=name, account=intent.account)])
        worker = self._workers[key]
        # 1. The risk engine, read-only.
        verdict = self._risk.check_place(intent)
        if not verdict.ok:
            raise OrderRefused(verdict.reasons)
        # 2. The rate gate.
        await self._gates[key].acquire(RequestKind.PLACE, intent.priority)
        # 3. The full check again plus a reservation, in one synchronous call.
        verdict = self._risk.reserve(intent)
        if not verdict.ok:
            raise OrderRefused(verdict.reasons)
        # 4. The client id and the order's row, committed BEFORE the send.
        refusal: list[str] | None = None
        row_id = 0
        request: OrderRequest | None = None
        try:
            async with self.db_busy.track():
                client_id = await self.allocator.next(self.mode, venue, intent.account)
            request = OrderRequest(
                client_id=client_id,
                venue=venue,
                account=intent.account,
                symbol=intent.symbol,
                side=intent.side,
                order_type=OrderType.LIMIT,
                price=intent.price,
                size=intent.size,
                time_in_force=intent.time_in_force,
                post_only=intent.post_only,
                reduce_only=intent.reduce_only,
            )
            insert = worker.enqueue(
                InsertPending(
                    intent=intent, client_id=client_id, absent_grace_s=adapter.absent_grace_s
                )
            )
            try:
                row_id = await asyncio.shield(insert)
            except asyncio.CancelledError:
                # The caller stopped waiting. If the row still gets committed it is never
                # sent: mark it unknown, so the resolver settles it (as absent) like a crash.
                insert.add_done_callback(lambda done: self._orphan_insert(worker, done))
                raise
        except ClientIdsExhausted:
            refusal = [MSG_IDS_EXHAUSTED.format(venue=name, account=intent.account)]
        except ClientIdsUnavailable:
            refusal = [MSG_IDS_UNAVAILABLE.format(venue=name, account=intent.account)]
        except ValidationError as exc:
            fields = sorted({str(err["loc"][0]) if err["loc"] else "order" for err in exc.errors()})
            refusal = [f"The order is not valid ({', '.join(fields)})."]
        except asyncio.CancelledError:
            raise
        except Exception:
            # Nothing is sent. If the row's commit landed although it reported an error, the
            # worker settles that row (``RejectUnsent``: rejected, never sent) before it
            # applies anything else of this account.
            refusal = [MSG_NOT_RECORDED]
        finally:
            # From here the order counts through its record (or nothing was recorded).
            if verdict.reservation_id is not None:
                self._risk.release(verdict.reservation_id)
        if refusal is not None or request is None:
            raise OrderRefused(refusal or [MSG_NOT_RECORDED])
        # 5. Send, exactly once.
        call_id = next(self._call_ids)
        self._active_calls.add(call_id)
        self._in_flight[key] += 1
        self._sending_rows.add(row_id)
        call = _SendCall(key, row_id, call_id, asyncio.get_running_loop().create_future())
        with order_context(intent.owner, call_id):
            # The task copies the context, so the trading permit sees this call; the block
            # resets it for everything else.
            task = asyncio.create_task(
                adapter.place_order(request), name=f"place-{venue.value}-{request.client_id}"
            )
        self._send_tasks.add(task)
        call.deadline = self.scheduler.call_at(
            self.scheduler.now() + timedelta(seconds=self.config.place_timeout_s),
            lambda: self._on_place_deadline(call),
        )
        task.add_done_callback(lambda finished: self._on_send_done(call, finished))
        try:
            await asyncio.shield(call.waiter)
        except asyncio.CancelledError:
            raise  # the caller stopped waiting; the send and its answer go on regardless
        record = worker.get(row_id)
        if record is None:  # pragma: no cover - a just-placed order is always in memory
            raise RuntimeError(f"order row {row_id} vanished from memory")
        return record

    @staticmethod
    def _orphan_insert(worker: AccountWorker, done: asyncio.Future[Any]) -> None:
        if not done.cancelled() and done.exception() is None:
            worker.enqueue(MarkUnknown(row_ids=(int(done.result()),)))

    def _on_place_deadline(self, call: _SendCall) -> None:
        call.deadline = None
        if not call.send_done:
            # The send is NOT cancelled and NOT retried: its outcome is unknown until resolved.
            self._workers[call.key].enqueue(MarkUnknown(row_ids=(call.row_id,)))
        if not call.waiter.done():
            call.waiter.set_result(None)

    def _on_send_done(self, call: _SendCall, task: asyncio.Task[Any]) -> None:
        call.send_done = True
        self._send_tasks.discard(task)
        self._in_flight[call.key] = max(0, self._in_flight[call.key] - 1)
        self._active_calls.discard(call.call_id)
        self._sending_rows.discard(call.row_id)
        result: Any = None
        error: BaseException | None = None
        if task.cancelled():
            error = RuntimeError("the place call was cancelled")
        else:
            error = task.exception()
            if error is None:
                result = task.result()
        future = self._workers[call.key].enqueue(
            ApplyPlaceOutcome(row_id=call.row_id, result=result, error=error)
        )

        def applied(_: asyncio.Future[Any]) -> None:
            if call.deadline is not None:
                call.deadline.cancel()
                call.deadline = None
            if not call.waiter.done():
                call.waiter.set_result(None)

        future.add_done_callback(applied)

    # --- cancel (§6.5) ---------------------------------------------------------------------

    async def cancel(
        self,
        venue: VenueId,
        account: str,
        client_id: str,
        *,
        reason: CancelReason,
        detail: str = "",
    ) -> CancelResult:
        """Persist a cancel request and send the first attempt; the keeper sends it again until
        the order is terminal. Not permit-gated, not risk-checked; URGENT at the rate gate."""
        key = (VenueId(venue), account)
        worker = self._workers.get(key)
        if worker is None:
            return CancelResult(client_id, "already_closed", "no trading adapter for this account")
        record = worker.by_client_id(client_id)
        if record is None or not record.live:
            return CancelResult(client_id, "already_closed", None)
        if record.cancel_requested_at is not None:
            # Already requested: nothing to persist. The keeper must be sending it, though; if
            # it is not (and no attempt is running), it takes the request back. Any idempotent
            # re-request (a disarm, the kill switch, a runner) therefore heals a forgotten one.
            self._ensure_kept(key, record)
            return CancelResult(client_id, "requested", None)
        row_key = (key, record.row_id)
        self._requesting[row_key] += 1
        try:
            updated, newly = await worker.run(
                RequestCancel(row_id=record.row_id, reason=CancelReason(reason), detail=detail)
            )
            if not newly:
                live = updated is not None and updated.cancel_wanted
                return CancelResult(client_id, "requested" if live else "already_closed", None)
            self._log_cancel(updated, CancelReason(reason), detail)
            if not self._started or self._stopping:
                return CancelResult(client_id, "requested", None)  # persisted; resumes at boot
            outcome, error = await self._cancel_attempt(key, updated.row_id)
            return CancelResult(client_id, outcome, error)
        finally:
            self._requesting[row_key] -= 1
            if self._requesting[row_key] <= 0:
                del self._requesting[row_key]

    async def cancel_owned(
        self,
        grid_id: int,
        *,
        purposes: frozenset[OrderPurpose] | None = None,
        reason: CancelReason,
        detail: str = "",
    ) -> list[CancelResult]:
        records = [
            record
            for record in self.owned(grid_id)
            if purposes is None or record.owner.purpose in purposes
        ]
        results = await asyncio.gather(
            *(
                self.cancel(r.venue, r.account, r.client_id, reason=reason, detail=detail)
                for r in records
            )
        )
        return list(results)

    def _ensure_kept(self, key: AdapterKey, record: ManagedOrder) -> None:
        """Hand a live record's persisted cancel request back to the keeper when nothing is
        sending it (no keeper entry and no attempt running)."""
        if not self._started or self._stopping or not record.cancel_wanted:
            return  # not running: ``start()`` resumes every request
        row_key = (key, record.row_id)
        if (
            self.keeper.is_tracking(key, record.row_id)
            or row_key in self._attempting
            or self._requesting[row_key] > 0  # a cancel() is about to send the first attempt
        ):
            return
        logger.warning(
            "The cancel request of order %s on %s %s goes back to the cancel keeper",
            record.client_id,
            key[0].value,
            key[1],
        )
        self.keeper.resume(key, [record])

    def _log_cancel(self, record: ManagedOrder, reason: CancelReason, detail: str) -> None:
        owner = record.owner
        who = (
            f"{owner.purpose.value} grid {owner.grid_id}"
            if owner.grid_id is not None
            else (owner.purpose.value)
        )
        message = f"Cancel {record.client_id} ({who}): {reason.value}" + (
            f": {detail}" if detail else ""
        )
        source = f"grid:{owner.grid_id}" if owner.grid_id is not None else "orders"
        self.spawn(self.logged("info", source, message))

    async def logged(
        self, level: str, source: str, message: str, data: dict[str, Any] | None = None
    ) -> None:
        """``log_event`` with the database work tracked (see ``db_busy``)."""
        async with self.db_busy.track():
            await log_event(self.sessionmaker, level, source, message, data, now=self.clock())

    def _start_cancel_attempt(self, account_key: object, row_id: int) -> None:
        """The keeper's callback (a timer or a live update): one attempt as a task."""
        if not self._started or self._stopping:
            return
        key = account_key  # an AdapterKey
        self.spawn(self._cancel_attempt(key, row_id))  # type: ignore[arg-type]

    def _reconcile_account_key(self, account_key: object) -> None:
        self.reconciler.request(account_key, "anomaly")  # type: ignore[arg-type]

    async def _cancel_attempt(
        self, key: AdapterKey, row_id: int
    ) -> tuple[
        Literal["acknowledged", "not_open", "unknown", "already_closed", "requested"], str | None
    ]:
        """One cancel attempt (by client id, so it also reaches a ``pending`` order)."""
        if (key, row_id) in self._attempting:
            return "requested", None
        self._attempting.add((key, row_id))
        try:
            worker = self._workers[key]
            record = worker.get(row_id)
            if record is None or not record.live:
                return "already_closed", None
            await self._gates[key].acquire(RequestKind.CANCEL, Priority.URGENT)
            record = worker.get(row_id)
            if record is None or not record.live:
                return "already_closed", None
            worker.enqueue(NoteCancelAttempt(row_id=row_id, at=self.scheduler.now()))
            outcome: AttemptOutcome
            error: str | None = None
            try:
                await self._adapters[key].cancel_order(record.symbol, client_id=record.client_id)
                outcome = "acknowledged"
            except OrderNotOpen as exc:
                outcome = "not_open"
                error = str(exc)
                current = worker.get(row_id)
                if (
                    current is not None
                    and current.state in (OrderState.RESTING, OrderState.PARTIALLY_FILLED)
                    and (key, row_id) not in self._looking_up
                ):
                    # The venue says it is closed although we have it open: learn how.
                    self.spawn(self._lookup(key, row_id))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # CancelOutcomeUnknown, rate limits, anything unclear
                outcome = "unknown"
                error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            self.keeper.attempt_done(key, worker.get(row_id), outcome)
            return outcome, error
        except asyncio.CancelledError:
            # The caller stopped waiting (its task was cancelled) before this attempt finished:
            # it counts as unclear, and the keeper still schedules the next one (a stopped
            # keeper, at shutdown, schedules nothing).
            self.keeper.attempt_done(key, self._workers[key].get(row_id), "unknown")
            raise
        finally:
            self._attempting.discard((key, row_id))

    async def _lookup(self, key: AdapterKey, row_id: int) -> None:
        """Look one order up and merge the answer (one lookup per order at a time)."""
        if (key, row_id) in self._looking_up:
            return
        self._looking_up.add((key, row_id))
        try:
            worker = self._workers[key]
            record = worker.get(row_id)
            if record is None or not record.live:
                return
            await self._gates[key].acquire(RequestKind.LOOKUP, lookup_priority(record))
            order = await self._adapters[key].get_order(record.symbol, client_id=record.client_id)
            if order is not None:
                await worker.run(ApplyLookup(row_id=row_id, order=order))
        finally:
            self._looking_up.discard((key, row_id))

    # --- amend (Phase 5 path, §6.6) ----------------------------------------------------------

    async def amend(
        self,
        order: ManagedOrder,
        *,
        price: Decimal | None = None,
        size: Decimal | None = None,
    ) -> ManagedOrder:
        """Amend a live order (not used by the runner in Phase 4; paper adapters refuse with
        ``NotSupportedError``). An unclear answer marks the order ``amend_unconfirmed`` and
        schedules a lookup; the amend is never re-sent."""
        key = (order.venue, order.account)
        adapter = self._adapters.get(key)
        if adapter is None or not self._started or self._stopping:
            raise OrderRefused(
                [
                    MSG_NOT_RUNNING
                    if adapter
                    else MSG_NO_ACCOUNT.format(
                        venue=get_venue(order.venue).name, account=order.account
                    )
                ]
            )
        verdict = self._risk.check_amend(order, price, size)
        if not verdict.ok:
            raise OrderRefused(verdict.reasons)
        worker = self._workers[key]
        await self._gates[key].acquire(RequestKind.PLACE, Priority.EXIT)
        call_id = next(self._call_ids)
        self._active_calls.add(call_id)
        with order_context(order.owner, call_id):
            task = asyncio.create_task(
                adapter.amend_order(order.as_order(), price=price, size=size)
            )
        task.add_done_callback(lambda _t: self._active_calls.discard(call_id))
        try:
            result = await asyncio.shield(task)
        except (OrderRejectedLocally, NotSupportedError) as exc:
            reasons = exc.errors if isinstance(exc, OrderRejectedLocally) else [str(exc)]
            raise OrderRefused(reasons) from exc
        except VenueRateLimited as exc:
            raise OrderRefused(["The venue rate-limited the amend; it was not sent."]) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # AmendOutcomeUnknown or anything unclear: never re-sent
            if not isinstance(exc, AmendOutcomeUnknown):
                logger.warning("Amend of %s had an unclear answer (%s)", order.client_id, exc)
            await worker.run(SetAmendUnconfirmed(row_id=order.row_id, value=True))
            self.spawn(self._lookup(key, order.row_id))
            record = worker.get(order.row_id)
            return record if record is not None else order
        updated = await worker.run(ApplyAmend(row_id=order.row_id, order=result))
        return updated if updated is not None else order

    # --- reconciliation (§6.9) -------------------------------------------------------------

    async def reconcile(self, venue: VenueId, account: str, trigger: str) -> ReconcileReport:
        return await self.reconciler.run((VenueId(venue), account), trigger)

    async def reconcile_all(self, trigger: str) -> list[ReconcileReport]:
        return list(
            await asyncio.gather(*(self.reconciler.run(key, trigger) for key in self._adapters))
        )

    def request_reconcile(self, venue: VenueId, account: str, trigger: str) -> None:
        self.reconciler.request((VenueId(venue), account), trigger)

    def set_position_expectation(
        self, provider: Callable[[VenueId, str], Mapping[str, Decimal | None]]
    ) -> None:
        self.reconciler.set_position_expectation(provider)

    def report_mismatch(self, mismatch: Mismatch, *, venue: VenueId, account: str) -> None:
        self.reconciler.report((VenueId(venue), account), mismatch)

    def resolve_reported_mismatch(self, key: str, *, venue: VenueId, account: str) -> None:
        self.reconciler.resolve_reported((VenueId(venue), account), key)

    def open_mismatches(
        self, *, grid_id: int | None = None, kinds: frozenset[str] | None = None
    ) -> list[Mismatch]:
        return self.reconciler.open_mismatches(grid_id=grid_id, kinds=kinds)

    @property
    def boot_reconciled(self) -> bool:
        return self.reconciler.boot_reconciled()

    def boot_reconciled_ok(self, venue: VenueId, account: str) -> bool:
        return self.reconciler.boot_reconciled_ok((VenueId(venue), account))

    # --- the kill switch (§6.12) -------------------------------------------------------------

    async def kill_cancel_all(self, *, on_progress: Callable[[KillProgress], None]) -> None:
        await kill_cancel_all(self, on_progress=on_progress)

    # --- client-id counter (used by reconciliation through the worker) ------------------------

    async def advance_counter(self, venue: VenueId, account: str, n: int) -> None:
        await self._workers[(VenueId(venue), account)].run(AdvanceCounter(n=n))
