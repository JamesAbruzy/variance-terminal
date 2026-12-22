"""How many venue subscribe / unsubscribe calls the hub may make, per venue.

Why: the hub caps how many streams a venue carries (50 per channel), but without this nothing
capped how OFTEN they change. One browser tab rotating keys at the allowed 20 messages a
second made the hub send about 1200 subscribe / unsubscribe messages a minute to Lighter,
whose documented limit is 200 client messages a minute per connection (it may then drop the
socket, and "when you're rate-limited on WebSocket, REST also gets rate-limited"). Hyperliquid
allows 2000 a minute per IP, across every connection, and from Phase 5 the same budget carries
order traffic.

So each venue whose adapter declares ``control_messages_per_min`` gets a ``ControlBudget``:

- every venue call the hub PLANS (a subscribe, an unsubscribe) is ``enqueue``d at once, so a
  new subscription can be refused while the budget is spent (``headroom``);
- the call itself waits in ``take`` until it fits the sliding window, and is skipped (and
  costs nothing) when it is no longer needed by then: a subscribe followed quickly by an
  unsubscribe sends nothing at all.

The declared number is about HALF the venue's limit: the other half is for the adapter's own
messages (pings every 2.5 s, book resyncs, re-subscribing after a reconnect). Binance declares
none: its ``StreamSet`` already paces and batches every control message per link.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Callable


class ControlBudget:
    """At most ``limit`` venue calls in any ``window_s`` seconds (``limit=None``: no limit)."""

    def __init__(
        self,
        limit: int | None,
        *,
        window_s: float = 60.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if limit is not None and (isinstance(limit, bool) or limit < 1):
            raise ValueError("limit must be a whole number of at least 1, or None")
        if not window_s > 0:
            raise ValueError("window_s must be positive")
        self.limit = limit
        self.window_s = window_s
        self._monotonic = monotonic
        self._sent: deque[float] = deque()  # monotonic times of the calls made in the window
        self.queued = 0  # calls planned but not made (and not dropped) yet

    @property
    def limited(self) -> bool:
        return self.limit is not None

    def _expire(self) -> None:
        cutoff = self._monotonic() - self.window_s
        while self._sent and self._sent[0] <= cutoff:
            self._sent.popleft()

    def sent_in_window(self) -> int:
        self._expire()
        return len(self._sent)

    def headroom(self) -> int | None:
        """How many more calls fit the current window, counting the planned ones (None when
        unlimited). Can be negative when calls that were not admission-checked (pins, the
        unsubscribes after a grace period) are waiting."""
        if self.limit is None:
            return None
        return self.limit - self.sent_in_window() - self.queued

    def retry_after_s(self) -> float:
        """Seconds until the oldest call in the window leaves it (0 when there is none)."""
        self._expire()
        if not self._sent:
            return 0.0
        return max(0.0, self._sent[0] + self.window_s - self._monotonic())

    def retry_after_whole_s(self) -> int:
        """``retry_after_s`` rounded up to whole seconds, at least 1 (for messages)."""
        return max(1, math.ceil(self.retry_after_s()))

    def enqueue(self) -> None:
        """A call was planned: it counts against ``headroom`` from now on."""
        self.queued += 1

    async def take(self, still_needed: Callable[[], bool]) -> bool:
        """Wait until one more call fits, then count it as made and return True. Returns False
        (and frees the planned slot) as soon as ``still_needed()`` is false: then the caller
        sends nothing. Call it once per ``enqueue``."""
        try:
            while True:
                if not still_needed():
                    return False
                if self.limit is None or self.sent_in_window() < self.limit:
                    self._sent.append(self._monotonic())
                    return True
                await asyncio.sleep(max(0.01, self.retry_after_s()))
        finally:
            self.queued = max(0, self.queued - 1)
