"""The injectable scheduler (ARCHITECTURE Part 5 §5.6): ordering, cancelling, fresh contexts and
settling with worker probes."""

from __future__ import annotations

import asyncio
import contextvars
from datetime import UTC, datetime, timedelta

import pytest
from helpers import FakeClock

from app.core.scheduler import LoopScheduler, VirtualScheduler, sleep_until

T0 = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
PROBE_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar("PROBE_VAR", default=None)


async def test_equal_due_times_run_in_scheduling_order() -> None:
    scheduler = VirtualScheduler(T0)
    ran: list[str] = []
    for name in ("a", "b", "c"):
        scheduler.call_at(T0 + timedelta(seconds=1), lambda name=name: ran.append(name))
    scheduler.call_at(T0 + timedelta(seconds=0.5), lambda: ran.append("early"))
    await scheduler.advance(1)
    assert ran == ["early", "a", "b", "c"]
    assert scheduler.now() == T0 + timedelta(seconds=1)


async def test_now_is_each_callbacks_due_time_then_the_target() -> None:
    scheduler = VirtualScheduler(T0)
    seen: list[datetime] = []
    scheduler.call_at(T0 + timedelta(seconds=2), lambda: seen.append(scheduler.now()))
    scheduler.call_at(T0 + timedelta(seconds=5), lambda: seen.append(scheduler.now()))
    await scheduler.run_until(T0 + timedelta(seconds=10))
    assert seen == [T0 + timedelta(seconds=2), T0 + timedelta(seconds=5)]
    assert scheduler.now() == T0 + timedelta(seconds=10)
    # Time never goes backwards.
    await scheduler.run_until(T0)
    assert scheduler.now() == T0 + timedelta(seconds=10)


async def test_a_past_due_callback_runs_at_the_current_time() -> None:
    scheduler = VirtualScheduler(T0 + timedelta(seconds=10))
    seen: list[datetime] = []
    scheduler.call_at(T0, lambda: seen.append(scheduler.now()))
    await scheduler.advance(0)
    assert seen == [T0 + timedelta(seconds=10)]


async def test_cancel_before_due_never_runs() -> None:
    scheduler = VirtualScheduler(T0)
    ran: list[str] = []
    handle = scheduler.call_at(T0 + timedelta(seconds=1), lambda: ran.append("x"))
    scheduler.call_at(T0 + timedelta(seconds=1), lambda: ran.append("y"))
    assert scheduler.pending() == 2
    handle.cancel()
    assert scheduler.pending() == 1
    await scheduler.advance(5)
    assert ran == ["y"]


async def test_callbacks_scheduled_by_callbacks_run_when_due() -> None:
    scheduler = VirtualScheduler(T0)
    ran: list[str] = []

    def first() -> None:
        ran.append("first")
        scheduler.call_at(scheduler.now() + timedelta(seconds=1), lambda: ran.append("second"))
        scheduler.call_at(scheduler.now() + timedelta(seconds=100), lambda: ran.append("late"))

    scheduler.call_at(T0 + timedelta(seconds=1), first)
    await scheduler.advance(5)
    assert ran == ["first", "second"]


async def test_virtual_callbacks_run_in_a_fresh_context() -> None:
    scheduler = VirtualScheduler(T0)
    seen: list[str | None] = []
    token = PROBE_VAR.set("inside an order call")
    try:
        scheduler.call_at(T0 + timedelta(seconds=1), lambda: seen.append(PROBE_VAR.get()))
    finally:
        PROBE_VAR.reset(token)
    token = PROBE_VAR.set("set while advancing")
    try:
        await scheduler.advance(1)
    finally:
        PROBE_VAR.reset(token)
    assert seen == [None]


async def test_loop_callbacks_run_in_a_fresh_context() -> None:
    clock = FakeClock(T0)
    scheduler = LoopScheduler(clock)
    done = asyncio.Event()
    seen: list[str | None] = []

    def callback() -> None:
        seen.append(PROBE_VAR.get())
        done.set()

    token = PROBE_VAR.set("inside an order call")
    try:
        scheduler.call_at(T0, callback)  # due now: runs on the next loop turn
    finally:
        PROBE_VAR.reset(token)
    await asyncio.wait_for(done.wait(), 1)
    assert seen == [None]
    assert scheduler.now() == T0


async def test_loop_scheduler_cancel_and_delay() -> None:
    clock = FakeClock(T0)
    scheduler = LoopScheduler(clock)
    ran: list[str] = []
    handle = scheduler.call_at(T0 + timedelta(milliseconds=30), lambda: ran.append("cancelled"))
    handle.cancel()
    scheduler.call_at(T0 + timedelta(milliseconds=10), lambda: ran.append("ran"))
    await asyncio.sleep(0.08)
    assert ran == ["ran"]


async def test_a_raising_callback_does_not_stop_the_others() -> None:
    scheduler = VirtualScheduler(T0)
    ran: list[str] = []

    def broken() -> None:
        raise RuntimeError("boom")

    scheduler.call_at(T0 + timedelta(seconds=1), broken)
    scheduler.call_at(T0 + timedelta(seconds=1), lambda: ran.append("after"))
    await scheduler.advance(1)
    assert ran == ["after"]


class QueueWorker:
    """A tiny serial worker, like the order manager's and the paper venue's."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.busy = False
        self.done: list[str] = []
        self.task = asyncio.create_task(self._run())

    def idle(self) -> bool:
        return self.queue.empty() and not self.busy

    async def _run(self) -> None:
        while True:
            item = await self.queue.get()
            self.busy = True
            try:
                for _ in range(5):  # several loop turns of work, as a database write would take
                    await asyncio.sleep(0)
                self.done.append(item)
                if item == "chain":
                    self.queue.put_nowait("chained")
            finally:
                self.busy = False


async def test_settle_waits_for_every_worker_probe() -> None:
    scheduler = VirtualScheduler(T0)
    worker = QueueWorker()
    scheduler.add_idle_probe(worker.idle)
    try:
        scheduler.call_at(T0 + timedelta(seconds=1), lambda: worker.queue.put_nowait("chain"))
        await scheduler.advance(1)
        # The callback's work AND the work it chained are finished when advance returns.
        assert worker.done == ["chain", "chained"]
        worker.queue.put_nowait("direct")
        await scheduler.settle()
        assert worker.done == ["chain", "chained", "direct"]
    finally:
        worker.task.cancel()


async def test_settle_gives_up_after_its_wall_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = VirtualScheduler(T0)
    monkeypatch.setattr(VirtualScheduler, "SETTLE_TIMEOUT_S", 0.05)
    scheduler.add_idle_probe(lambda: False)  # a worker that never becomes idle
    with pytest.raises(RuntimeError, match="the replay harness did not settle"):
        await scheduler.settle()


def test_a_naive_start_is_refused() -> None:
    with pytest.raises(ValueError):
        VirtualScheduler(datetime(2026, 10, 11, 12, 0))  # naive on purpose


async def test_sleep_until_wakes_at_the_due_time_and_cleans_up_on_cancel() -> None:
    scheduler = VirtualScheduler(T0)
    woke: list[datetime] = []

    async def sleeper() -> None:
        await sleep_until(scheduler, T0 + timedelta(seconds=3))
        woke.append(scheduler.now())

    task = asyncio.create_task(sleeper())
    await scheduler.settle()
    await scheduler.advance(2)
    assert woke == []
    await scheduler.advance(1)
    await task
    assert woke == [T0 + timedelta(seconds=3)]

    cancelled = asyncio.create_task(sleep_until(scheduler, T0 + timedelta(seconds=60)))
    await scheduler.settle()
    assert scheduler.pending() == 1
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert scheduler.pending() == 0
