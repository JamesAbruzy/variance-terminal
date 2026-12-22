"""A client-side REST budget: request weight per sliding window (D-064).

Venues limit REST calls per IP, counting each request as a "weight" (Binance: depth 1000 costs
20, exchangeInfo 1, ...) or simply as 1 (Lighter). Market data may use at most HALF of each
venue's documented budget, so orders and reconciliation (Phases 4-5) always have the other
half. Every ``RestClient`` request takes its weight from one of these first.

    budget = WeightBudget(600, venue=VenueId.HYPERLIQUID)   # 600 weight a minute
    await budget.acquire(20)          # waits until 20 fit; VenueRateLimited if > 5 s away
    budget.remaining()                # what is left in the current window
    budget.note_server_usage(used=2000, server_limit=2400)   # Binance's X-MBX-USED-WEIGHT-1M
    budget.snapshot(VenueId.HYPERLIQUID, now)                # RateLimitBudget for the API
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta

from app.domain.enums import VenueId
from app.domain.models import RateLimitBudget
from app.venues.errors import VenueRateLimited

# Binance escalates ignored 429s into IP bans; above this share of the venue's own limit
# (reported by the server itself) we stop until the window rolls over.
SERVER_USAGE_STOP_SHARE = 0.8


class WeightBudget:
    def __init__(
        self,
        limit: int,
        window_s: float = 60.0,
        monotonic: Callable[[], float] = time.monotonic,
        *,
        venue: VenueId | None = None,
    ) -> None:
        if limit < 1 or window_s <= 0:
            raise ValueError("limit must be at least 1 and window_s above 0")
        self.limit = limit
        self.window_s = window_s
        self.venue = venue
        self._monotonic = monotonic
        self._log: deque[tuple[float, int]] = deque()  # (time taken, weight)
        self._used = 0
        self._blocked_until = 0.0  # set by note_server_usage
        self._lock = asyncio.Lock()

    def _expire(self, now: float) -> None:
        while self._log and self._log[0][0] <= now - self.window_s:
            _taken, weight = self._log.popleft()
            self._used -= weight

    def remaining(self) -> int:
        now = self._monotonic()
        if now < self._blocked_until:
            return 0
        self._expire(now)
        return max(0, self.limit - self._used)

    def _wait_for(self, weight: int, now: float) -> float:
        """Seconds until ``weight`` fits (0 = now)."""
        if now < self._blocked_until:
            return self._blocked_until - now
        self._expire(now)
        if self._used + weight <= self.limit:
            return 0.0
        # Walk the log from the oldest entry until enough weight has expired.
        need = self._used + weight - self.limit
        freed = 0
        for taken, entry_weight in self._log:
            freed += entry_weight
            if freed >= need:
                return taken + self.window_s - now
        return self.window_s  # unreachable while weight <= limit

    async def acquire(self, weight: int, *, max_wait_s: float = 5.0) -> None:
        """Take ``weight`` from the budget, waiting until it fits.

        Raises ``VenueRateLimited`` instead of waiting when that would take longer than
        ``max_wait_s`` (the caller decides whether to retry later). One caller at a time, in
        arrival order, so a big request is not starved by a stream of small ones."""
        if weight < 0:
            raise ValueError("weight cannot be negative")
        if weight > self.limit:
            raise ValueError(f"weight {weight} can never fit a budget of {self.limit}")
        async with self._lock:
            while True:
                now = self._monotonic()
                wait = self._wait_for(weight, now)
                if wait <= 0:
                    self._log.append((now, weight))
                    self._used += weight
                    return
                if wait > max_wait_s:
                    raise VenueRateLimited(
                        wait,
                        venue=self.venue,
                        message=f"REST budget used up; retry in {wait:.1f} s",
                    )
                await asyncio.sleep(wait)

    def note_server_usage(self, used: int, server_limit: int) -> None:
        """Feed back the server's own count (Binance ``X-MBX-USED-WEIGHT-1M``).

        When the server reports more than 80 % of ITS limit used (other processes on the same
        IP count too), treat this budget as empty until a full window has passed."""
        if server_limit <= 0:
            return
        if used > SERVER_USAGE_STOP_SHARE * server_limit:
            self._blocked_until = max(self._blocked_until, self._monotonic() + self.window_s)

    def snapshot(self, venue: VenueId, now: datetime) -> RateLimitBudget:
        """The budget as the API shows it (``now`` is wall-clock time for ``updated_at``)."""
        remaining = self.remaining()
        mono = self._monotonic()
        resets_at = None
        if mono < self._blocked_until:
            resets_at = now + timedelta(seconds=self._blocked_until - mono)
        return RateLimitBudget(
            venue=venue,
            limit=self.limit,
            remaining=min(remaining, self.limit),
            window_seconds=max(1, round(self.window_s)),
            resets_at=resets_at,
            updated_at=now,
        )
