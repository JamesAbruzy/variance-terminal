"""Pace the client messages an adapter sends on ONE WebSocket connection (D-125).

Why: Lighter allows 200 client messages a minute per connection and may drop the socket
beyond that ("when you're rate-limited on WebSocket, REST also gets rate-limited",
docs/venues/lighter.md). The market data hub already paces ITS subscribe / unsubscribe calls
(``app/engine/market_data/control.py``), but the adapter also sends messages of its own: the
re-subscribes after every reconnect (up to 152 at once with the hub's 50-per-channel caps),
book resyncs (an unsubscribe and a subscribe each) and the pong answering a server ping. One
``MessagePacer`` per connection counts every one of them in a sliding window.

    pacer = MessagePacer(150, monotonic=transport.monotonic)
    if await pacer.acquire(lambda: channel_still_wanted):
        await link.send_json(...)        # counted; sent
    pacer.try_acquire(2)                 # take two slots only if both are free NOW (never waits)
    pacer.reset()                        # a new connection starts with an empty window

``acquire`` waits until a send fits, and gives up (taking nothing) when ``still_needed()`` is
false by the time it would go: a subscribe queued for a stream that was dropped meanwhile is
never sent.
"""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import Awaitable, Callable


class MessagePacer:
    """At most ``limit_per_window`` messages in any sliding ``window_s`` seconds.

    ``monotonic`` is the clock the window is measured on (the adapter's transport clock, so
    tests can move it by hand). While waiting, ``acquire`` re-checks at least every ``poll_s``
    seconds of real time: a test that moves a frozen clock forward sees the wait end promptly,
    and ``still_needed`` is re-read while a message waits.
    """

    def __init__(
        self,
        limit_per_window: int,
        window_s: float = 60.0,
        *,
        monotonic: Callable[[], float],
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        poll_s: float = 0.25,
    ) -> None:
        if isinstance(limit_per_window, bool) or not isinstance(limit_per_window, int):
            raise TypeError("limit_per_window must be a whole number")
        if limit_per_window < 1:
            raise ValueError("limit_per_window must be at least 1")
        if not window_s > 0:
            raise ValueError("window_s must be positive")
        if not poll_s > 0:
            raise ValueError("poll_s must be positive")
        self.limit = limit_per_window
        self.window_s = float(window_s)
        self.poll_s = float(poll_s)
        self._monotonic = monotonic
        self._sleep = sleep
        self._sent: deque[float] = deque()  # monotonic times of the messages in the window
        self.waits = 0  # how many times a message had to wait for the window (System Monitoring)

    def _expire(self) -> None:
        cutoff = self._monotonic() - self.window_s
        while self._sent and self._sent[0] <= cutoff:
            self._sent.popleft()

    def sent_in_window(self) -> int:
        """How many messages the current window holds."""
        self._expire()
        return len(self._sent)

    def retry_after_s(self) -> float:
        """Seconds until the oldest message leaves the window (0 when there is room)."""
        self._expire()
        if len(self._sent) < self.limit or not self._sent:
            return 0.0
        return max(0.0, self._sent[0] + self.window_s - self._monotonic())

    def reset(self) -> None:
        """A new connection starts with an empty window (the venue counts per connection)."""
        self._sent.clear()

    def try_acquire(self, count: int = 1) -> bool:
        """Take ``count`` slots at once if they are all free right now; never waits.

        Used where waiting is not allowed (inside the socket's reader: a reader that waits
        stops reading, and the link would think the socket died)."""
        if count < 1:
            raise ValueError("count must be at least 1")
        self._expire()
        if len(self._sent) + count > self.limit:
            return False
        now = self._monotonic()
        self._sent.extend([now] * count)
        return True

    async def wait_for_room(self, still_needed: Callable[[], bool] = lambda: True) -> bool:
        """Wait until at least one slot is free, WITHOUT taking it; False as soon as
        ``still_needed()`` is false. For callers that must decide under their own lock: wait
        here first (holding no lock), then take the lock and ``try_acquire``."""
        waited = False
        while True:
            if not still_needed():
                return False
            if self.sent_in_window() < self.limit:
                return True
            if not waited:
                waited = True
                self.waits += 1
            await self._sleep(min(max(self.retry_after_s(), 0.001), self.poll_s))

    async def acquire(self, still_needed: Callable[[], bool] = lambda: True) -> bool:
        """Wait until one more message fits the window, count it and return True.

        Returns False, and takes nothing, as soon as ``still_needed()`` is false (checked
        before taking the slot): the caller then sends nothing."""
        waited = False
        while True:
            if not still_needed():
                return False
            self._expire()
            if len(self._sent) < self.limit:
                self._sent.append(self._monotonic())
                return True
            if not waited:
                waited = True
                self.waits += 1
            wait = self.retry_after_s()
            # Never sleep the whole wait in one go: the clock may be moved (tests) and the
            # message may stop being needed meanwhile.
            await self._sleep(min(max(wait, 0.001), self.poll_s))

    def retry_after_whole_s(self) -> int:
        """``retry_after_s`` rounded up to whole seconds (for messages), at least 1."""
        return max(1, math.ceil(self.retry_after_s()))
