"""GET /ws: the live feed (heartbeats since Phase 1, market data streams since Phase 2).

Handshake: accept FIRST, then validate, then close with a meaningful code. If we refused
before accepting, the browser would only ever see code 1006 and could not tell
"please sign in again" (4401) from "the network blipped" (reconnect).

    4403  Origin missing or not allowed   -> client must not reconnect
    4401  not signed in / session ended   -> client must not reconnect; go to /login
    1011  server error (e.g. the database is down) -> client retries with backoff

After a successful handshake the server sends ``hello``, a heartbeat right away (seq 1), then
one heartbeat per interval. Phase 4 (D-124): the heartbeat carries the engine's counters, and
a ``grids_runtime`` message (every grid's summary) follows ``hello`` and is sent again, at most
once per heartbeat interval, whenever a grid's summary changed. The client may send (Phase 2
contract §11):

    {"type": "ping", "id": "..."}                                   -> pong
    {"type": "subscribe", "id": "s1", "channel": "book", "venue": "binance",
     "symbol": "SOL-USDC-PERP", "depth": 20}                        -> subscribed, then data
    {"type": "unsubscribe", "id": "s2", "channel": ..., ...}        -> unsubscribed

Anything else gets an ``error`` message (with the request's ``id``, or null when none could be
read) and the connection stays open. Each connection is one consumer ("sink") of the market
data hub: its subscriptions die with it, and the browser re-sends all of them after every
``hello``. Data goes through the connection's ``Outbox`` (newest state wins for a slow tab),
drained by a sender task that shares the send lock with the heartbeat. Client messages are
limited to 20 a second, with bursts of 60.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, WebSocket
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app import __version__
from app.api.grids import runtime_summaries, summary_of
from app.api.schemas import (
    DEFAULT_BOOK_DEPTH,
    WsClientMessage,
    WsError,
    WsGridRuntimeEntry,
    WsGridsRuntime,
    WsHeartbeat,
    WsHeartbeatEngine,
    WsHello,
    WsPing,
    WsPong,
    WsSubscribe,
    WsSubscribed,
    WsUnsubscribed,
)
from app.auth.origin import origin_allowed
from app.auth.sessions import get_valid_session
from app.core.errors import is_database_error
from app.engine.market_data.errors import (
    MarketDataDisabled,
    TooManySubscriptions,
    UnknownMarket,
    VenueNotAvailable,
)
from app.engine.market_data.hub import MarketDataHub
from app.engine.market_data.streams import Outbox, StreamKey
from app.engine.state import EngineState
from app.venues.base import main_account_adapters

logger = logging.getLogger(__name__)

router = APIRouter()

CLOSE_NOT_AUTHENTICATED = 4401
CLOSE_ORIGIN_NOT_ALLOWED = 4403
CLOSE_SERVER_ERROR = 1011

BAD_MESSAGE_TEXT = (
    "Expected a ping, subscribe or unsubscribe message (docs/ARCHITECTURE.md, "
    "Phase 2 contract §11)."
)
RATE_LIMITED_TEXT = "Too many messages: at most 20 per second."
CLIENT_MESSAGES_PER_S = 20.0
CLIENT_MESSAGE_BURST = 60

_CLIENT_MESSAGE = TypeAdapter(WsClientMessage)


def _is_db_failure(exc: BaseException) -> bool:
    """A database error of any kind. Logged by type name only: database error texts can
    repeat the query's values (here: session token hashes) and connection details."""
    return isinstance(exc, SQLAlchemyError) or is_database_error(exc)


def _readable_id(data: Any) -> str | None:
    """The message's id when it is a usable one (a string of 1-64 characters), else None."""
    if isinstance(data, dict):
        value = data.get("id")
        if isinstance(value, str) and 1 <= len(value) <= 64:
            return value
    return None


class TokenBucket:
    """``rate`` messages a second on average, bursts of up to ``burst``."""

    def __init__(
        self,
        rate: float = CLIENT_MESSAGES_PER_S,
        burst: int = CLIENT_MESSAGE_BURST,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rate = rate
        self.burst = burst
        self._monotonic = monotonic
        self._tokens = float(burst)
        self._at = monotonic()

    def take(self) -> bool:
        now = self._monotonic()
        self._tokens = min(self.burst, self._tokens + (now - self._at) * self.rate)
        self._at = now
        if self._tokens >= 1:
            self._tokens -= 1
            return True
        return False


class _Connection:
    """One open, authenticated socket, and the market data hub's sink for it. Sends are
    serialised with a lock because the heartbeat task and the sender task both write."""

    def __init__(self, websocket: WebSocket, token: str, expires_at: datetime) -> None:
        self.ws = websocket
        self.token = token  # kept in memory only, to re-check the session
        self.expires_at = expires_at
        self._send_lock = asyncio.Lock()
        state = websocket.app.state
        self.state = state
        self.idle = timedelta(minutes=state.settings.session_idle_minutes)
        self.interval_s: float = state.ws_heartbeat_interval_s
        self.recheck_s: float = state.ws_session_recheck_s
        self.hub: MarketDataHub = state.market_data
        self.outbox = Outbox()
        self.bucket = TokenBucket()
        # The request id of each subscription, so an error the hub reports later (the venue
        # refused the stream) carries the id the browser used.
        self.sub_ids: dict[StreamKey, str] = {}
        # The last grids_runtime sent (its JSON without server_time), to send only changes.
        self.last_grids_runtime: str | None = None

    # --- HubSink ---

    def push(self, key: StreamKey, message: BaseModel) -> None:
        """Called by the hub; never blocks (the outbox coalesces)."""
        if isinstance(message, WsError):
            message = message.model_copy(update={"id": self.sub_ids.pop(key, None)})
        self.outbox.push(key, message)

    # --- sending ---

    async def send(self, message: BaseModel) -> None:
        async with self._send_lock:
            # After a close (e.g. the session ended) the other loops may still try to send;
            # silently drop that message instead of raising.
            if self.ws.application_state == WebSocketState.CONNECTED:
                try:
                    await self.ws.send_text(message.model_dump_json())
                except RuntimeError as exc:
                    # uvicorn can close the socket by itself (its keepalive ping timed out, or
                    # a frame did not parse) before the app has read the disconnect. Its next
                    # send then raises RuntimeError("... after sending 'websocket.close'")
                    # instead of a disconnect. The client is gone, which is not a server
                    # error: end the feed like any other disconnect (seen in the Phase 3
                    # integration run, where it logged "WebSocket feed failed" with a
                    # traceback).
                    raise WebSocketDisconnect(code=1006) from exc

    async def close(self, code: int, reason: str) -> None:
        async with self._send_lock:
            if self.ws.application_state == WebSocketState.CONNECTED:
                await self.ws.close(code=code, reason=reason)

    async def sender_loop(self) -> None:
        """Send replies and market data from the outbox (replies first)."""
        while True:
            message = await self.outbox.get()
            await self.send(message)

    # --- session ---

    async def session_still_valid(self) -> bool:
        """Re-read the session from the database (does NOT refresh its idle timer)."""
        async with self.state.sessionmaker() as db:
            row = await get_valid_session(
                db,
                self.token,
                now=self.state.clock(),
                idle=self.idle,
                touch=False,
                pw_fingerprint=self.state.pw_fingerprint,
            )
            await db.commit()  # persists the deletion if the row turned out to be expired
        return row is not None

    def heartbeat(self, seq: int) -> WsHeartbeat:
        engine_state: EngineState = self.state.engine_state
        return WsHeartbeat(
            seq=seq,
            server_time=self.state.clock(),
            engine=WsHeartbeatEngine(
                armed=engine_state.armed,
                trading_mode=engine_state.trading_mode,
                last_loop_at=engine_state.last_loop_at,
                last_venue_read_at=engine_state.last_venue_read_at,
                arm_state=engine_state.arm_state.value,
                kill_state=engine_state.kill_state.value,
                lease_held=engine_state.lease_held,
                lease_lost=engine_state.lease_lost,
                kill_allowed=engine_state.kill_allowed,
                open_orders=engine_state.open_orders,
                grids_running=engine_state.grids_running,
                grids_total=engine_state.grids_total,
                parked_exits=engine_state.parked_exits,
                rate_budget_remaining=engine_state.rate_budget_remaining,
                auto_resume=engine_state.auto_resume,
            ),
            venues=[adapter.health() for adapter in main_account_adapters(self.state.adapters)],
        )

    def grids_runtime(self) -> WsGridsRuntime:
        """Every saved grid (by id) with its runtime summary (the engine loop keeps the list of
        grids, refreshed at once by a switch ON/OFF; the runner the summaries).

        ``status`` is the runner's live one when it reports the grid (the stored column lags
        until its next tick), the stored one otherwise: the same rule as ``GridOut.status``,
        so an entry never contradicts its own ``runtime.status`` or the REST answer."""
        rows = getattr(getattr(self.state, "engine_loop", None), "grid_rows", [])
        summaries = runtime_summaries(getattr(self.state, "supervisor", None))
        grids: list[WsGridRuntimeEntry] = []
        for row in rows:
            runtime = summary_of(summaries, row.id, row.status)
            grids.append(
                WsGridRuntimeEntry(
                    id=row.id, enabled=row.enabled, status=runtime.status, runtime=runtime
                )
            )
        return WsGridsRuntime(server_time=self.state.clock(), grids=grids)

    async def send_grids_runtime_if_changed(self) -> None:
        """Send ``grids_runtime`` when it differs from the last one sent (``server_time``
        aside). Called once per heartbeat, so at most once an interval."""
        message = self.grids_runtime()
        fingerprint = message.model_dump_json(exclude={"server_time"})
        if fingerprint == self.last_grids_runtime:
            return
        self.last_grids_runtime = fingerprint
        await self.send(message)

    async def heartbeat_loop(self) -> None:
        """Send heartbeats until the session ends (then close with 4401)."""
        seq = 0
        next_recheck = time.monotonic() + self.recheck_s
        while True:
            # The absolute expiry is cheap to check in memory on every beat; the database is
            # consulted every ``recheck_s`` to notice logouts and idle timeouts.
            if self.state.clock() >= self.expires_at:
                await self.close(CLOSE_NOT_AUTHENTICATED, "not authenticated")
                return
            if time.monotonic() >= next_recheck:
                if not await self.session_still_valid():
                    await self.close(CLOSE_NOT_AUTHENTICATED, "not authenticated")
                    return
                next_recheck = time.monotonic() + self.recheck_s
            seq += 1
            await self.send(self.heartbeat(seq))
            await self.send_grids_runtime_if_changed()
            await asyncio.sleep(self.interval_s)

    # --- client messages ---

    async def receive_loop(self) -> None:
        """Handle client messages until the client disconnects."""
        while True:
            message = await self.ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            await self._handle_client_message(message)

    def _error(self, code: str, message: str, request_id: str | None) -> None:
        self.outbox.push_control(WsError(code=code, message=message, id=request_id))

    async def _handle_client_message(self, message: dict[str, Any]) -> None:
        text = message.get("text")
        data: Any = None
        if text is not None:
            with contextlib.suppress(ValueError, RecursionError):  # not JSON, or absurdly nested
                data = json.loads(text)
        request_id = _readable_id(data)
        if not self.bucket.take():
            self._error("rate_limited", RATE_LIMITED_TEXT, request_id)
            return
        if text is None or data is None:  # binary frame, or not JSON
            self._error("bad_message", BAD_MESSAGE_TEXT, request_id)
            return
        try:
            parsed = _CLIENT_MESSAGE.validate_python(data)
        except (ValidationError, ValueError):  # unknown type, bad id, bad symbol, extra keys
            self._error("bad_message", BAD_MESSAGE_TEXT, request_id)
            return
        if isinstance(parsed, WsPing):
            self.outbox.push_control(WsPong(id=parsed.id, server_time=self.state.clock()))
        elif isinstance(parsed, WsSubscribe):
            await self._subscribe(parsed)
        else:
            key = StreamKey(parsed.channel, parsed.venue, parsed.symbol, parsed.timeframe)
            await self.hub.unsubscribe(self, key)
            self.sub_ids.pop(key, None)
            self.outbox.push_control(
                WsUnsubscribed(
                    id=parsed.id,
                    channel=parsed.channel,
                    venue=parsed.venue,
                    symbol=parsed.symbol,
                    timeframe=parsed.timeframe,
                )
            )

    async def _subscribe(self, request: WsSubscribe) -> None:
        key = StreamKey(request.channel, request.venue, request.symbol, request.timeframe)
        previous_id = self.sub_ids.get(key)
        self.sub_ids[key] = request.id
        try:
            await self.hub.subscribe(self, key, depth=request.depth or DEFAULT_BOOK_DEPTH)
        except (MarketDataDisabled, VenueNotAvailable, UnknownMarket, TooManySubscriptions) as exc:
            if previous_id is None:
                self.sub_ids.pop(key, None)
            else:
                self.sub_ids[key] = previous_id
            code = {
                MarketDataDisabled: "market_data_disabled",
                VenueNotAvailable: "venue_unavailable",
                UnknownMarket: "unknown_market",
                TooManySubscriptions: "too_many_subscriptions",
            }[type(exc)]
            self._error(code, str(exc), request.id)
            return
        # The ack goes into the control lane, which the sender drains before the data the hub
        # just queued: "subscribed" always arrives before the subscription's first data.
        self.outbox.push_control(
            WsSubscribed(
                id=request.id,
                channel=request.channel,
                venue=request.venue,
                symbol=request.symbol,
                timeframe=request.timeframe,
            )
        )


@router.websocket("/ws")
async def feed(websocket: WebSocket) -> None:
    await websocket.accept()
    state = websocket.app.state

    if not origin_allowed(websocket.headers.get("origin"), state.settings.allowed_origins):
        await websocket.close(code=CLOSE_ORIGIN_NOT_ALLOWED, reason="origin not allowed")
        return

    token = websocket.cookies.get(state.session_cookie)  # name depends on APP_ENV
    try:
        async with state.sessionmaker() as db:
            row = await get_valid_session(
                db,
                token,
                now=state.clock(),
                idle=timedelta(minutes=state.settings.session_idle_minutes),
                touch=False,  # a WebSocket alone never keeps a session alive
                pw_fingerprint=state.pw_fingerprint,
            )
            expires_at = row.expires_at if row is not None else None
            await db.commit()
    except Exception as exc:
        # Usually the database is down or not migrated. Log ONE line with the type name only:
        # database error texts can repeat the query's values (here: the session token hash).
        # Close with a real code (1011) instead of letting the browser see a bare 1006.
        if _is_db_failure(exc):
            logger.error(
                "WebSocket handshake failed (%s): is the database running and migrated?",
                type(exc).__name__,
            )
        else:
            logger.exception("WebSocket handshake failed")
        with contextlib.suppress(Exception):
            await websocket.close(code=CLOSE_SERVER_ERROR, reason="server error")
        return
    if token is None or expires_at is None:
        await websocket.close(code=CLOSE_NOT_AUTHENTICATED, reason="not authenticated")
        return

    conn = _Connection(websocket, token, expires_at)
    tasks: set[asyncio.Task[None]] = set()
    try:
        await conn.send(
            WsHello(
                version=__version__,
                server_time=state.clock(),
                heartbeat_interval_ms=round(conn.interval_s * 1000),
            )
        )
        # Run the loops; whichever ends first (session over / client gone) ends the others.
        tasks = {
            asyncio.create_task(conn.heartbeat_loop()),
            asyncio.create_task(conn.receive_loop()),
            asyncio.create_task(conn.sender_loop()),
        }
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()  # re-raise any error from the loop that finished
    except WebSocketDisconnect:
        pass  # the client went away; nothing to clean up beyond the tasks
    except Exception as exc:
        if _is_db_failure(exc):
            logger.error("WebSocket feed: database error (%s)", type(exc).__name__)
        else:
            logger.exception("WebSocket feed failed")
        with contextlib.suppress(Exception):
            await conn.close(CLOSE_SERVER_ERROR, "server error")
    finally:
        # Every subscription of this connection ends with it (the browser re-sends them all
        # after its next hello).
        conn.hub.detach(conn)
        for task in tasks:
            task.cancel()
        # Wait for the cancelled loops to finish. asyncio.wait (not gather) on purpose: if this
        # handler is itself cancelled meanwhile (server shutdown), wait re-raises *our* cancel
        # unchanged, so the server's cancel scope recognises and absorbs it; gather would
        # re-raise a child's anonymous CancelledError instead.
        if tasks:
            await asyncio.wait(tasks)
