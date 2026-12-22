"""The rate gate per (venue, account) (Phase 4 contract §6.10, D-119).

Every request the order manager sends (places, cancels, cancel-alls, account reads, lookups)
first ``acquire``s here. Each request kind costs units in each of the venue's sliding windows
(``app.orders.limits``), and:

- ENTRY (bids) and EXIT (take-profits, lookups, reconciliation reads) fit only within the
  engine's SHARE of every window (``engine_limit``). EXIT waiters go before ENTRY waiters,
  first in, first out within a priority.
- URGENT (cancels, cancel-alls, stop exits, the kill switch's reads) goes first and may also
  use what market data leaves of a shared window, but NEVER beyond the venue's own limit:
  past it, the venue would only answer 429.
- ``first=True`` (URGENT only) queues ahead of every other waiter, URGENT ones included. Only
  the kill switch's venue-wide cancel-all and its confirming read use it: one cancel-all
  (1 request) must never wait behind the individual cancels it makes unnecessary (D-132).

Waiters wake up (on the injectable scheduler) at the moment enough units expire. Nothing here
refunds a unit: a request that was acquired counts, whether or not it was then sent
(conservative).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from app.core.scheduler import Cancellable, Scheduler
from app.domain.enums import VenueId
from app.orders.limits import RateLimitSpec, RateWindow
from app.orders.types import Priority, RequestKind
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = ["OrderRateGate", "RateGateSnapshot", "RateWindowSnapshot", "UsageCategory"]

UsageCategory = Literal["orders", "cancels", "reads"]
_CATEGORY: Mapping[RequestKind, UsageCategory] = {
    RequestKind.PLACE: "orders",
    RequestKind.CANCEL: "cancels",
    RequestKind.CANCEL_ALL: "cancels",
    RequestKind.READ_OPEN_ORDERS: "reads",
    RequestKind.READ_POSITIONS: "reads",
    RequestKind.READ_BALANCES: "reads",
    RequestKind.READ_FILLS: "reads",
    RequestKind.LOOKUP: "reads",
}
# The "URGENT requests are using the venue's reserve" warning: at most once a minute per window.
_RESERVE_WARNING_EVERY_S = 60.0
# Wake-ups are scheduled this much after the exact expiry, so a clock that rounds (datetime to
# microseconds, floats) never wakes a hair too early and spins at the same instant.
_WAKEUP_MARGIN_S = 0.001


@dataclass(frozen=True)
class RateWindowSnapshot:
    name: str
    window_seconds: int
    limit: int  # the engine's share
    venue_limit: int
    used: int
    used_by: Mapping[UsageCategory, int]
    remaining: int  # of the engine's share (0 when URGENT dipped into the reserve)


@dataclass(frozen=True)
class RateGateSnapshot:
    venue: VenueId
    account: str
    windows: tuple[RateWindowSnapshot, ...]
    waiting: int
    oldest_wait_s: float | None


@dataclass
class _Window:
    spec: RateWindow
    # (monotonic time, units, category) of every acquired request, oldest first.
    log: deque[tuple[float, int, UsageCategory]] = field(default_factory=deque)
    used: int = 0

    def expire(self, now: float) -> None:
        horizon = now - self.spec.window_s
        while self.log and self.log[0][0] <= horizon:
            _t, units, _cat = self.log.popleft()
            self.used -= units

    def free_at(self, now: float, needed_used: int) -> float:
        """The monotonic time when ``used`` will have dropped to at most ``needed_used``."""
        if self.used <= needed_used:
            return now
        used = self.used
        for t, units, _cat in self.log:
            used -= units
            if used <= needed_used:
                return t + self.spec.window_s
        return now  # not reached: with every entry expired, used is 0


@dataclass
class _Waiter:
    priority: Priority
    seq: int
    kind: RequestKind
    future: asyncio.Future[None]
    since: float
    rank: int  # queue order: the priority, or -1 for a ``first`` request (ahead of URGENT)


def _rank(priority: Priority, first: bool) -> int:
    return -1 if first else int(priority)


class OrderRateGate:
    def __init__(
        self,
        venue: VenueId,
        account: str,
        spec: RateLimitSpec,
        *,
        scheduler: Scheduler,
        monotonic: Callable[[], float] = time.monotonic,
        market_usage: Callable[[str], int | None] = lambda window: None,
    ) -> None:
        self.venue = VenueId(venue)
        self.account = account
        self._spec = spec
        self._scheduler = scheduler
        self._monotonic = monotonic
        self._market_usage = market_usage
        self._windows = [_Window(window) for window in spec.windows]
        self._waiters: list[_Waiter] = []
        self._seq = itertools.count()
        self._wakeup: Cancellable | None = None
        self._last_reserve_warning: dict[str, float] = {}

    # --- acquiring -------------------------------------------------------------------------

    async def acquire(self, kind: RequestKind, priority: Priority, *, first: bool = False) -> None:
        """Wait until a request of ``kind`` fits, then count it. Cancelling the waiting task
        removes it from the queue (nothing is counted).

        ``first`` (URGENT only): queue ahead of every other waiter, other URGENT ones included
        (the kill switch's cancel-all and confirming read). The limits are URGENT's."""
        kind = RequestKind(kind)
        priority = Priority(priority)
        if first and priority != Priority.URGENT:
            raise ValueError("only an URGENT request can go first")
        rank = _rank(priority, first)
        now = self._monotonic()
        self._expire(now)
        # A request may go at once only if nobody as urgent (or more) is already waiting:
        # otherwise it would jump the queue.
        ahead = any(w.rank <= rank and not w.future.done() for w in self._waiters)
        if not ahead and self._fits(kind, priority):
            self._record(kind, now, priority)
            return
        loop = asyncio.get_running_loop()
        waiter = _Waiter(priority, next(self._seq), kind, loop.create_future(), now, rank)
        self._waiters.append(waiter)
        self._waiters.sort(key=lambda w: (w.rank, w.seq))
        self._schedule_wakeup()
        try:
            await waiter.future
        except asyncio.CancelledError:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
                self._schedule_wakeup()
            raise

    def admits_now(self, kind: RequestKind, priority: Priority) -> bool:
        """Would a request of ``kind`` at ``priority`` go at once (nobody at least as urgent is
        waiting ahead of it, and it fits every window)? Counts nothing.

        The kill switch asks this before it queues single cancels: when they would only wait
        behind a full window, its one cancel-all (first in line) goes alone (``app.orders.kill``).
        """
        kind = RequestKind(kind)
        priority = Priority(priority)
        self._expire(self._monotonic())
        rank = _rank(priority, False)
        if any(w.rank <= rank and not w.future.done() for w in self._waiters):
            return False
        return self._fits(kind, priority)

    def _fits(self, kind: RequestKind, priority: Priority) -> bool:
        for window in self._windows:
            cost = self._spec.cost(kind, window.spec.name)
            if cost and window.used + cost > self._limit(window, priority):
                return False
        return True

    def _limit(self, window: _Window, priority: Priority) -> int:
        spec = window.spec
        if priority != Priority.URGENT:
            return spec.engine_limit
        if not spec.shared_with_market_data:
            return spec.venue_limit
        market = self._market_usage(spec.name)
        if market is None:  # unknown: assume market data used its whole share
            market = spec.venue_limit - spec.engine_limit
        return max(0, spec.venue_limit - max(0, int(market)))

    def _record(self, kind: RequestKind, now: float, priority: Priority) -> None:
        category = _CATEGORY[kind]
        for window in self._windows:
            cost = self._spec.cost(kind, window.spec.name)
            if not cost:
                continue
            window.log.append((now, cost, category))
            window.used += cost
            if priority == Priority.URGENT and window.used > window.spec.engine_limit:
                self._warn_reserve(window.spec.name, now)

    def _warn_reserve(self, window: str, now: float) -> None:
        last = self._last_reserve_warning.get(window)
        if last is not None and now - last < _RESERVE_WARNING_EVERY_S:
            return
        self._last_reserve_warning[window] = now
        logger.warning(
            "URGENT requests are using the venue's reserve on %s (%s)",
            get_venue(self.venue).name,
            window,
        )

    def _expire(self, now: float) -> None:
        for window in self._windows:
            window.expire(now)

    # --- waking waiters --------------------------------------------------------------------

    def _dispatch(self) -> None:
        """Grant waiters in (rank, arrival) order while the head one fits."""
        self._wakeup = None
        now = self._monotonic()
        self._expire(now)
        while self._waiters:
            head = self._waiters[0]
            if head.future.done():  # cancelled meanwhile
                self._waiters.pop(0)
                continue
            if not self._fits(head.kind, head.priority):
                break
            self._waiters.pop(0)
            self._record(head.kind, now, head.priority)
            head.future.set_result(None)
        self._schedule_wakeup()

    def _schedule_wakeup(self) -> None:
        if self._wakeup is not None:
            self._wakeup.cancel()
            self._wakeup = None
        if not self._waiters:
            return
        head = self._waiters[0]
        now = self._monotonic()
        self._expire(now)
        due = now
        for window in self._windows:
            cost = self._spec.cost(head.kind, window.spec.name)
            if not cost:
                continue
            limit = self._limit(window, head.priority)
            if cost > limit:
                # Can never fit this window as configured (a cost above the limit): wait a
                # whole window and try again rather than spin.
                due = max(due, now + window.spec.window_s)
                continue
            due = max(due, window.free_at(now, limit - cost))
        delay = max(0.0, due - now)
        if delay > 0:
            delay += _WAKEUP_MARGIN_S
        when: datetime = self._scheduler.now() + timedelta(seconds=delay)
        self._wakeup = self._scheduler.call_at(when, self._dispatch)

    # --- reading ---------------------------------------------------------------------------

    def remaining(self) -> int:
        """The smallest engine-share remainder over the windows (0 when URGENT dipped into the
        reserve)."""
        self._expire(self._monotonic())
        if not self._windows:
            return 0
        return min(max(0, w.spec.engine_limit - w.used) for w in self._windows)

    def waiting(self) -> int:
        return sum(1 for w in self._waiters if not w.future.done())

    def oldest_wait_s(self) -> float | None:
        waiting = [w for w in self._waiters if not w.future.done()]
        if not waiting:
            return None
        return max(0.0, self._monotonic() - min(w.since for w in waiting))

    def snapshot(self, now: datetime) -> RateGateSnapshot:
        """For System Monitoring and ``/api/engine`` (``now`` is unused by the sliding logs,
        which run on the monotonic clock; it is part of the pinned signature)."""
        del now
        self._expire(self._monotonic())
        windows = []
        for window in self._windows:
            used_by: dict[UsageCategory, int] = {"orders": 0, "cancels": 0, "reads": 0}
            for _t, units, category in window.log:
                used_by[category] += units
            windows.append(
                RateWindowSnapshot(
                    name=window.spec.name,
                    window_seconds=round(window.spec.window_s),
                    limit=window.spec.engine_limit,
                    venue_limit=window.spec.venue_limit,
                    used=window.used,
                    used_by=used_by,
                    remaining=max(0, window.spec.engine_limit - window.used),
                )
            )
        return RateGateSnapshot(
            venue=self.venue,
            account=self.account,
            windows=tuple(windows),
            waiting=self.waiting(),
            oldest_wait_s=self.oldest_wait_s(),
        )
