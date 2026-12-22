"""The kill switch's cancel-and-confirm loop (Phase 4 contract §6.12, D-132, D-103).

For every trading (venue, account), in rounds every ``kill_round_s`` (every
``kill_slow_round_s`` once ``kill_slow_after_s`` has passed), NEVER giving up:

0. Progress is reported FIRST, before anything that could wait: a database that refuses
   writes or a busy rate window must never leave the operator (and the ``kill_slow`` alert)
   without news.
1. ``cancel_all()`` (rate gate ``CANCEL_ALL`` at ``URGENT``, ahead of every other waiter):
   venue-wide, so it also cancels orders that are not ours. One at a time per account, run in
   the background; a round waits for it at most until the round ends. Its answer is read when
   it has finished; an unclear answer or any error is simply followed by a new cancel-all in
   the next round.
2. ``cancel(..., reason=KILL)`` for every local live record (``pending`` included), started ONCE
   per record per kill in the background and never awaited beyond the round: each request is
   persisted and then kept by the cancel keeper (§6.5), even while the database is down.
   One bounded exception, once per kill: when the rate gate has no room for a single cancel
   (the grid's own requests used the window), the single cancels are not queued until the
   next cancel-all has ANSWERED. One cancel-all costs one request and closes every order; 25
   single cancels queued behind it would cost 25 the moment the window frees, and leave
   nothing for the confirming read, delaying "done" by a whole window. Whatever that
   cancel-all answers, the single cancels then go for every order still live (the fallback
   when the venue-wide cancel does not work).
3. The account is DONE only when (a) no place call is in flight, (b) every local record is
   terminal (a ``pending`` one resolved by §6.8), and (c) a ``get_open_orders()`` read STARTED
   AFTER (a) and (b) held returns nothing, and (a) and (b) still hold when it has answered.
   Until then it reports ``cancelling`` with the first failing condition as the reason.

Why so strict: a place that passed the permit just before the kill can land after
``cancel_all`` and after an empty read; a kill that reported "done" then would leave an order
resting with nobody managing it.

Why nothing in a round is awaited for longer than the round: a single cancel waits first for
its request's database commit and then for a rate-gate slot. While the database refuses
writes, or while the grid's own bids have used the venue's request window, those waits can
last minutes; the venue-wide cancel-all (which needs no database write, and goes first at
the rate gate) must still be retried every round, and the progress must still be reported
(review finding: a kill that stalled in step 2).

Positions are never closed here (D-103).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from app.core.scheduler import Scheduler, sleep_until
from app.domain.enums import OrderState, VenueId
from app.orders.types import CancelReason, Priority, RequestKind

if TYPE_CHECKING:
    from app.orders.manager import OrderManager
    from app.orders.rate import OrderRateGate
    from app.orders.records import ManagedOrder
    from app.venues.base import AdapterKey

logger = logging.getLogger(__name__)

__all__ = ["KillProgress", "kill_cancel_all"]

# The reasons of a round that has nothing local left to wait for (the per-condition ones are
# pinned by the contract and built below).
REASON_FIRST_ROUND = "the venue-wide cancel-all is being sent"
REASON_READING = "the venue's open orders are being read"
REASON_CHANGED = "an order changed while the venue was being read"
REASON_READ_FAILED = "the open orders could not be read: {error}"


@dataclass(frozen=True)
class KillProgress:
    venue: VenueId
    account: str
    state: Literal["cancelling", "done", "error"]
    open_orders: int
    in_flight: int
    unresolved: int
    last_error: str | None
    reason: str | None  # why it is not done yet, one sentence


def _short_error(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text[:160]}" if text else type(exc).__name__


async def _wait_until(
    scheduler: Scheduler, tasks: Iterable[asyncio.Future[Any]], until: datetime
) -> None:
    """Wait until every one of ``tasks`` is done, or until ``until`` on the scheduler, whichever
    comes first. The tasks are never cancelled: they go on in the background."""
    pending = {task for task in tasks if not task.done()}
    if not pending or scheduler.now() >= until:
        return
    timer: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def ring() -> None:
        if not timer.done():
            timer.set_result(None)

    handle = scheduler.call_at(until, ring)
    try:
        while pending and not timer.done():
            _done, still = await asyncio.wait(
                {*pending, timer}, return_when=asyncio.FIRST_COMPLETED
            )
            pending = {task for task in still if task is not timer}
    finally:
        handle.cancel()


class _Request:
    """One background request of the kill: its venue-wide cancel-all or its confirming read.

    It queues FIRST at the rate gate (``first=True``): one cancel-all must never wait behind
    the individual cancels it makes unnecessary. Its error is kept (not raised), so the order
    manager's task log stays quiet: the kill reports it."""

    def __init__(
        self,
        manager: OrderManager,
        gate: OrderRateGate,
        kind: RequestKind,
        send: Callable[[], Awaitable[Any]],
    ) -> None:
        self.sent = False  # it left the rate gate: the venue may be executing it
        self.stale = False  # (the read) the local conditions failed while it was running
        self.result: Any = None
        self.error: BaseException | None = None
        self.task = manager.spawn(self._run(gate, kind, send))

    async def _run(
        self, gate: OrderRateGate, kind: RequestKind, send: Callable[[], Awaitable[Any]]
    ) -> None:
        try:
            await gate.acquire(kind, Priority.URGENT, first=True)
            self.sent = True
            self.result = await send()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # CancelOutcomeUnknown, timeouts, anything unclear
            self.error = exc

    def done(self) -> bool:
        return self.task.done()

    def error_text(self) -> str | None:
        if self.task.cancelled():
            return "the request was cancelled"
        return _short_error(self.error) if self.error is not None else None

    def drop(self) -> None:
        """No longer needed: cancel it if it is still waiting at the rate gate (one already
        sent cannot be called back, and a cancel-all cannot add exposure)."""
        if not self.sent and not self.task.done():
            self.task.cancel()


async def kill_cancel_all(
    manager: OrderManager, *, on_progress: Callable[[KillProgress], None]
) -> None:
    """Run the loop for every trading (venue, account) at once; return when all are done."""
    keys = list(manager.trading_adapters())
    if not keys:
        return
    await asyncio.gather(*(_AccountKill(manager, key, on_progress).run() for key in keys))


class _AccountKill:
    """The loop for one (venue, account)."""

    def __init__(
        self,
        manager: OrderManager,
        key: AdapterKey,
        on_progress: Callable[[KillProgress], None],
    ) -> None:
        self.manager = manager
        self.venue, self.account = key
        self.adapter = manager.trading_adapters()[key]
        self.gate = manager.gate(key)
        self.worker = manager.workers()[key]
        self.config = manager.config
        self.scheduler = manager.scheduler
        self.on_progress = on_progress
        self.cancel_all: _Request | None = None
        self.read: _Request | None = None
        # Client id -> this kill's cancel request for it (started once per record per kill).
        self.requested: dict[str, asyncio.Task[Any]] = {}
        # The single cancels held back behind a full rate window (step 2), once per kill:
        # "off" (never held), "held" (until ``awaited`` has answered) or "spent".
        self.hold: Literal["off", "held", "spent"] = "off"
        # The cancel-all whose answer ends the hold (None while held: the next one created).
        self.awaited: _Request | None = None
        # What the last finished read found while everything was clear locally:
        # (reason, open orders at the venue, the read failed).
        self.venue_finding: tuple[str, int, bool] | None = None
        self.last_error: str | None = None

    # --- reporting -------------------------------------------------------------------------

    def _report(self, *, first_round: bool = False, done: bool = False) -> None:
        in_flight = self.manager.in_flight(self.venue, self.account)
        live = self.worker.live_records()
        unresolved = sum(1 for r in live if r.state == OrderState.PENDING)
        state: Literal["cancelling", "done", "error"] = "cancelling"
        venue_open = 0
        reason: str | None
        if done:
            state, reason = "done", None
        elif in_flight:
            reason = f"{in_flight} order(s) still in flight"
        elif unresolved:
            reason = f"{unresolved} order(s) with an unknown outcome"
        elif live:
            reason = f"{len(live)} order(s) still open at the venue"
        elif self.venue_finding is not None:
            reason, venue_open, failed = self.venue_finding
            if failed:
                state = "error"
        else:
            reason = REASON_FIRST_ROUND if first_round else REASON_READING
        try:
            self.on_progress(
                KillProgress(
                    venue=self.venue,
                    account=self.account,
                    state=state,
                    open_orders=0 if done else max(len(live), venue_open),
                    in_flight=0 if done else in_flight,
                    unresolved=0 if done else unresolved,
                    last_error=self.last_error,
                    reason=reason,
                )
            )
        except Exception:  # a broken progress callback must never stop the kill
            logger.exception("Kill progress callback failed")

    # --- the loop --------------------------------------------------------------------------

    async def run(self) -> None:
        started = self.scheduler.now()
        first_round = True
        try:
            while True:
                now = self.scheduler.now()
                slow = now - started >= timedelta(seconds=self.config.kill_slow_after_s)
                wait = self.config.kill_slow_round_s if slow else self.config.kill_round_s
                round_end = now + timedelta(seconds=wait)
                # 0. Progress first, with no await before it.
                self._report(first_round=first_round)
                first_round = False
                errors: list[str] = []
                # A quick cancel-all may close everything before step 2 sends single cancels,
                # so step 1 waits for its answer, but never beyond the round.
                await self._cancel_all_step(round_end, errors)
                await self._cancel_each_step(round_end, errors)
                finished = await self._confirm_step(round_end, errors)
                self.last_error = errors[-1] if errors else None
                if finished:
                    self._report(done=True)
                    return
                self._report()
                if self.scheduler.now() < round_end:
                    await sleep_until(self.scheduler, round_end)
        finally:
            # The kill is over (done, or its caller stopped it): requests still waiting at the
            # rate gate are no longer needed.
            for request in (self.cancel_all, self.read):
                if request is not None:
                    request.drop()

    async def _cancel_all_step(self, wait_until: datetime, errors: list[str]) -> None:
        """1. One venue-wide cancel-all at a time; a new one once the last one has answered."""
        if self.cancel_all is None:
            self.cancel_all = _Request(
                self.manager, self.gate, RequestKind.CANCEL_ALL, self.adapter.cancel_all
            )
            if self.hold == "held" and self.awaited is None:
                self.awaited = self.cancel_all
        await _wait_until(self.scheduler, [self.cancel_all.task], wait_until)
        if not self.cancel_all.done():
            return  # still waiting at the gate or for the venue: looked at next round
        finished, self.cancel_all = self.cancel_all, None
        if finished is self.awaited:
            self.hold, self.awaited = "spent", None  # it answered: the single cancels may go
        error = finished.error_text()
        if error is not None:
            errors.append(error)
            logger.warning(
                "Kill switch: cancel_all on %s %s failed: %s", self.venue, self.account, error
            )

    def _hold_single_cancels(self, wanted: int) -> bool:
        """Step 2's one exception (see the module docstring): hold the single cancels while the
        rate gate has no room for one, until the next cancel-all has answered; once per kill."""
        if (
            self.hold == "off"
            and wanted
            and not self.gate.admits_now(RequestKind.CANCEL, Priority.URGENT)
        ):
            self.hold = "held"
            self.awaited = self.cancel_all  # the one in progress, or (None) the next one
            logger.info(
                "Kill switch: the rate window of %s %s is full; its cancel-all goes first and "
                "the %d single cancel(s) follow once it has answered",
                self.venue,
                self.account,
                wanted,
            )
        return self.hold == "held"

    async def _cancel_each_step(self, round_end: datetime, errors: list[str]) -> None:
        """2. A persisted KILL cancel request for every local live record, started once."""
        wanted = [
            record
            for record in self.worker.live_records()
            if record.client_id not in self.requested
            or self._ask_again(self.requested[record.client_id], record)
        ]
        if self._hold_single_cancels(len(wanted)):
            return
        started: list[asyncio.Task[Any]] = []
        for record in wanted:
            task = self.manager.spawn(
                self.manager.cancel(
                    self.venue, self.account, record.client_id, reason=CancelReason.KILL
                )
            )
            self.requested[record.client_id] = task
            started.append(task)
        await _wait_until(self.scheduler, started, round_end)
        for task in started:
            if task.done() and not task.cancelled() and task.exception() is not None:
                errors.append(_short_error(task.exception()))  # type: ignore[arg-type]

    @staticmethod
    def _ask_again(previous: asyncio.Task[Any], record: ManagedOrder) -> bool:
        """Start this record's cancel again only when the last call finished without
        persisting the request (it raised); never while one is still running (the database
        may be down: one waiting call per order, not one per round)."""
        if not previous.done() or previous.cancelled():
            return False
        return record.cancel_requested_at is None

    async def _confirm_step(self, round_end: datetime, errors: list[str]) -> bool:
        """3. Done when nothing is in flight, nothing is live locally and a read started after
        that (and answered while it still held) shows nothing open at the venue."""
        if not self._clear():
            if self.read is not None:
                if not self.read.sent:
                    # Still waiting at the rate gate: withdrawn (it would spend a request on an
                    # answer that proves nothing); a new one starts once things are clear.
                    self.read.drop()
                    self.read = None
                else:
                    self.read.stale = True  # what it answers proves nothing any more
            return False
        if self.read is None:
            # ``venue_finding`` keeps what the last read found until this one answers (a read
            # can take longer than a round, for example behind a cancel-all that hangs).
            self.read = _Request(
                self.manager, self.gate, RequestKind.READ_OPEN_ORDERS, self.adapter.get_open_orders
            )
        await _wait_until(self.scheduler, [self.read.task], round_end)
        if not self.read.done():
            return False
        finished, self.read = self.read, None
        error = finished.error_text()
        if error is not None:
            errors.append(error)
            self.venue_finding = (REASON_READ_FAILED.format(error=error), 0, True)
            return False
        venue_open = len(finished.result or [])
        if venue_open:
            reason = f"{venue_open} order(s) still open at the venue"
            self.venue_finding = (reason, venue_open, False)
            return False
        if finished.stale or not self._clear():
            # (a) and (b) must still hold after the read (nothing landed meanwhile).
            self.venue_finding = (REASON_CHANGED, 0, False)
            return False
        return True

    def _clear(self) -> bool:
        return (
            self.manager.in_flight(self.venue, self.account) == 0 and not self.worker.live_records()
        )
