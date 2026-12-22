"""Reconnect pacing: exponential backoff with jitter, and a cap on attempts per minute.

Why both: backoff spaces out retries after a failure (0.5 s, 1 s, 2 s ... up to 30 s), so a
venue that is down is not hammered. Jitter (x0.8 to x1.2) stops several links that failed at
the same moment from retrying in lock-step. The attempt limiter is a hard ceiling on top:
Hyperliquid allows 30 new connections a minute per IP, and our links never use more than 10.

    backoff = Backoff()
    delay = backoff.next_delay()   # 0.5 s +-20 %, then 1 s, 2 s, ...
    backoff.reset()                # after a connection stayed up long enough

    limiter = AttemptLimiter(max_per_minute=10)
    await limiter.acquire()        # waits if 10 attempts already happened in the last minute
"""

from __future__ import annotations

import asyncio
import random as _random
import time
from collections import deque
from collections.abc import Awaitable, Callable


class Backoff:
    def __init__(
        self,
        base_s: float = 0.5,
        factor: float = 2.0,
        cap_s: float = 30.0,
        jitter: tuple[float, float] = (0.8, 1.2),
        random: Callable[[], float] = _random.random,
    ) -> None:
        if base_s <= 0 or factor < 1 or cap_s < base_s:
            raise ValueError("need base_s > 0, factor >= 1 and cap_s >= base_s")
        low, high = jitter
        if not 0 < low <= high:
            raise ValueError("jitter must be (low, high) with 0 < low <= high")
        self.base_s = base_s
        self.factor = factor
        self.cap_s = cap_s
        self.jitter = (low, high)
        self._random = random
        self._attempt = 0

    @property
    def attempt(self) -> int:
        """How many delays were handed out since the last reset."""
        return self._attempt

    def next_delay(self) -> float:
        """The next wait in seconds: base * factor^n, capped, then times a random jitter."""
        raw = min(self.cap_s, self.base_s * self.factor**self._attempt)
        self._attempt += 1
        low, high = self.jitter
        return raw * (low + (high - low) * self._random())

    def reset(self) -> None:
        self._attempt = 0


class AttemptLimiter:
    """At most ``max_per_minute`` attempts in any 60-second window."""

    WINDOW_S = 60.0

    def __init__(
        self,
        max_per_minute: int = 10,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if max_per_minute < 1:
            raise ValueError("max_per_minute must be at least 1")
        self.max_per_minute = max_per_minute
        self._monotonic = monotonic
        self._sleep = sleep
        self._attempts: deque[float] = deque()

    def seconds_until_allowed(self) -> float:
        """0 when an attempt may start now, else how long to wait."""
        now = self._monotonic()
        while self._attempts and self._attempts[0] <= now - self.WINDOW_S:
            self._attempts.popleft()
        if len(self._attempts) < self.max_per_minute:
            return 0.0
        return self._attempts[0] + self.WINDOW_S - now

    def record(self) -> None:
        self._attempts.append(self._monotonic())

    async def acquire(self) -> None:
        """Wait until an attempt is allowed, then count it."""
        while (wait := self.seconds_until_allowed()) > 0:
            await self._sleep(wait)
        self.record()
