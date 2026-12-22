"""One writer per order record: the account worker (Phase 4 contract §6.2, D-129).

Every change to an account's ``ManagedOrder`` and ``FillRecord`` records is a JOB processed by
that account's worker, strictly in arrival order. For each job the worker:

1. computes the new records on copies (memory is not touched yet);
2. commits them in ONE database transaction;
3. swaps them into memory, increments the account's ``event_seq`` and stamps it on every
   changed record (reconciliation uses it to skip records that changed after its snapshot);
4. resolves the job's future;
5. notifies listeners (through the order manager's hook).

A commit that fails leaves memory unchanged. ``InsertPending`` returns the error to its caller
(nothing was sent), and so does ``BootLoad`` after ``BOOT_LOAD_ATTEMPTS`` (one unreadable row
must fail the start, not hang it). Every other job is retried IN PLACE every second, and the
worker processes nothing else for that account meanwhile: no later event is ever applied over
a missing earlier one (fail closed). After 3 failures the alert ``order_store_failed`` goes out.

A commit can also LAND and still report an error (a lost COMMIT acknowledgement). The retry
then finds its own earlier writes. For record updates that is harmless (they are written again
with the same values), but a fill the retry finds "already stored" or "already attributed"
would never reach its grid. So the fill jobs remember, on the job (``Job.carry``), what their
first attempt read before it wrote; a retry delivers every fill that an earlier attempt of the
SAME job stored or attributed. Nothing else writes this account's fills meanwhile: the worker
is their only writer, and it processes nothing else while it retries.

``InsertPending`` is never retried, so its landed-but-errored commit is settled by a follow-up
job instead (Phase 4 review, round 2): ``RejectUnsent`` runs at once, before any other job of
the account, and is retried in place like the others. ``place()`` refused the order, so it was
never sent: if the row exists after all it becomes ``rejected`` (``REJECT_REASON_UNSENT``) and
goes into memory. Left alone it would be a "ghost" ``pending`` row the database views count,
which the next boot would load as an unknown order next to the rung's real one.

The worker never calls an adapter: adapter calls (place, cancel, lookups, reads) happen in the
order manager's own tasks, which hand their results to the worker as jobs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock
from app.core.scheduler import Scheduler, sleep_until
from app.domain.enums import OrderState, TimeInForce
from app.domain.models import Fill, Order
from app.domain.order_state import TERMINAL_STATES
from app.orders.client_ids import decode_client_id
from app.orders.context import CURRENT_ORDER_CONTEXT
from app.orders.merge import MergeResult, merge_venue_update
from app.orders.records import FillRecord, ManagedOrder
from app.orders.store import (
    AccountKey,
    AccountStore,
    StoredMismatchValues,
    UnreadableOrderRow,
)
from app.orders.types import AlertSink, CancelReason, PlaceIntent
from app.venues.base import NotSupportedError, OrderRejectedLocally
from app.venues.errors import VenueRateLimited
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "REJECT_REASON_UNSENT",
    "AccountWorker",
    "AdvanceCounter",
    "ApplyAmend",
    "ApplyLookup",
    "ApplyPlaceOutcome",
    "BootLoad",
    "InsertPending",
    "Job",
    "JobOutcome",
    "MarkUnknown",
    "MarkVanished",
    "NoteCancelAttempt",
    "ReconcileInsertFill",
    "ReconcileReplace",
    "RejectUnsent",
    "RequestCancel",
    "ResolveAbsent",
    "SetAmendUnconfirmed",
    "StreamFill",
    "StreamOrder",
]

RETRY_EVERY_S = 1.0  # a failed commit is retried in place this often
ALERT_AFTER_FAILURES = 3
# The boot load fails to its caller (``OrderManager.start()``) after this many attempts: enough
# to ride out a database that is briefly busy at start, without hanging the start for ever.
BOOT_LOAD_ATTEMPTS = 3
# The reject reason of an order whose row was stored although its commit reported an error:
# ``place()`` had refused it, so it was never sent (``RejectUnsent``).
REJECT_REASON_UNSENT = "not sent: the record's commit reported an error"


# --------------------------------------------------------------------------- jobs


@dataclass(eq=False)
class Job:
    """Base of every job. The worker resolves ``future`` when the job is done.

    ``carry`` survives between ATTEMPTS of the same job (it is not part of any transaction): a
    fill job notes there what its first attempt found before writing, so a retry can tell its
    own earlier, landed writes from older ones (see the module docstring)."""

    future: asyncio.Future[Any] | None = field(default=None, init=False, repr=False)
    carry: dict[str, Any] = field(default_factory=dict, init=False, repr=False)


@dataclass(eq=False)
class BootLoad(Job):
    """Load the account's records; every ``pending`` row becomes an unknown outcome (§6.8)."""

    boot_time: datetime
    closed_limit: int = 500


@dataclass(eq=False)
class InsertPending(Job):
    """Write-ahead: commit the order's row (``pending``) BEFORE it is sent (§6.4)."""

    intent: PlaceIntent
    client_id: str
    absent_grace_s: float | None


@dataclass(eq=False)
class RejectUnsent(Job):
    """Settle an ``InsertPending`` whose commit reported an error (never queued by callers: the
    worker runs it straight after that failure, before anything else of the account).

    The commit may have landed all the same. Nothing was sent (``place()`` refused the order), so
    that row, when it exists and is really this insert's (``created_at`` is the failed attempt's
    time), becomes ``rejected`` with ``REJECT_REASON_UNSENT``. An older row that merely has the
    same client id (a counter behind the stored rows) is never touched."""

    client_id: str
    intent: PlaceIntent
    created_at: datetime


@dataclass(eq=False)
class ApplyPlaceOutcome(Job):
    """The place call's answer: an ``Order`` (merged like any venue update) or an exception."""

    row_id: int
    result: Order | None = None
    error: BaseException | None = None


@dataclass(eq=False)
class MarkUnknown(Job):
    """The place deadline passed (or boot): the outcome is unknown; never re-sent."""

    row_ids: tuple[int, ...]


@dataclass(eq=False)
class StreamOrder(Job):
    order: Order


@dataclass(eq=False)
class StreamFill(Job):
    fill: Fill
    received_at: datetime


@dataclass(eq=False)
class ApplyLookup(Job):
    """A single-order lookup's answer (merged; guarded)."""

    row_id: int
    order: Order


@dataclass(eq=False)
class RequestCancel(Job):
    """Persist a cancel request (§6.5). Result: (record, newly_requested)."""

    row_id: int
    reason: CancelReason
    detail: str = ""


@dataclass(eq=False)
class NoteCancelAttempt(Job):
    row_id: int
    at: datetime


@dataclass(eq=False)
class ResolveAbsent(Job):
    """``pending`` -> ``rejected`` once the venue has no record of it after its grace (§6.8).
    Re-checked inside the job: still pending, no fill references it, no send in flight."""

    row_id: int
    read_started_at: datetime
    # The info mismatch ``pending_absent``, stored in the same transaction as the rejection.
    mismatch: StoredMismatchValues | None = None


@dataclass(eq=False)
class ReconcileReplace(Job):
    """Reconciliation: the venue is the truth (unguarded, D-031); the mismatch is recorded in
    the same transaction. Skipped when the record changed after the snapshot began.

    ``absent_grace_s`` is the adapter's (§6.8): when the venue's version is ``pending``, the
    record becomes an unknown outcome again with that much grace from now."""

    run_id: int
    start_seq: int
    snapshot_start: datetime
    row_id: int
    order: Order
    mismatch: StoredMismatchValues
    absent_grace_s: float | None = None


@dataclass(eq=False)
class ReconcileInsertFill(Job):
    """Reconciliation step 3: store venue fills we did not have (attributed like a stream
    fill), and attribute owner-less fills whose decoded client id now has a row. Result:
    the ids of the fills that were missing."""

    run_id: int
    fills: tuple[Fill, ...]
    received_at: datetime
    # Owner-less fills with venue time from here on are re-checked for late attribution (the
    # run's read window; None = all of them).
    since: datetime | None = None


@dataclass(eq=False)
class MarkVanished(Job):
    """Reconciliation step 5 (two runs agree): the order is gone from the venue. ``filled``
    when fully filled, else ``cancelled`` keeping the filled size. Unguarded."""

    run_id: int
    start_seq: int
    row_id: int
    mismatch: StoredMismatchValues


@dataclass(eq=False)
class AdvanceCounter(Job):
    """Move the client-id counter above ``n`` (an id seen at the venue)."""

    n: int


@dataclass(eq=False)
class SetAmendUnconfirmed(Job):
    row_id: int
    value: bool


@dataclass(eq=False)
class ApplyAmend(Job):
    """An amend's answer (Phase 5 path): the new price and size, then the usual merge."""

    row_id: int
    order: Order


# --------------------------------------------------------------------------- outcomes


@dataclass
class JobOutcome:
    """What one committed job changed, for the swap and the listeners."""

    result: Any = None
    # Final version of every changed record, by row id, and its state before the job (None for
    # a record the job created).
    orders: dict[int, ManagedOrder] = field(default_factory=dict)
    previous: dict[int, OrderState | None] = field(default_factory=dict)
    # Records whose change came from the venue (place answer, stream, lookup, reconciliation):
    # the cancel keeper re-sends a pending cancel at once when one of these shows it live.
    venue_updates: set[int] = field(default_factory=set)
    # Attributed fills to notify (new, or attributed late), in order.
    fills: list[FillRecord] = field(default_factory=list)
    anomalies: list[str] = field(default_factory=list)
    stale: int = 0
    foreign: list[Order] = field(default_factory=list)  # foreign stream orders (venue caps)
    replace_memory: bool = False  # BootLoad: memory becomes exactly ``orders``


@dataclass(frozen=True)
class WorkerHooks:
    """What the worker needs from the order manager."""

    on_committed: Callable[[AccountWorker, JobOutcome], None]
    advance_counter: Callable[[int], Awaitable[None]]
    send_in_flight: Callable[[int], bool]  # is a place call for this row still running?


class _Tx:
    """A job's view while it computes: memory plus the job's own staged changes, and the
    database (inside the job's transaction) for records no longer in memory."""

    def __init__(
        self,
        worker: AccountWorker,
        session: AsyncSession,
        now: datetime,
        carry: dict[str, Any] | None = None,
    ) -> None:
        self.worker = worker
        self.session = session
        self.now = now
        self.outcome = JobOutcome()
        self._dirty: set[int] = set()  # staged versions that still have to be written
        # The job's notes from earlier attempts (``Job.carry``).
        self.carry: dict[str, Any] = carry if carry is not None else {}

    def get(self, row_id: int) -> ManagedOrder | None:
        return self.outcome.orders.get(row_id) or self.worker._orders.get(row_id)

    async def load(self, row_id: int) -> ManagedOrder | None:
        record = self.get(row_id)
        if record is None:
            record = await self.worker._store.order_by_row_id(self.session, row_id)
        return record

    async def find(
        self, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> ManagedOrder | None:
        """Our record for this client id (or venue order id): memory first, then the database
        (a closed order that left memory). None = not ours (§6.3)."""
        if client_id is not None:
            for record in self.outcome.orders.values():
                if record.client_id == client_id:
                    return record
            row_id = self.worker._by_client.get(client_id)
            if row_id is not None:
                return self.get(row_id)
            stored = await self.worker._store.order_by_client_id(self.session, client_id)
            if stored is not None:
                return self.outcome.orders.get(stored.row_id) or stored
        if venue_order_id is not None:
            for record in self.outcome.orders.values():
                if record.venue_order_id == venue_order_id:
                    return record
            row_id = self.worker._by_voi.get(venue_order_id)
            if row_id is not None:
                return self.get(row_id)
            stored = await self.worker._store.order_by_venue_order_id(self.session, venue_order_id)
            if stored is not None:
                return self.outcome.orders.get(stored.row_id) or stored
        return None

    def stage(self, before: ManagedOrder | None, after: ManagedOrder, *, venue: bool) -> None:
        """Record ``after`` as the new version (written at the end of the job)."""
        after = after.replace(updated_at=self.now)
        if after.row_id not in self.outcome.previous:
            self.outcome.previous[after.row_id] = before.state if before is not None else None
        self.outcome.orders[after.row_id] = after
        if venue:
            self.outcome.venue_updates.add(after.row_id)
        self._dirty.add(after.row_id)

    def keep(self, record: ManagedOrder, *, previous: OrderState | None) -> None:
        """Put ``record`` in the outcome as it is (already written, or unchanged)."""
        self.outcome.orders[record.row_id] = record
        self.outcome.previous.setdefault(record.row_id, previous)

    async def flush(self) -> None:
        """Write every staged record version, still inside the job's transaction."""
        for row_id in sorted(self._dirty):
            await self.worker._store.update_order(self.session, self.outcome.orders[row_id])


class AccountWorker:
    """The single writer of one (mode, venue, account)'s order and fill records."""

    def __init__(
        self,
        *,
        key: AccountKey,
        store: AccountStore,
        clock: Clock,
        scheduler: Scheduler,
        alerts: AlertSink,
        hooks: WorkerHooks,
        closed_kept_in_memory: int = 500,
    ) -> None:
        self.key = key
        self._store = store
        self._clock = clock
        self._scheduler = scheduler
        self._alerts = alerts
        self._hooks = hooks
        self._closed_kept = closed_kept_in_memory
        self._queue: asyncio.Queue[Job] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._current: Job | None = None
        self._sleeping = False
        self._stopped = False
        # Memory: every live record plus the newest closed ones.
        self._orders: dict[int, ManagedOrder] = {}
        self._by_client: dict[str, int] = {}
        self._by_voi: dict[str, int] = {}
        self._closed: OrderedDict[int, None] = OrderedDict()
        self.event_seq = 0
        # Orders at the venue that are not ours (stream updates), by venue order id or raw id.
        self.foreign_open: dict[str, Order] = {}
        self.stale_updates = 0
        self.anomalies = 0
        self.store_failures = 0

    # --- lifecycle -------------------------------------------------------------------------

    def start(self) -> None:
        """Create the worker task. Called by ``OrderManager.start()``, OUTSIDE any order
        context, so the task (and every job) runs with no order context (D-104)."""
        if self._task is None:
            self._task = asyncio.create_task(
                self._run(), name=f"orders-{self.key.venue.value}-{self.key.account}"
            )

    async def stop(self) -> None:
        self._stopped = True
        current = self._current
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if current is not None and current.future is not None and not current.future.done():
            current.future.cancel()
        # Nobody may wait for ever on a job that will not run now.
        while not self._queue.empty():
            job = self._queue.get_nowait()
            if job.future is not None and not job.future.done():
                job.future.cancel()

    def enqueue(self, job: Job) -> asyncio.Future[Any]:
        """Queue ``job`` (never blocks); the future resolves when it is applied. After ``stop``
        nothing runs any more: the future is cancelled at once (the record is re-read from the
        database by the next boot)."""
        if job.future is None:
            job.future = asyncio.get_running_loop().create_future()
        if self._stopped:
            job.future.cancel()
            return job.future
        self._queue.put_nowait(job)
        return job.future

    async def run(self, job: Job) -> Any:
        """Queue ``job`` and wait for its result."""
        return await self.enqueue(job)

    def idle(self) -> bool:
        """For the replay harness: nothing queued and nothing running (a retry waiting on the
        scheduler counts as idle: it cannot progress until time moves)."""
        if self._sleeping or self._stopped:
            return True
        return self._queue.empty() and self._current is None

    # --- reads (memory) ---------------------------------------------------------------------

    def get(self, row_id: int) -> ManagedOrder | None:
        return self._orders.get(row_id)

    def by_client_id(self, client_id: str) -> ManagedOrder | None:
        row_id = self._by_client.get(client_id)
        return self._orders.get(row_id) if row_id is not None else None

    def by_venue_order_id(self, venue_order_id: str) -> ManagedOrder | None:
        row_id = self._by_voi.get(venue_order_id)
        return self._orders.get(row_id) if row_id is not None else None

    def records(self) -> list[ManagedOrder]:
        return list(self._orders.values())

    def live_records(self) -> list[ManagedOrder]:
        return [record for record in self._orders.values() if record.live]

    # --- the loop --------------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            job = await self._queue.get()
            self._current = job
            try:
                await self._process_with_retry(job)
            finally:
                self._current = None

    async def _process_with_retry(self, job: Job) -> None:
        if CURRENT_ORDER_CONTEXT.get() is not None:  # pragma: no cover - a wiring bug
            raise RuntimeError("an order-manager job must never run inside an order context")
        failures = 0
        while True:
            if job.future is not None and job.future.cancelled():
                return  # the caller gave up (shutdown)
            try:
                outcome = await self._process(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(job, InsertPending):
                    # Nothing was sent: the caller refuses the order.
                    if job.future is not None and not job.future.done():
                        job.future.set_exception(exc)
                    logger.error(
                        "Could not record a new %s %s order (%s)",
                        self.key.venue.value,
                        self.key.account,
                        type(exc).__name__,
                    )
                    created_at = job.carry.get("created_at")
                    if created_at is None:
                        return  # it failed before writing anything: no row can exist
                    # Its commit may have LANDED all the same (a lost COMMIT acknowledgement):
                    # settle that now, before any other job of this account, retried in place
                    # like every other job. No later order of the account is therefore recorded
                    # while a never-sent pending row may still sit in the database.
                    job = RejectUnsent(
                        client_id=job.client_id, intent=job.intent, created_at=created_at
                    )
                    self._current = job
                    continue
                failures += 1
                self.store_failures += 1
                gives_up = isinstance(job, BootLoad) and failures >= BOOT_LOAD_ATTEMPTS
                logger.error(
                    "Order job %s for %s %s failed (%s), attempt %d; %s",
                    type(job).__name__,
                    self.key.venue.value,
                    self.key.account,
                    type(exc).__name__,
                    failures,
                    "giving up" if gives_up else f"retrying in {RETRY_EVERY_S:.0f} s",
                )
                name = get_venue(self.key.venue).name
                if gives_up:
                    self._alerts.alert(
                        "order_store_failed",
                        "error",
                        f"Order records for {name} {self.key.account} cannot be loaded",
                        f"The stored orders could not be read ({_describe_load_error(exc)}), so "
                        "the engine started without trading and refuses to arm. The kill "
                        "switch still cancels venue-wide. Repair or remove that row, then "
                        "restart the engine.",
                        key=f"order_store_failed:{self.key.venue.value}:{self.key.account}",
                    )
                elif failures == ALERT_AFTER_FAILURES:
                    self._alerts.alert(
                        "order_store_failed",
                        "error",
                        f"Order records for {name} {self.key.account} cannot be saved",
                        f"The database refused the order manager's update {failures} times "
                        f"({type(exc).__name__}); later updates of this account wait until it "
                        "works again.",
                        key=f"order_store_failed:{self.key.venue.value}:{self.key.account}",
                    )
                if gives_up:
                    # Fail the start instead of hanging it: ``OrderManager.start()`` raises,
                    # and the engine starts without trading (UI and kill switch reachable,
                    # arming refused) until the row is repaired.
                    logger.error(
                        "The order records of %s %s could not be loaded: %s",
                        self.key.venue.value,
                        self.key.account,
                        _describe_load_error(exc),
                    )
                    if job.future is not None and not job.future.done():
                        job.future.set_exception(exc)
                    return
                self._sleeping = True
                try:
                    await sleep_until(
                        self._scheduler,
                        self._scheduler.now() + timedelta(seconds=RETRY_EVERY_S),
                    )
                finally:
                    self._sleeping = False
                continue
            self._swap(outcome)
            if job.future is not None and not job.future.done():
                job.future.set_result(outcome.result)
            try:
                self._hooks.on_committed(self, outcome)
            except Exception:  # listeners are isolated by the hook; this is a last guard
                logger.exception("Order event delivery failed")
            return

    async def _process(self, job: Job) -> JobOutcome:
        now = self._clock()
        async with self._store.transaction() as session:
            tx = _Tx(self, session, now, job.carry)
            handler = _HANDLERS[type(job)]
            await handler(self, tx, job)
            await tx.flush()
        return tx.outcome

    # --- swapping committed records into memory ----------------------------------------------

    def _swap(self, outcome: JobOutcome) -> None:
        if not outcome.orders and not outcome.replace_memory and not outcome.foreign:
            # Nothing changed for the records (a noop, a duplicate fill): the sequence moves
            # only when a record does.
            return
        self.event_seq += 1
        seq = self.event_seq
        if outcome.replace_memory:
            self._orders.clear()
            self._by_client.clear()
            self._by_voi.clear()
            self._closed.clear()
        for row_id, record in sorted(outcome.orders.items()):
            stamped = record.replace(event_seq=seq)
            outcome.orders[row_id] = stamped
            self._put(stamped)
        for order in outcome.foreign:
            self._note_foreign(order)
        self._evict()

    def _put(self, record: ManagedOrder) -> None:
        old = self._orders.get(record.row_id)
        if old is not None and old.venue_order_id and old.venue_order_id != record.venue_order_id:
            self._by_voi.pop(old.venue_order_id, None)
        self._orders[record.row_id] = record
        self._by_client[record.client_id] = record.row_id
        if record.venue_order_id:
            self._by_voi[record.venue_order_id] = record.row_id
        if record.live:
            self._closed.pop(record.row_id, None)
        else:
            self._closed[record.row_id] = None
            self._closed.move_to_end(record.row_id)

    def _evict(self) -> None:
        while len(self._closed) > self._closed_kept:
            row_id, _ = self._closed.popitem(last=False)
            record = self._orders.pop(row_id, None)
            if record is None:
                continue
            if self._by_client.get(record.client_id) == row_id:
                del self._by_client[record.client_id]
            if record.venue_order_id and self._by_voi.get(record.venue_order_id) == row_id:
                del self._by_voi[record.venue_order_id]

    def _note_foreign(self, order: Order) -> None:
        ref = order.venue_order_id or order.venue_client_id or ""
        if not ref:
            return
        if order.state in TERMINAL_STATES:
            self.foreign_open.pop(ref, None)
        else:
            self.foreign_open[ref] = order

    def replace_foreign(self, orders: Iterable[Order]) -> None:
        """Reconciliation's view of the venue's foreign open orders (in memory only)."""
        self.foreign_open = {}
        for order in orders:
            self._note_foreign(order)

    def decode(self, raw: str | None) -> str | None:
        return decode_client_id(self.key.venue, raw)


def _describe_load_error(exc: BaseException) -> str:
    """An unreadable row names itself (``order row {id} ...``, never the stored value); any
    other error by its type only (a database error's text can echo stored values)."""
    if isinstance(exc, UnreadableOrderRow):
        return str(exc)
    return type(exc).__name__


# --------------------------------------------------------------------------- handlers
# Each handler reads through ``tx`` and stages new record versions; nothing in memory changes
# until the transaction has committed (``AccountWorker._swap``).


def _decoded_client_id(worker: AccountWorker, client_id: str | None, raw: str | None) -> str | None:
    if client_id is not None:
        return client_id
    return worker.decode(raw)


async def _deliver_landed(tx: _Tx, note: str, ownerless_now: set[int]) -> None:
    """Deliver the fills an earlier attempt of this job attributed: those it found owner-less
    (its note ``note`` in ``tx.carry``) that are owned now. That attempt's commit reported an
    error but landed, so nobody was told about them."""
    earlier: set[int] | None = tx.carry.get(note)
    if earlier is None:
        tx.carry[note] = set(ownerless_now)  # the first attempt that got this far
        return
    landed = sorted(earlier - ownerless_now)
    if not landed:
        return
    for fill in await tx.worker._store.fills_by_row_ids(tx.session, landed):
        if fill.owner is not None:
            tx.outcome.fills.append(fill)


async def _attribute_late(tx: _Tx, record: ManagedOrder) -> None:
    """Late attribution (§6.7): when a record first gets its venue order id, every owner-less
    fill of the account with that venue order id becomes this order's, in the same
    transaction, and is notified as a new fill."""
    if record.venue_order_id is None:
        return
    fills = await tx.worker._store.ownerless_fills(tx.session, venue_order_id=record.venue_order_id)
    await _deliver_landed(tx, f"late:{record.venue_order_id}", {fill.row_id for fill in fills})
    for fill in fills:
        attributed = fill.replace(
            owner=record.owner,
            order_row_id=record.row_id,
            client_id=fill.client_id or record.client_id,
            attributed_at=tx.now,
        )
        await tx.worker._store.update_fill_owner(tx.session, attributed)
        tx.outcome.fills.append(attributed)


async def _apply_merge(tx: _Tx, record: ManagedOrder, update: Order) -> MergeResult:
    """Merge one venue update into ``record`` (the pinned rule) and stage the result."""
    result = merge_venue_update(record, update)
    if result.kind == "stale":
        tx.outcome.stale += 1
        logger.debug("Stale update of order %s: %s", record.client_id, result.detail)
    elif result.kind == "invalid":
        tx.outcome.anomalies.append(
            f"order {record.client_id}: {result.detail or 'invalid venue update'}"
        )
    if result.record != record:
        tx.stage(record, result.record, venue=True)
        if record.venue_order_id is None and result.record.venue_order_id is not None:
            await _attribute_late(tx, result.record)
    return result


async def _h_boot_load(worker: AccountWorker, tx: _Tx, job: BootLoad) -> None:
    records = await worker._store.load_orders(tx.session, closed_limit=job.closed_limit)
    tx.outcome.replace_memory = True
    for record in records:
        if record.state == OrderState.PENDING:
            # Every pending row loaded at boot is an unknown outcome, whatever its column held:
            # a crash between the row's commit and the send is therefore always resolved.
            tx.stage(record, record.replace(unknown_since=job.boot_time), venue=False)
        else:
            tx.keep(record, previous=record.state)
    tx.outcome.result = len(records)


async def _h_insert_pending(worker: AccountWorker, tx: _Tx, job: InsertPending) -> None:
    intent = job.intent
    key = worker.key
    resolve_after = (
        tx.now + timedelta(seconds=job.absent_grace_s) if job.absent_grace_s is not None else None
    )
    record = ManagedOrder(
        row_id=0,
        mode=key.mode,
        venue=key.venue,
        account=key.account,
        symbol=intent.symbol,
        client_id=job.client_id,
        side=intent.side,
        price=intent.price,
        size=intent.size,
        time_in_force=TimeInForce(intent.time_in_force),
        post_only=intent.post_only,
        reduce_only=intent.reduce_only,
        owner=intent.owner,
        state=OrderState.PENDING,
        filled_size=intent.size - intent.size,  # zero, with the size's exponent
        avg_fill_price=None,
        venue_order_id=None,
        venue_client_id=None,
        reject_reason=None,
        created_at=tx.now,
        sent_at=tx.now,
        acked_at=None,
        closed_at=None,
        updated_at=tx.now,
        venue_updated_at=None,
        unknown_since=None,
        resolve_absent_after=resolve_after,
        cancel_requested_at=None,
        cancel_reason=None,
        cancel_attempts=0,
        last_cancel_at=None,
        amend_unconfirmed=False,
        event_seq=0,
    )
    # Noted before the write: if this commit reports an error, ``RejectUnsent`` recognises the
    # row by this time (and settles it when it landed after all).
    tx.carry["created_at"] = tx.now
    row_id = await worker._store.insert_order(tx.session, record)
    tx.keep(record.replace(row_id=row_id), previous=None)
    tx.outcome.result = row_id


def _is_the_inserted_row(stored: ManagedOrder, job: RejectUnsent) -> bool:
    """Is ``stored`` the row the failed insert wrote, rather than an older row that merely has
    the same client id? It must carry that insert's time and intent, and no venue information
    (nothing was sent)."""
    intent = job.intent
    return (
        stored.created_at == job.created_at
        and stored.sent_at == job.created_at
        and stored.symbol == intent.symbol
        and stored.side == intent.side
        and stored.price == intent.price
        and stored.size == intent.size
        and stored.owner == intent.owner
        and stored.venue_order_id is None
        and stored.acked_at is None
        and stored.venue_updated_at is None
        and stored.filled_size == 0
    )


async def _h_reject_unsent(worker: AccountWorker, tx: _Tx, job: RejectUnsent) -> None:
    tx.outcome.result = None
    stored = await worker._store.order_by_client_id(tx.session, job.client_id)
    if stored is None:
        return  # the commit did not land: nothing was stored
    known = worker._orders.get(stored.row_id) is not None or job.client_id in worker._by_client
    if known or not _is_the_inserted_row(stored, job):
        # Not that insert's row: an older order with the same client id (the counter was behind
        # the stored rows, e.g. after a manual edit or a bad restore). It is never touched; the
        # anomaly asks for a reconciliation.
        tx.outcome.anomalies.append(
            f"order {job.client_id}: a new order could not be recorded because an older row "
            "already has its client id"
        )
        return
    # Listeners get this record with ``previous = pending`` (what the row was), never ``None``
    # ("a record this job created"). That matters: the runner takes a ``None`` delivery as the
    # write-ahead row of the place action it has open on that rung, and by now that can be a
    # NEW place, queued behind this job. Settling that action early would unblock the rung
    # while its order is still being recorded: two orders on one rung.
    if stored.state == OrderState.REJECTED and tx.carry.get("rejected_row") == stored.row_id:
        # An earlier attempt of THIS job wrote the rejection, and its commit landed but reported
        # an error: nothing is written again, but memory and the owner learn of it now.
        tx.keep(stored, previous=OrderState.PENDING)
        tx.outcome.result = stored
        return
    if stored.state != OrderState.PENDING:  # pragma: no cover - only this worker writes it
        tx.outcome.anomalies.append(f"order {job.client_id}: unexpected {stored.state} row")
        return
    if worker._hooks.send_in_flight(stored.row_id):
        # Cannot happen: ``place()`` sends only after its insert succeeded. Fail closed all the
        # same: an unknown outcome, settled by lookups, never "rejected".
        tx.stage(stored, stored.replace(unknown_since=tx.now), venue=False)
        tx.outcome.result = tx.get(stored.row_id)
        return
    logger.warning(
        "Order %s on %s %s was stored although its commit reported an error; it was never "
        "sent, so it is recorded as rejected",
        job.client_id,
        worker.key.venue.value,
        worker.key.account,
    )
    tx.carry["rejected_row"] = stored.row_id
    tx.stage(
        stored,
        stored.replace(
            state=OrderState.REJECTED,
            reject_reason=REJECT_REASON_UNSENT,
            closed_at=tx.now,
            unknown_since=None,
        ),
        venue=False,
    )
    tx.outcome.result = tx.get(stored.row_id)


def _has_venue_information(record: ManagedOrder) -> bool:
    return (
        record.venue_order_id is not None
        or record.acked_at is not None
        or record.venue_updated_at is not None
        or record.state != OrderState.PENDING
    )


async def _h_apply_place_outcome(worker: AccountWorker, tx: _Tx, job: ApplyPlaceOutcome) -> None:
    record = await tx.load(job.row_id)
    if record is None:
        tx.outcome.anomalies.append(f"place outcome for unknown order row {job.row_id}")
        return
    error = job.error
    if error is not None:
        if isinstance(error, (OrderRejectedLocally, NotSupportedError, VenueRateLimited)):
            # Nothing was sent: a definite rejection, but ONLY while the record is still pending
            # with no venue information (anything else means the venue did see it).
            if record.state == OrderState.PENDING and not _has_venue_information(record):
                if isinstance(error, VenueRateLimited):
                    reason = "rate_limited"
                elif isinstance(error, OrderRejectedLocally):
                    reason = "local: " + "; ".join(error.errors)
                else:
                    reason = "local: " + str(error)
                tx.stage(
                    record,
                    record.replace(
                        state=OrderState.REJECTED,
                        reject_reason=reason,
                        closed_at=tx.now,
                        unknown_since=None,
                    ),
                    venue=False,
                )
            else:
                tx.outcome.anomalies.append(
                    f"order {record.client_id}: refused locally ({type(error).__name__}) but "
                    f"already {record.state} with venue information"
                )
                if record.state == OrderState.PENDING and record.unknown_since is None:
                    # The venue showed it (accepted, with an id) but the place call says nothing
                    # was sent: the answers disagree, so the outcome is UNKNOWN. Never
                    # "rejected", and never left as an ordinary pending order that nothing
                    # resolves (the place deadline is cancelled once this outcome is applied):
                    # the resolver now looks it up, or resolves it absent after its grace.
                    tx.stage(record, record.replace(unknown_since=tx.now), venue=False)
        elif record.state == OrderState.PENDING and record.unknown_since is None:
            # Any other exception: the outcome is unknown. Never re-sent (D-034).
            tx.stage(record, record.replace(unknown_since=tx.now), venue=False)
        tx.outcome.result = tx.get(record.row_id) or record
        return
    if job.result is None:
        # The send ended with neither an answer nor an error (an adapter bug): as unclear as a
        # timeout. Left as an ordinary pending order, nothing would ever resolve it.
        if record.state == OrderState.PENDING and record.unknown_since is None:
            tx.stage(record, record.replace(unknown_since=tx.now), venue=False)
        tx.outcome.result = tx.get(record.row_id) or record
        return
    result = await _apply_merge(tx, record, job.result)
    current = result.record
    if current.state == OrderState.PENDING and current.unknown_since is None:
        # The venue answered "pending" (accepted, outcome not final): unknown until resolved.
        tx.stage(record, current.replace(unknown_since=tx.now), venue=True)
    tx.outcome.result = tx.get(record.row_id) or record


async def _h_mark_unknown(worker: AccountWorker, tx: _Tx, job: MarkUnknown) -> None:
    for row_id in job.row_ids:
        record = await tx.load(row_id)
        if record is not None and record.state == OrderState.PENDING and not record.unknown_since:
            tx.stage(record, record.replace(unknown_since=tx.now), venue=False)


async def _h_stream_order(worker: AccountWorker, tx: _Tx, job: StreamOrder) -> None:
    order = job.order
    client_id = _decoded_client_id(worker, order.client_id, order.venue_client_id)
    record = await tx.find(client_id=client_id, venue_order_id=order.venue_order_id)
    if record is None:
        # Not ours: kept for the venue caps, reported by the next reconciliation.
        tx.outcome.foreign.append(order)
        return
    await _apply_merge(tx, record, order)


async def _store_fill(
    worker: AccountWorker, tx: _Tx, fill: Fill, received_at: datetime
) -> FillRecord:
    """Insert one fill (attributed when it is ours) and return its record."""
    client_id = _decoded_client_id(worker, fill.client_id, fill.venue_client_id)
    record = await tx.find(client_id=client_id) if client_id is not None else None
    if record is None and fill.venue_order_id is not None:
        record = await tx.find(venue_order_id=fill.venue_order_id)
    key = worker.key
    stored = FillRecord(
        row_id=0,
        mode=key.mode,
        venue=key.venue,
        account=key.account,
        symbol=fill.symbol,
        fill_id=fill.fill_id,
        order_row_id=record.row_id if record is not None else None,
        client_id=client_id,
        venue_order_id=fill.venue_order_id,
        side=fill.side,
        price=fill.price,
        size=fill.size,
        fee=fill.fee,
        fee_asset=fill.fee_asset,
        liquidity=fill.liquidity,
        ts=fill.ts,
        received_at=received_at,
        owner=record.owner if record is not None else None,
        attributed_at=received_at if record is not None else None,
    )
    return await worker._store.insert_fill(tx.session, stored)


async def _h_stream_fill(worker: AccountWorker, tx: _Tx, job: StreamFill) -> None:
    fill = job.fill
    if fill.account != worker.key.account or fill.venue != worker.key.venue:
        tx.outcome.anomalies.append(f"fill {fill.fill_id} for another account")
        return
    existing = await worker._store.existing_fill_ids(tx.session, [fill.fill_id])
    before: set[str] = tx.carry.setdefault("existing", set(existing))
    if existing:
        if fill.fill_id not in before:
            # Stored by an earlier attempt of THIS job whose commit reported an error but
            # landed: never delivered, so delivered now (a runner applies a fill only once).
            stored_fill = (await worker._store.fills_by_ids(tx.session, [fill.fill_id])).get(
                fill.fill_id
            )
            if stored_fill is not None and stored_fill.owner is not None:
                tx.outcome.fills.append(stored_fill)
            tx.outcome.result = stored_fill
        return  # otherwise a duplicate, ignored silently
    stored = await _store_fill(worker, tx, fill, job.received_at)
    if stored.owner is not None:
        tx.outcome.fills.append(stored)
    tx.outcome.result = stored


async def _h_apply_lookup(worker: AccountWorker, tx: _Tx, job: ApplyLookup) -> None:
    record = await tx.load(job.row_id)
    if record is None:
        return
    result = await _apply_merge(tx, record, job.order)
    tx.outcome.result = result


async def _h_request_cancel(worker: AccountWorker, tx: _Tx, job: RequestCancel) -> None:
    record = await tx.load(job.row_id)
    if record is None or not record.live:
        tx.outcome.result = (record, False)
        return
    if record.cancel_requested_at is not None:
        tx.outcome.result = (record, False)
        return
    updated = record.replace(cancel_requested_at=tx.now, cancel_reason=CancelReason(job.reason))
    tx.stage(record, updated, venue=False)
    tx.outcome.result = (tx.get(record.row_id), True)


async def _h_note_cancel_attempt(worker: AccountWorker, tx: _Tx, job: NoteCancelAttempt) -> None:
    record = await tx.load(job.row_id)
    if record is None or not record.live:
        return
    tx.stage(
        record,
        record.replace(cancel_attempts=record.cancel_attempts + 1, last_cancel_at=job.at),
        venue=False,
    )


async def _h_resolve_absent(worker: AccountWorker, tx: _Tx, job: ResolveAbsent) -> None:
    record = await tx.load(job.row_id)
    tx.outcome.result = False
    if record is None or record.state != OrderState.PENDING:
        return
    after = record.resolve_absent_after
    if after is None or tx.now < after or job.read_started_at < after:
        return  # never automatic, or too early (the venue may still execute it)
    if worker._hooks.send_in_flight(record.row_id):
        return
    if await worker._store.fill_references(tx.session, record.client_id, record.venue_order_id):
        return
    seconds = int((tx.now - record.sent_at).total_seconds())
    tx.stage(
        record,
        record.replace(
            state=OrderState.REJECTED,
            reject_reason=f"not found at the venue {seconds} s after it was sent",
            closed_at=tx.now,
            unknown_since=None,
        ),
        venue=True,
    )
    if job.mismatch is not None:
        run_id = await worker._store.latest_run_id(tx.session)
        if run_id is None:  # no reconciliation ran yet: a run row to hang it on
            run_id = await worker._store.insert_run(
                tx.session, trigger="anomaly", started_at=tx.now
            )
            await worker._store.finish_run(
                tx.session, run_id, finished_at=tx.now, ok=False, mismatch_count=1, error=None
            )
        await worker._store.record_mismatch(tx.session, run_id, job.mismatch, tx.now)
    tx.outcome.result = True


def _changed_after(record: ManagedOrder, start_seq: int, snapshot_start: datetime) -> bool:
    return record.event_seq > start_seq or record.created_at >= snapshot_start


async def _h_reconcile_replace(worker: AccountWorker, tx: _Tx, job: ReconcileReplace) -> None:
    record = await tx.load(job.row_id)
    tx.outcome.result = False
    if record is None:
        return
    if _changed_after(record, job.start_seq, job.snapshot_start):
        return  # changed after the snapshot began: not evidence (D-117)
    order = job.order
    terminal = order.state in TERMINAL_STATES
    unknown_since: datetime | None = None
    resolve_after = record.resolve_absent_after
    if order.state == OrderState.PENDING:
        # The venue has it but its outcome is not final, and no place call is running for it
        # (a reopened ``terminal_but_open`` record, or a live one the venue lists as pending,
        # §8.12). It is an unknown outcome again, so the resolver (§6.8) looks it up, merges it
        # when it rests, or resolves it absent once it is gone. Left without ``unknown_since``
        # nothing would ever resolve it: the resolver only looks at unknown records,
        # reconciliation step 5 leaves pending ones to it, and step 4 only sees it while the
        # venue still lists it, so its rung and the kill switch would wait for ever.
        unknown_since = record.unknown_since or tx.now
        if job.absent_grace_s is not None:
            # The venue just showed it can still execute it (a Lighter transaction in the
            # sequencer): a full grace again from now before it may be called absent.
            fresh = tx.now + timedelta(seconds=job.absent_grace_s)
            if resolve_after is None or resolve_after < fresh:
                resolve_after = fresh
    # The venue's reject reason. A record reopened as live drops the reason it was closed with
    # ("not found at the venue 48 s after it was sent"): the trading view and the editor would
    # otherwise show a resting order as rejected. The mismatch keeps the old state.
    reject_reason = order.reject_reason
    if terminal and reject_reason is None:
        reject_reason = record.reject_reason
    replaced = record.replace(
        state=order.state,
        filled_size=order.filled_size,
        avg_fill_price=order.avg_fill_price,
        price=order.price if order.price is not None else record.price,
        size=order.size,
        reject_reason=reject_reason,
        venue_order_id=record.venue_order_id or order.venue_order_id,
        venue_client_id=record.venue_client_id or order.venue_client_id,
        venue_updated_at=order.updated_at,
        acked_at=record.acked_at or order.updated_at,
        closed_at=(record.closed_at or tx.now) if terminal else None,
        unknown_since=unknown_since,
        resolve_absent_after=resolve_after,
    )
    tx.stage(record, replaced, venue=True)
    await worker._store.record_mismatch(tx.session, job.run_id, job.mismatch, tx.now)
    if record.venue_order_id is None and replaced.venue_order_id is not None:
        await _attribute_late(tx, replaced)
    tx.outcome.result = True


async def _h_reconcile_insert_fill(
    worker: AccountWorker, tx: _Tx, job: ReconcileInsertFill
) -> None:
    missing: list[str] = []
    existing = await worker._store.existing_fill_ids(tx.session, [f.fill_id for f in job.fills])
    before: set[str] = tx.carry.setdefault("existing", set(existing))
    landed = sorted(existing - before)
    if landed:
        # Stored by an earlier attempt of THIS job whose commit reported an error but landed:
        # still "missing" as far as anyone was told, so reported and delivered now.
        stored_fills = await worker._store.fills_by_ids(tx.session, landed)
        for fill in job.fills:
            stored_fill = stored_fills.get(fill.fill_id)
            if stored_fill is None or fill.fill_id in missing:
                continue
            missing.append(fill.fill_id)
            if stored_fill.owner is not None:
                tx.outcome.fills.append(stored_fill)
    for fill in job.fills:
        if fill.fill_id in existing or fill.fill_id in missing:
            continue
        stored = await _store_fill(worker, tx, fill, job.received_at)
        missing.append(fill.fill_id)
        if stored.owner is not None:
            tx.outcome.fills.append(stored)
    # Owner-less fills whose decoded client id now has a row (an order recorded after its fill
    # arrived) are attributed now.
    candidates = await worker._store.ownerless_fills(
        tx.session, with_client_id=True, ts_since=job.since
    )
    await _deliver_landed(tx, "late:client_ids", {fill.row_id for fill in candidates})
    owners = await worker._store.client_ids_with_rows(
        tx.session, [fill.client_id for fill in candidates if fill.client_id]
    )
    for fill in candidates:
        record = owners.get(fill.client_id or "")
        if record is None:
            continue
        attributed = fill.replace(
            owner=record.owner, order_row_id=record.row_id, attributed_at=tx.now
        )
        await worker._store.update_fill_owner(tx.session, attributed)
        tx.outcome.fills.append(attributed)
    tx.outcome.result = missing


async def _h_mark_vanished(worker: AccountWorker, tx: _Tx, job: MarkVanished) -> None:
    record = await tx.load(job.row_id)
    tx.outcome.result = False
    if record is None or not record.live:
        return
    if record.event_seq > job.start_seq:
        return  # changed since this run's snapshot began
    state = OrderState.FILLED if record.filled_size == record.size else OrderState.CANCELLED
    tx.stage(
        record,
        record.replace(state=state, closed_at=tx.now, unknown_since=None),
        venue=True,
    )
    await worker._store.record_mismatch(tx.session, job.run_id, job.mismatch, tx.now)
    tx.outcome.result = True


async def _h_advance_counter(worker: AccountWorker, tx: _Tx, job: AdvanceCounter) -> None:
    await worker._hooks.advance_counter(job.n)


async def _h_set_amend_unconfirmed(
    worker: AccountWorker, tx: _Tx, job: SetAmendUnconfirmed
) -> None:
    record = await tx.load(job.row_id)
    if record is not None and record.amend_unconfirmed != job.value:
        tx.stage(record, record.replace(amend_unconfirmed=job.value), venue=False)
    tx.outcome.result = tx.get(job.row_id) if record is not None else None


async def _h_apply_amend(worker: AccountWorker, tx: _Tx, job: ApplyAmend) -> None:
    record = await tx.load(job.row_id)
    if record is None:
        return
    if record.live:
        resized = record.replace(
            price=job.order.price if job.order.price is not None else record.price,
            size=job.order.size,
            amend_unconfirmed=False,
        )
        if resized != record:
            tx.stage(record, resized, venue=True)
        record = resized
    await _apply_merge(tx, record, job.order)
    tx.outcome.result = tx.get(job.row_id)


_HANDLERS: dict[type[Job], Callable[[AccountWorker, _Tx, Any], Awaitable[None]]] = {
    BootLoad: _h_boot_load,
    InsertPending: _h_insert_pending,
    RejectUnsent: _h_reject_unsent,
    ApplyPlaceOutcome: _h_apply_place_outcome,
    MarkUnknown: _h_mark_unknown,
    StreamOrder: _h_stream_order,
    StreamFill: _h_stream_fill,
    ApplyLookup: _h_apply_lookup,
    RequestCancel: _h_request_cancel,
    NoteCancelAttempt: _h_note_cancel_attempt,
    ResolveAbsent: _h_resolve_absent,
    ReconcileReplace: _h_reconcile_replace,
    ReconcileInsertFill: _h_reconcile_insert_fill,
    MarkVanished: _h_mark_vanished,
    AdvanceCounter: _h_advance_counter,
    SetAmendUnconfirmed: _h_set_amend_unconfirmed,
    ApplyAmend: _h_apply_amend,
}
