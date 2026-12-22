"""One supervised WebSocket ("link") with its own health (D-058, Phase 2 contract §7.4-7.5).

A link keeps one venue socket alive and tells the truth about it:

- **Heard.** Every received frame of any kind (data, pongs, errors, a non-JSON greeting)
  updates ``health.last_heard_at``.
- **Pings.** A ping goes out every ``ping_interval_s`` (2.5 s), whatever else is flowing: the
  venue's app ping text when it has one, otherwise a protocol ping frame. So a healthy link is
  never silent for 5 s, even on a quiet market, and the UI's single 5 s "stale" rule works.
- **Latency.** ``health.latency_ms`` is the round trip of the latest answered ping on the
  monotonic clock: no clock synchronisation with the venue needed. App pongs carry no id, so
  they are matched to pings first-in, first-out (a ping unanswered for a whole interval counts
  as lost, so one lost pong cannot shift every later measurement).
- **Dead.** No frame for ``dead_after_s`` (10 s): ``connected`` turns False AT ONCE, the socket
  is closed, and the link reconnects with ``Backoff`` (0.5 s doubling to 30 s, jitter) and
  ``AttemptLimiter`` (at most 10 attempts a minute), adding 1 to ``reconnects``. The backoff
  resets only after a connection stayed up for 60 s.
- **Connected** becomes True only after the socket opened AND ``on_open`` returned (that is
  where the adapter re-sends every subscription, after every reconnect).
- **Bad frames** (not JSON, broken UTF-8) are counted in ``bad_frames`` and skipped, never fatal.
- Handlers run in the link's reader task, in arrival order. A handler that raises is counted in
  ``handler_errors`` and logged (throttled); the link keeps reading.

Usage inside an adapter::

    self._link = WsLink(name="ws", url=WS_URL, venue_id=self.venue_id, transport=self.transport,
                        on_message=self._on_message, on_open=self._resubscribe_all,
                        app_ping='{"method":"ping"}',
                        is_pong=lambda msg: isinstance(msg, dict) and msg.get("channel") == "pong")
    self.register_link(self._link.health)
    await self._link.start()          # returns at once; the link connects in the background
    await self._link.send_json({...}) # VenueUnavailable while no socket is open
    await self._link.stop()           # in close(): cancels, closes, connected=False
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.domain.enums import VenueId
from app.venues.common.backoff import AttemptLimiter, Backoff
from app.venues.common.jsonparse import loads
from app.venues.common.logthrottle import ThrottledLog
from app.venues.common.transport import Transport, WsClosed, WsConnection
from app.venues.errors import VenueDataError, VenueUnavailable, short_text

logger = logging.getLogger(__name__)

BACKOFF_RESET_AFTER_S = 60.0  # a connection must stay up this long before backoff resets
# Never wait longer than this for a socket to close. The library itself gives up after
# SOCKET_CLOSE_TIMEOUT_S (transport.py, 1 s) and aborts the connection; this outer guard only
# catches a close that hangs anyway. Both stay well under the 2 s an adapter's close() may
# take (contract 7.1 rule 9): Binance never answers the close frame, so every Binance socket
# close runs into the library timeout (measured 2.0 s with the old 2 s value, D-068).
CLOSE_TIMEOUT_S = 1.5


@dataclass
class LinkHealth:
    """The health of one link, updated by the link itself (read by ``VenueAdapter.health``)."""

    name: str  # "ws", "futures-public", "futures-market", "spot"
    connected: bool = False
    last_heard_at: datetime | None = None
    latency_ms: int | None = None  # round trip of the latest answered ping, whole ms
    reconnects: int = 0
    last_error: str | None = None  # short, secret-free


def clean_latency_ms(latency_ms: object) -> int | None:
    """A latency as whole milliseconds, at least 0; None when it is not a finite number.

    Shared by ``VenueAdapter.mark_heard`` and the links (a bool is not a latency; clock skew
    can make a difference slightly negative; ms differences are usually floats)."""
    if (
        latency_ms is None
        or isinstance(latency_ms, bool)
        or not isinstance(latency_ms, int | float)
        or not math.isfinite(latency_ms)
    ):
        return None
    return max(0, round(latency_ms))


def describe_error(exc: BaseException) -> str:
    """A short, one-line description of an exception (type and first 200 characters)."""
    text = str(exc)
    return short_text(f"{type(exc).__name__}: {text}" if text else type(exc).__name__)


MessageHandler = Callable[[Any, datetime], Awaitable[None]]  # (parsed JSON, receive time)


class WsLink:
    def __init__(
        self,
        *,
        name: str,
        url: str,
        venue_id: VenueId,
        transport: Transport,
        on_message: MessageHandler,
        on_open: Callable[[], Awaitable[None]],
        app_ping: str | None = None,
        is_pong: Callable[[Any], bool] = lambda msg: False,
        ping_interval_s: float = 2.5,
        dead_after_s: float = 10.0,
        on_text: Callable[[str], Awaitable[None]] | None = None,
        backoff: Backoff | None = None,
    ) -> None:
        if ping_interval_s <= 0 or dead_after_s <= ping_interval_s:
            raise ValueError("need 0 < ping_interval_s < dead_after_s")
        self.name = name
        self.url = url
        self.venue_id = VenueId(venue_id)
        self.health = LinkHealth(name=name)
        self.bad_frames = 0  # frames that were not JSON (and had no on_text) or not UTF-8
        self.handler_errors = 0  # handler calls that raised
        self._transport = transport
        self._on_message = on_message
        self._on_open = on_open
        self._on_text = on_text
        self._app_ping = app_ping
        self._is_pong = is_pong
        self._ping_interval_s = ping_interval_s
        self._dead_after_s = dead_after_s
        self._monotonic = transport.monotonic
        # Tests pass a faster Backoff; production uses 0.5 s doubling to 30 s with jitter.
        self._backoff = backoff if backoff is not None else Backoff(random=transport.random)
        self._limiter = AttemptLimiter(monotonic=transport.monotonic)
        self._log = ThrottledLog(logger)
        self._supervisor: asyncio.Task[None] | None = None
        self._stop_requested = False
        self._conn: WsConnection | None = None
        self._end: asyncio.Event | None = None  # set => end the current connection
        self._send_lock: asyncio.Lock | None = None
        self._pending_pings: deque[float] = deque()  # send times of unanswered app pings
        self._ping_tasks: set[asyncio.Task[None]] = set()  # protocol pings awaiting a pong
        self._last_frame_mono = 0.0

    @property
    def label(self) -> str:
        return f"{self.venue_id.value} {self.name}"

    # --- public API ----------------------------------------------------------------------

    async def start(self) -> None:
        """Spawn the supervisor task and return at once (no-op if already running)."""
        if self._supervisor is not None and not self._supervisor.done():
            return
        self._stop_requested = False
        self._send_lock = asyncio.Lock()
        self._supervisor = asyncio.create_task(self._supervise(), name=f"link:{self.label}")

    async def stop(self) -> None:
        """Cancel the supervisor, close the socket, report not connected. Idempotent."""
        self._stop_requested = True
        task, self._supervisor = self._supervisor, None
        if task is not None and not task.done():
            task.cancel()
            # Bounded: the supervisor closes its socket (CLOSE_TIMEOUT_S) while unwinding.
            await asyncio.wait({task}, timeout=CLOSE_TIMEOUT_S + 0.5)
        conn, self._conn = self._conn, None
        if conn is not None:
            await _close_quietly(conn)
        self.health.connected = False

    async def send_json(self, obj: Any) -> None:
        """Send ``obj`` as compact JSON. Raises VenueUnavailable when no socket is open.

        Allowed inside ``on_open`` (the socket is open, ``connected`` is not True yet)."""
        conn = self._conn
        if conn is None:
            raise VenueUnavailable(f"{self.name} link is not connected", venue=self.venue_id)
        await self._send_text(conn, json.dumps(obj, separators=(",", ":")))

    async def reconnect(self, reason: str) -> None:
        """Drop the current connection now (the venue asked us to, or a stream broke); the
        supervisor reconnects with backoff. Safe to call from inside a message handler."""
        self.health.connected = False
        self.health.last_error = short_text(reason)
        if self._end is not None:
            self._end.set()

    # --- supervisor ----------------------------------------------------------------------

    async def _supervise(self) -> None:
        connector = self._transport.connector()
        while not self._stop_requested:
            await self._limiter.acquire()
            try:
                conn = await connector(self.url)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._note_error(f"connect failed: {describe_error(exc)}")
                await asyncio.sleep(self._backoff.next_delay())
                continue
            opened_at = self._monotonic()
            try:
                await self._run(conn)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._note_error(describe_error(exc))
            finally:
                self.health.connected = False
                self._conn = None
                self._end = None
                for task in self._ping_tasks:
                    task.cancel()
                self._ping_tasks.clear()
                await _close_quietly(conn)
            if self._stop_requested:
                return
            if self._monotonic() - opened_at >= BACKOFF_RESET_AFTER_S:
                self._backoff.reset()
            self.health.reconnects += 1
            await asyncio.sleep(self._backoff.next_delay())

    async def _run(self, conn: WsConnection) -> None:
        """One connection's lifetime: read, open, keep alive; returns when it should end."""
        self._conn = conn
        end = self._end = asyncio.Event()
        self._pending_pings.clear()
        self._last_frame_mono = self._monotonic()  # the dead timer starts at the open
        reader = asyncio.create_task(self._read(conn), name=f"link-read:{self.label}")
        tasks: set[asyncio.Task[Any]] = {reader}
        try:
            # The reader runs during on_open, so answers to the subscriptions are handled.
            await self._on_open()
            if reader.done() or end.is_set():
                return  # the socket closed (or a handler asked to reconnect) during on_open
            self.health.connected = True
            logger.info("%s link connected", self.label)
            tasks.add(asyncio.create_task(self._keep_alive(conn), name=f"link-ping:{self.label}"))
            tasks.add(asyncio.create_task(end.wait()))
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if reader in done and not reader.cancelled() and reader.exception() is None:
                # The venue closed the socket and the reader already noted why. A ping that
                # failed in the same instant is a symptom of that close; raising it would
                # overwrite the real reason (seen on Python 3.12, where both finish together).
                return
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    raise task.exception()  # type: ignore[misc]
        finally:
            self.health.connected = False
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- reading -------------------------------------------------------------------------

    async def _read(self, conn: WsConnection) -> None:
        while True:
            try:
                raw = await conn.recv()
            except WsClosed as exc:
                self._note_error(f"closed by the venue: {exc}")
                return
            received_at = self._heard()
            if isinstance(raw, bytes | bytearray):
                try:
                    text = bytes(raw).decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    self.bad_frames += 1
                    continue
            else:
                text = raw
            try:
                message = loads(text, venue=self.venue_id)
            except VenueDataError:
                if self._on_text is not None:
                    await self._call(self._on_text, text)
                else:
                    self.bad_frames += 1
                continue
            if self._safe_is_pong(message):
                self._record_app_pong()
                continue
            await self._call(self._on_message, message, received_at)

    def _safe_is_pong(self, message: Any) -> bool:
        try:
            return bool(self._is_pong(message))
        except Exception:
            return False  # a pong test that trips over an unexpected shape means "not a pong"

    async def _call(self, handler: Callable[..., Awaitable[None]], *args: Any) -> None:
        try:
            await handler(*args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.handler_errors += 1
            self._log.warning(
                f"handler:{self.label}:{type(exc).__name__}",
                "%s link: a message handler failed (%s)",
                self.label,
                describe_error(exc),
            )

    def _heard(self) -> datetime:
        received_at = self._transport.clock()
        self.health.last_heard_at = received_at
        self._last_frame_mono = self._monotonic()
        return received_at

    # --- pings ---------------------------------------------------------------------------

    async def _keep_alive(self, conn: WsConnection) -> None:
        next_ping = self._monotonic()  # the first ping goes out at once: early latency
        while True:
            now = self._monotonic()
            silent = now - self._last_frame_mono
            if silent >= self._dead_after_s:
                # Not connected AT ONCE (the UI must not show a dead socket as healthy), then
                # returning ends this connection; the supervisor closes it and reconnects.
                self.health.connected = False
                self._note_error(f"no frame for {silent:.1f} s: link presumed dead")
                return
            if now >= next_ping:
                await self._send_ping(conn)
                next_ping = now + self._ping_interval_s
            dead_at = self._last_frame_mono + self._dead_after_s
            await asyncio.sleep(max(0.0, min(next_ping, dead_at) - self._monotonic()))

    async def _send_ping(self, conn: WsConnection) -> None:
        if self._app_ping is None:
            task = asyncio.create_task(self._protocol_ping(conn))
            self._ping_tasks.add(task)
            task.add_done_callback(self._ping_tasks.discard)
            return
        now = self._monotonic()
        # A ping still unanswered after a whole interval is taken as lost; without this, one
        # lost pong would make every later pong match the wrong (older) ping.
        while self._pending_pings and now - self._pending_pings[0] >= self._ping_interval_s:
            self._pending_pings.popleft()
        self._pending_pings.append(now)
        await self._send_text(conn, self._app_ping)

    async def _protocol_ping(self, conn: WsConnection) -> None:
        with contextlib.suppress(Exception):  # the connection is closing; the reader notices
            round_trip_s = await conn.ping()
            self._heard()  # the pong is a frame too
            self.health.latency_ms = clean_latency_ms(round_trip_s * 1000)

    def _record_app_pong(self) -> None:
        if self._pending_pings:
            sent = self._pending_pings.popleft()
            self.health.latency_ms = clean_latency_ms((self._monotonic() - sent) * 1000)

    # --- helpers -------------------------------------------------------------------------

    async def _send_text(self, conn: WsConnection, text: str) -> None:
        lock = self._send_lock if self._send_lock is not None else asyncio.Lock()
        async with lock:  # pings, subscriptions and venue pongs may be sent concurrently
            try:
                await conn.send(text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise VenueUnavailable(
                    f"{self.name} link send failed ({type(exc).__name__})", venue=self.venue_id
                ) from None

    def _note_error(self, text: str) -> None:
        self.health.last_error = short_text(text)
        self._log.warning(f"link:{self.label}", "%s link: %s", self.label, self.health.last_error)


async def _close_quietly(conn: WsConnection) -> None:
    with contextlib.suppress(Exception):  # includes the TimeoutError of wait_for
        await asyncio.wait_for(conn.close(), CLOSE_TIMEOUT_S)
