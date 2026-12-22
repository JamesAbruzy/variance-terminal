"""The engine's injectable time for waiting: timers, deadlines, backoffs, periodic jobs.

Every Phase 4 component that waits on time for its logic takes a ``Scheduler`` (Phase 4
contract §5.6) instead of calling ``asyncio.sleep``. Two implementations:

- ``LoopScheduler``: real time, on the running asyncio loop (the engine).
- ``VirtualScheduler``: virtual time that only moves when a test or the replay harness says
  so. The same tape replayed twice then gives the same events, ids and PnL.

Every callback runs in a FRESH ``contextvars.Context``. Why: asyncio copies the caller's
context into ``call_later`` callbacks, so a timer scheduled from inside an order-manager call
would otherwise still "be inside" that call when it fires much later, and the paper trading
permit (which checks the order context, D-104) could be satisfied by a stray timer.
"""

from __future__ import annotations

import asyncio
import contextvars
import heapq
import itertools
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from app.core.clock import Clock

logger = logging.getLogger(__name__)

__all__ = [
    "Cancellable",
    "LoopScheduler",
    "Scheduler",
    "VirtualScheduler",
    "sleep_until",
]


class Cancellable(Protocol):
    def cancel(self) -> None: ...


class Scheduler(Protocol):
    def now(self) -> datetime:
        """The current time, aware UTC."""
        ...

    def call_at(self, when: datetime, callback: Callable[[], None]) -> Cancellable:
        """Run ``callback`` (in a fresh context) at ``when``; a time in the past runs it as soon
        as possible. The result's ``cancel()`` stops it if it has not run yet."""
        ...


def _run_fresh(callback: Callable[[], None]) -> None:
    """Run ``callback`` in a brand-new, empty context (no ContextVar set by any caller)."""
    contextvars.Context().run(callback)


class LoopScheduler:
    """Real time: ``now()`` is the engine clock; ``call_at`` uses the running loop's timer."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def now(self) -> datetime:
        return self._clock()

    def call_at(self, when: datetime, callback: Callable[[], None]) -> Cancellable:
        loop = asyncio.get_running_loop()
        delay = max(0.0, (when - self._clock()).total_seconds())
        # context=Context(): the callback never inherits the caller's ContextVars (D-104).
        return loop.call_later(delay, callback, context=contextvars.Context())


@dataclass(order=True)
class _Timer:
    due: datetime
    seq: int
    callback: Callable[[], None] = field(compare=False)
    cancelled: bool = field(default=False, compare=False)

    def cancel(self) -> None:
        self.cancelled = True


class VirtualScheduler:
    """Virtual time for tests and the replay harness.

    Time stands still until ``run_until`` / ``advance`` moves it. Due callbacks run in
    (due time, scheduling order) order; before each, ``now()`` becomes its due time, and after
    each, ``settle()`` lets every worker finish what the callback started.
    """

    # settle(): how many consecutive idle rounds count as "settled", how many rounds use
    # sleep(0) before switching to 1 ms sleeps, and the wall-time limit.
    SETTLE_IDLE_ROUNDS = 3
    SETTLE_FAST_ROUNDS = 10
    SETTLE_TIMEOUT_S = 10.0

    def __init__(self, start: datetime) -> None:
        if start.tzinfo is None:
            raise ValueError("start must be timezone-aware (UTC)")
        self._now = start
        self._timers: list[_Timer] = []
        self._seq = itertools.count()
        self._probes: list[Callable[[], bool]] = []

    def now(self) -> datetime:
        return self._now

    def call_at(self, when: datetime, callback: Callable[[], None]) -> Cancellable:
        timer = _Timer(when, next(self._seq), callback)
        heapq.heappush(self._timers, timer)
        return timer

    def add_idle_probe(self, probe: Callable[[], bool]) -> None:
        """Register a worker's "am I idle?" (queue empty, nothing in progress)."""
        self._probes.append(probe)

    def pending(self) -> int:
        """How many timers have not run (or been cancelled) yet; for tests."""
        return sum(1 for timer in self._timers if not timer.cancelled)

    async def run_until(self, when: datetime) -> None:
        """Run every callback due at or before ``when``, in order, then set ``now() = when``.

        Callbacks scheduled while this runs (by earlier callbacks or the workers they woke)
        also run if they fall due by ``when``. Time never goes backwards.
        """
        while self._timers:
            timer = self._timers[0]
            if timer.cancelled:
                heapq.heappop(self._timers)
                continue
            if timer.due > when:
                break
            heapq.heappop(self._timers)
            self._now = max(self._now, timer.due)
            try:
                _run_fresh(timer.callback)
            except Exception:
                # Like asyncio's loop: a failing callback is logged, the others still run.
                logger.exception("A scheduled callback raised")
            await self.settle()
        self._now = max(self._now, when)

    async def advance(self, seconds: float) -> None:
        """Move time forward by ``seconds`` with no outside events (timers fire)."""
        await self.run_until(self._now + timedelta(seconds=seconds))

    async def settle(self) -> None:
        """Yield to the loop until every idle probe reports idle for 3 rounds in a row.

        ``sleep(0)`` for the first 10 rounds, then 1 ms sleeps (a worker may be waiting on a
        database thread). Raises RuntimeError after 10 s of wall time.
        """
        deadline = time.monotonic() + self.SETTLE_TIMEOUT_S
        idle_rounds = 0
        rounds = 0
        while idle_rounds < self.SETTLE_IDLE_ROUNDS:
            if rounds < self.SETTLE_FAST_ROUNDS:
                await asyncio.sleep(0)
            else:
                await asyncio.sleep(0.001)
            rounds += 1
            if all(probe() for probe in self._probes):
                idle_rounds += 1
            else:
                idle_rounds = 0
            if time.monotonic() > deadline:
                raise RuntimeError("the replay harness did not settle")


async def sleep_until(scheduler: Scheduler, when: datetime) -> None:
    """Wait until ``when`` on ``scheduler`` (the injectable replacement for asyncio.sleep).

    If the waiting task is cancelled, the timer is cancelled too.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[None] = loop.create_future()

    def wake() -> None:
        if not future.done():
            future.set_result(None)

    handle = scheduler.call_at(when, wake)
    try:
        await future
    finally:
        handle.cancel()
