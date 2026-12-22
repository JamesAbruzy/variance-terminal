"""The streams one Binance link should carry, kept in step with the venue.

Binance adds and removes streams on an open combined-stream socket with
``{"method": "SUBSCRIBE" | "UNSUBSCRIBE", "params": [...], "id": n}`` and answers
``{"result": null, "id": n}``. Two limits shape this module:

- at most 5 incoming messages a second per spot connection (10 on futures), pings and pongs
  included; going over disconnects, and repeated disconnects can ban the IP. So control
  messages keep a minimum gap, and subscriptions made together are sent as ONE message;
- after a reconnect the new socket carries nothing, so EVERY wanted stream is sent again.

The design is "desired state": callers only say which streams they want (``add`` /
``remove``); ``sync`` sends the difference between that and what this connection was told,
so a subscribe followed quickly by an unsubscribe sends nothing at all, and nothing is ever
sent twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from app.venues.binance.constants import (
    CONTROL_MIN_GAP_S,
    SUBSCRIBE_CHUNK,
    SUBSCRIBE_COALESCE_S,
)
from app.venues.errors import VenueUnavailable

logger = logging.getLogger(__name__)

StreamHandler = Callable[[Any, datetime], Awaitable[None]]  # (event data, receive time)
Sender = Callable[[Any], Awaitable[None]]  # WsLink.send_json of the current connection


class StreamSet:
    def __init__(
        self,
        name: str,
        *,
        min_gap_s: float = CONTROL_MIN_GAP_S,
        chunk: int = SUBSCRIBE_CHUNK,
        coalesce_s: float = SUBSCRIBE_COALESCE_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name  # the link name, for logs
        self.min_gap_s = min_gap_s
        self.chunk = chunk
        self.coalesce_s = coalesce_s
        self._monotonic = monotonic
        self._wanted: dict[str, StreamHandler] = {}  # stream name -> handler, in add order
        self._sent: set[str] = set()  # what THIS connection was told to carry
        self._send: Sender | None = None
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._last_send = float("-inf")
        self._next_id = 1
        self._requests: dict[int, tuple[str, tuple[str, ...]]] = {}  # id -> (method, params)
        self._task: asyncio.Task[None] | None = None

    # --- what the adapter wants ------------------------------------------------------------

    @property
    def wanted(self) -> tuple[str, ...]:
        return tuple(self._wanted)

    def handler(self, stream: str) -> StreamHandler | None:
        return self._wanted.get(stream)

    def add(self, stream: str, handler: StreamHandler) -> None:
        """Want ``stream`` (a second add replaces its handler). Sent by the background sync."""
        self._wanted[stream] = handler
        self._wake.set()

    def remove(self, stream: str) -> None:
        self._wanted.pop(stream, None)
        self._wake.set()

    # --- connection lifecycle --------------------------------------------------------------

    def attach(self, send: Sender) -> None:
        """Use ``send`` (the current link's send_json) for control messages."""
        self._send = send

    async def resend_all(self) -> None:
        """A new connection carries nothing: send every wanted stream (call from on_open)."""
        async with self._lock:
            self._sent.clear()
            self._requests.clear()
            await self._sync_locked()

    async def sync(self) -> None:
        async with self._lock:
            await self._sync_locked()

    def start(self) -> None:
        """Run the background sync (coalesces add/remove calls into few messages)."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"binance-streams:{self.name}")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._sent.clear()

    # --- acknowledgements --------------------------------------------------------------------

    def on_ack(self, request_id: object) -> None:
        if isinstance(request_id, int):
            self._requests.pop(request_id, None)

    def describe(self, request_id: object) -> str:
        """What a refused request asked for, for the log ("SUBSCRIBE solusdt@aggTrade")."""
        found = self._requests.pop(request_id, None) if isinstance(request_id, int) else None
        if found is None:
            return f"request {request_id!r}"
        method, params = found
        shown = ", ".join(params[:5]) + (" ..." if len(params) > 5 else "")
        return f"{method} {shown}"

    # --- sending -------------------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            await asyncio.sleep(self.coalesce_s)  # let a burst of add() calls gather
            self._wake.clear()
            try:
                await self.sync()
            except VenueUnavailable:
                pass  # not connected right now: on_open sends everything on the next socket
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Binance %s link: stream sync failed", self.name)

    async def _sync_locked(self) -> None:
        wanted = set(self._wanted)
        drop = sorted(self._sent - wanted)
        add = [stream for stream in self._wanted if stream not in self._sent]
        for i in range(0, len(drop), self.chunk):
            part = drop[i : i + self.chunk]
            await self._send_control("UNSUBSCRIBE", part)
            self._sent.difference_update(part)
        for i in range(0, len(add), self.chunk):
            part = add[i : i + self.chunk]
            await self._send_control("SUBSCRIBE", part)
            self._sent.update(part)

    async def _send_control(self, method: str, params: list[str]) -> None:
        if self._send is None:
            raise VenueUnavailable(f"{self.name} link is not connected")
        wait = self._last_send + self.min_gap_s - self._monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        request_id = self._next_id
        self._next_id += 1
        if len(self._requests) > 1000:  # unanswered requests must not pile up forever
            self._requests.clear()
        self._requests[request_id] = (method, tuple(params))
        self._last_send = self._monotonic()
        await self._send({"method": method, "params": params, "id": request_id})
