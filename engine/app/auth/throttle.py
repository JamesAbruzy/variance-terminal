"""Login throttle: limits password guessing per key.

The login API uses ONE global key for the single operator (see ``app.api.auth``), so this is
effectively a global limit on wrong passwords. The class itself works for any key.

Each failed password check records a timestamp. Once a key has ``max_failures`` failures
inside the sliding ``window``, it gets 429 until the oldest counted failure leaves the
window. While throttled, attempts are neither verified nor counted, so hammering the
endpoint does not extend the lockout and costs no argon2 CPU time.

In-memory on purpose: the engine is exactly one process (DECISIONS.md D-010).
"""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timedelta

# Safety valve: if many distinct keys fail once each, drop stale entries instead of growing forever.
_MAX_TRACKED_KEYS = 10_000


class LoginThrottle:
    def __init__(self, max_failures: int, window: timedelta) -> None:
        if max_failures < 1:
            raise ValueError("max_failures must be at least 1")
        if window <= timedelta(0):
            raise ValueError("window must be positive")
        self.max_failures = max_failures
        self.window = window
        self._failures: dict[str, deque[datetime]] = {}
        # The end of the block we already reported per key, so a flood of throttled requests
        # writes one "Login throttled" audit entry per block instead of one per request.
        self._reported_block: dict[str, datetime] = {}

    def _recent(self, key: str, now: datetime) -> deque[datetime]:
        """Failures for ``key`` still inside the window (older ones are dropped)."""
        failures = self._failures.get(key)
        if failures is None:
            return deque()
        while failures and now - failures[0] >= self.window:
            failures.popleft()
        if not failures:
            del self._failures[key]
            self._reported_block.pop(key, None)
        return failures

    def _unblock_at(self, key: str, now: datetime) -> datetime | None:
        """When ``key`` may try again, or ``None`` if it may try now."""
        failures = self._recent(key, now)
        if len(failures) < self.max_failures:
            return None
        # Allowed again once enough old failures have aged out to drop below the limit.
        return failures[len(failures) - self.max_failures] + self.window

    def retry_after(self, key: str, now: datetime) -> int | None:
        """Whole seconds until ``key`` may try again, or ``None`` if it may try now."""
        unblock_at = self._unblock_at(key, now)
        if unblock_at is None:
            return None
        return max(1, math.ceil((unblock_at - now).total_seconds()))

    def claim_block_report(self, key: str, now: datetime) -> bool:
        """True for the first throttled attempt of each block, False for the rest.

        Lets the caller log "Login throttled" once per block, so someone hammering the
        endpoint cannot grow the event log without limit.
        """
        unblock_at = self._unblock_at(key, now)
        if unblock_at is None or self._reported_block.get(key) == unblock_at:
            return False
        self._reported_block[key] = unblock_at
        return True

    def record_failure(self, key: str, now: datetime) -> None:
        if len(self._failures) >= _MAX_TRACKED_KEYS:
            for tracked in list(self._failures):
                self._recent(tracked, now)
        self._recent(key, now)
        self._failures.setdefault(key, deque()).append(now)

    def reset(self, key: str) -> None:
        """Forget all failures for ``key`` (after a successful login)."""
        self._failures.pop(key, None)
        self._reported_block.pop(key, None)
