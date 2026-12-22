"""The network, as one injectable object (Phase 2 contract §7.3).

Every adapter takes a ``Transport`` and builds its REST clients and WebSocket links from it:

- in production every field keeps its default: the real network, the real clocks;
- in tests, ``http`` is an ``httpx2.MockTransport`` that answers from recorded responses and
  ``ws_connect`` a fake that replays recorded frames (``tests/market_fakes.py``), so the real
  adapter code runs without touching the network.

``WsConnection`` is the small slice of a WebSocket the links use. ``websockets_connector()``
adapts the ``websockets`` library to it; the fakes implement the same four methods.
"""

from __future__ import annotations

import random as _random
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

import httpx2
import websockets
from websockets.asyncio.client import ClientConnection, connect

from app import __version__
from app.core.clock import Clock, utc_now

USER_AGENT = f"terminal-engine/{__version__}"
# How long the websockets library waits for the venue's answer to our close frame before it
# aborts the TCP connection. Binance never answers (every close took exactly this long), so
# it must leave room inside an adapter's 2 s close() budget (D-068; the contract said 2).
SOCKET_CLOSE_TIMEOUT_S = 1.0


class WsClosed(Exception):
    """The WebSocket is closed (by either side). ``code``/``reason`` from the close frame."""

    def __init__(self, code: int | None = None, reason: str = "") -> None:
        super().__init__(f"WebSocket closed (code {code}){': ' + reason if reason else ''}")
        self.code = code
        self.reason = reason


class WsConnection(Protocol):
    async def send(self, text: str) -> None: ...

    async def recv(self) -> str | bytes:
        """The next frame. Raises ``WsClosed`` when the socket closes."""
        ...

    async def ping(self) -> float:
        """Send a protocol ping; return the round trip in seconds once the pong arrives."""
        ...

    async def close(self) -> None: ...


WsConnector = Callable[[str], Awaitable[WsConnection]]  # url -> an open connection


def _default_ws_connect() -> WsConnector:
    return websockets_connector()


@dataclass(frozen=True)
class Transport:
    """Everything an adapter needs from the outside world. Defaults = the real thing."""

    http: httpx2.AsyncBaseTransport | None = None  # None = the real network
    ws_connect: WsConnector | None = None  # None = websockets_connector()
    clock: Clock = utc_now  # aware UTC "now" (receive times)
    monotonic: Callable[[], float] = time.monotonic  # durations: latency, budgets, timeouts
    random: Callable[[], float] = _random.random  # backoff jitter

    def connector(self) -> WsConnector:
        return self.ws_connect if self.ws_connect is not None else _default_ws_connect()


class _WebsocketsConnection:
    """``websockets``' client connection behind the small ``WsConnection`` interface."""

    def __init__(self, conn: ClientConnection) -> None:
        self._conn = conn

    async def send(self, text: str) -> None:
        try:
            await self._conn.send(text)
        except websockets.ConnectionClosed as exc:
            raise _closed(exc) from None

    async def recv(self) -> str | bytes:
        try:
            return await self._conn.recv()
        except websockets.ConnectionClosed as exc:
            raise _closed(exc) from None

    async def ping(self) -> float:
        try:
            pong_waiter = await self._conn.ping()
            return float(await pong_waiter)  # websockets measures the round trip itself
        except websockets.ConnectionClosed as exc:
            raise _closed(exc) from None

    async def close(self) -> None:
        await self._conn.close()


def _closed(exc: websockets.ConnectionClosed) -> WsClosed:
    frame = exc.rcvd or exc.sent
    return WsClosed(frame.code if frame else None, frame.reason if frame else "")


def _tls_context() -> ssl.SSLContext:
    # The same trust store the REST client (httpx2) uses: the operating system's, through
    # truststore. One place to fix if a venue's certificate ever fails on the VPS.
    return httpx2.create_ssl_context()


def websockets_connector(*, open_timeout_s: float = 10.0, max_size: int = 2**24) -> WsConnector:
    """A ``WsConnector`` on top of the ``websockets`` library.

    ``ping_interval=None``: the link sends its own pings every 2.5 s and measures latency
    from them (D-058); the library still answers the server's pings. ``max_size`` allows
    16 MiB frames (a full Lighter order book snapshot is large).
    """

    async def _connect(url: str) -> WsConnection:
        # websockets refuses an ``ssl`` argument for a plain ws:// URL, so pass it only for wss.
        tls = {"ssl": _tls_context()} if url.startswith("wss://") else {}
        conn = await connect(
            url,
            open_timeout=open_timeout_s,
            ping_interval=None,
            ping_timeout=None,
            close_timeout=SOCKET_CLOSE_TIMEOUT_S,
            max_size=max_size,
            compression="deflate",
            user_agent_header=USER_AGENT,
            **tls,
        )
        return _WebsocketsConnection(conn)

    return _connect
