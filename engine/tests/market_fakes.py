"""Fakes for market data tests: no network, no sleeps you did not ask for (D-066).

Adapter builders import these; do not edit them per venue (ask ENGINE-CORE instead).

WebSocket::

    connector = FakeWsConnector()
    transport = Transport(ws_connect=connector, http=mock_http({...}))
    adapter = LighterAdapter(settings, transport=transport)
    await adapter.connect()
    ws = await connector.wait_for_connection()        # the first socket the adapter opened
    ws.answer_app_pings('{"type":"ping"}', '{"type":"pong"}')
    ws.push(fixture_text("lighter", "ws_order_book.jsonl").splitlines()[0])
    sent = ws.sent_json()                             # what the adapter sent, parsed
    ws.close_from_server(1001, "going away")          # recv() raises WsClosed after the queue

REST::

    transport = mock_http({
        "GET /api/v1/orderBookDetails": fixture_text("lighter", "orderBookDetails.json"),
        "POST /info": lambda request: httpx2.Response(200, text=...),   # dispatch on the body
        "GET /fapi/v1/depth": (418, '{"code":-1003}', {"Retry-After": "120"}),
    })
    transport.requests      # every request seen, in order

Market data hub::

    adapter = FakeMarketAdapter.for_venue(VenueId.BINANCE)(
        settings,
        markets=[perp_meta(VenueId.BINANCE, "SOL"), perp_meta(VenueId.BINANCE, "SOL", "USDC")],
    )
    await adapter.emit_book(book)                     # calls the hub's handler, like a venue
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import httpx2

from app.core.config import Settings
from app.domain.enums import AdapterStatus, MarketType, Side, Timeframe, VenueId
from app.domain.funding import funding_unit_confirmed
from app.domain.models import (
    BookLevel,
    Candle,
    FundingRate,
    MarketMeta,
    OrderBook,
    RateLimitBudget,
    Ticker,
    Trade,
)
from app.domain.symbols import PERP_SETTLE_COIN, parse_symbol, perp_symbol, spot_symbol
from app.venues.base import (
    MAIN_ACCOUNT,
    BookHandler,
    CandleHandler,
    StreamChannel,
    TradeHandler,
    VenueAdapter,
    check_stream_args,
)
from app.venues.common.link import LinkHealth
from app.venues.common.readonly import ReadOnlyTradingMixin
from app.venues.common.transport import Transport, WsClosed
from app.venues.errors import UnknownSymbolError

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
FAKE_NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)


def fixture_text(venue: str, name: str) -> str:
    """A recorded fixture as the exact text received: strict UTF-8, line endings untouched."""
    data = (FIXTURES_DIR / venue / name).read_bytes()
    return data.decode("utf-8", errors="strict")


# --------------------------------------------------------------------------- WebSocket


class FakeWsConnection:
    """One fake socket. Implements app.venues.common.transport.WsConnection."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.sent: list[str] = []
        self.pings = 0  # protocol pings received
        self.ping_rtt_s: float | None = 0.005  # None = never answer protocol pings
        self.closed = False
        self._frames: asyncio.Queue[str | bytes | WsClosed] = asyncio.Queue()
        self._app_pong: dict[str, str] = {}
        self._on_send: list[Callable[[str], None]] = []
        self._closed_event = asyncio.Event()

    # --- test controls ---

    def push(self, frame: str | bytes) -> None:
        """Queue one frame for the adapter to receive."""
        self._frames.put_nowait(frame)

    def push_json(self, obj: Any) -> None:
        self.push(json.dumps(obj))

    def push_many(self, frames: Iterable[str | bytes]) -> None:
        for frame in frames:
            self.push(frame)

    def close_from_server(self, code: int = 1000, reason: str = "") -> None:
        """After the frames already queued, recv() raises WsClosed(code, reason)."""
        self._frames.put_nowait(WsClosed(code, reason))

    def answer_app_pings(self, ping_text: str, pong_text: str) -> None:
        """Reply ``pong_text`` (as a received frame) whenever the adapter sends ``ping_text``."""
        self._app_pong[ping_text] = pong_text

    def on_send(self, callback: Callable[[str], None]) -> None:
        """Call ``callback(text)`` for every frame the adapter sends (e.g. to answer a
        subscribe with a recorded snapshot)."""
        self._on_send.append(callback)

    def sent_json(self) -> list[Any]:
        """Every sent frame that is JSON, parsed (app pings included)."""
        parsed = []
        for text in self.sent:
            try:
                parsed.append(json.loads(text))
            except ValueError:
                continue
        return parsed

    async def wait_closed(self, timeout_s: float = 2.0) -> None:
        await asyncio.wait_for(self._closed_event.wait(), timeout_s)

    # --- WsConnection ---

    async def send(self, text: str) -> None:
        if self.closed:
            raise WsClosed(1006, "fake socket closed")
        self.sent.append(text)
        pong = self._app_pong.get(text)
        if pong is not None:
            self.push(pong)
        for callback in self._on_send:
            callback(text)

    async def recv(self) -> str | bytes:
        if self.closed and self._frames.empty():
            raise WsClosed(1006, "fake socket closed")
        frame = await self._frames.get()
        if isinstance(frame, WsClosed):
            self.closed = True
            self._closed_event.set()
            raise frame
        return frame

    async def ping(self) -> float:
        if self.closed:
            raise WsClosed(1006, "fake socket closed")
        self.pings += 1
        if self.ping_rtt_s is None:
            await self._closed_event.wait()  # never answered; ends when the socket closes
            raise WsClosed(1006, "fake socket closed")
        await asyncio.sleep(0)
        return self.ping_rtt_s

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._closed_event.set()
            self._frames.put_nowait(WsClosed(1000, "closed by client"))


class FakeWsConnector:
    """A ``WsConnector``: hands out FakeWsConnections and records the URLs asked for.

    ``fail_next(n)`` makes the next ``n`` connect attempts raise ``OSError``; ``prepare(conn)``
    queues a ready-made connection (frames already pushed) for the next attempt."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.connections: list[FakeWsConnection] = []
        self._fail = 0
        self._prepared: list[FakeWsConnection] = []
        self._new = asyncio.Event()

    def fail_next(self, count: int = 1) -> None:
        self._fail += count

    def prepare(self, connection: FakeWsConnection) -> None:
        self._prepared.append(connection)

    async def __call__(self, url: str) -> FakeWsConnection:
        self.urls.append(url)
        if self._fail > 0:
            self._fail -= 1
            raise OSError("fake connect failure")
        conn = self._prepared.pop(0) if self._prepared else FakeWsConnection(url)
        conn.url = url
        self.connections.append(conn)
        self._new.set()
        return conn

    async def wait_for_connection(self, index: int = 0, timeout_s: float = 2.0) -> FakeWsConnection:
        """The ``index``-th connection opened (0 = the first), waiting for it if needed."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while len(self.connections) <= index:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"connection {index} was never opened")
            self._new.clear()
            try:
                await asyncio.wait_for(self._new.wait(), remaining)
            except TimeoutError:
                continue
        return self.connections[index]


# --------------------------------------------------------------------------- REST

RouteValue = (
    str
    | bytes
    | httpx2.Response
    | tuple[int, str | bytes]
    | tuple[int, str | bytes, Mapping[str, str]]
    | Callable[[httpx2.Request], httpx2.Response]
)


class RecordingMockTransport(httpx2.MockTransport):
    """httpx2.MockTransport that keeps every request (``.requests``)."""

    requests: list[httpx2.Request]


def mock_http(routes: Mapping[str, RouteValue]) -> RecordingMockTransport:
    """An ``httpx2.MockTransport`` answering from ``routes``.

    Keys are ``"METHOD /path"`` (or just ``"/path"`` for any method); the query string is
    ignored for matching (read it from the recorded request). Values: response text or bytes
    (status 200), ``(status, body)``, ``(status, body, headers)``, an ``httpx2.Response``, or a
    callable ``request -> Response``. An unknown route answers 404 so a test sees it at once.
    """
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        path = request.url.path
        value = routes.get(f"{request.method} {path}", routes.get(path))
        if value is None:
            return httpx2.Response(404, text=f"no fake route for {request.method} {path}")
        if callable(value):
            return value(request)
        if isinstance(value, httpx2.Response):
            return value
        if isinstance(value, tuple):
            status, body, *rest = value
            headers = dict(rest[0]) if rest else {}
            content = body.encode("utf-8") if isinstance(body, str) else body
            return httpx2.Response(status, content=content, headers=headers)
        content = value.encode("utf-8") if isinstance(value, str) else value
        return httpx2.Response(200, content=content)

    transport = RecordingMockTransport(handler)
    transport.requests = seen
    return transport


# --------------------------------------------------------------------------- market metadata


def perp_meta(venue: VenueId, base: str, settle: str | None = None, **changes: Any) -> MarketMeta:
    """A plausible perp MarketMeta (tick 0.01, lot 0.001, min notional 10)."""
    symbol = perp_symbol(base, settle)
    values: dict[str, Any] = {
        "venue": venue,
        "symbol": symbol,
        "market_type": MarketType.PERP,
        "base": base,
        "quote": settle or PERP_SETTLE_COIN[VenueId(venue)],
        "tick_size": Decimal("0.01"),
        "lot_size": Decimal("0.001"),
        "min_size": Decimal("0.001"),
        "min_notional": Decimal("10"),
    }
    values.update(changes)
    return MarketMeta(**values)


def spot_meta(venue: VenueId, base: str, quote: str = "USDC", **changes: Any) -> MarketMeta:
    values: dict[str, Any] = {
        "venue": venue,
        "symbol": spot_symbol(base, quote),
        "market_type": MarketType.SPOT,
        "base": base,
        "quote": quote,
        "tick_size": Decimal("0.0001"),
        "lot_size": Decimal("0.01"),
        "min_size": Decimal("0.01"),
        "min_notional": Decimal("10"),
    }
    values.update(changes)
    return MarketMeta(**values)


def make_book(
    venue: VenueId,
    symbol: str,
    *,
    bids: Iterable[tuple[str, str]] = (("100.00", "1"),),
    asks: Iterable[tuple[str, str]] = (("100.10", "1"),),
    ts: datetime = FAKE_NOW,
    received_at: datetime | None = None,
    seq: int | None = None,
) -> OrderBook:
    return OrderBook(
        venue=venue,
        symbol=symbol,
        bids=tuple(BookLevel(price=Decimal(p), size=Decimal(s)) for p, s in bids),
        asks=tuple(BookLevel(price=Decimal(p), size=Decimal(s)) for p, s in asks),
        ts=ts,
        received_at=received_at or ts,
        seq=seq,
    )


def make_trade(
    venue: VenueId,
    symbol: str,
    trade_id: str,
    *,
    price: str = "100.05",
    size: str = "0.5",
    side: Side = Side.BUY,
    ts: datetime = FAKE_NOW,
) -> Trade:
    return Trade(
        venue=venue,
        symbol=symbol,
        trade_id=trade_id,
        price=Decimal(price),
        size=Decimal(size),
        side=side,
        ts=ts,
    )


def make_candle(
    venue: VenueId,
    symbol: str,
    timeframe: Timeframe,
    open_time: datetime,
    *,
    close: str = "100.05",
    closed: bool = False,
) -> Candle:
    price = Decimal(close)
    return Candle(
        venue=venue,
        symbol=symbol,
        timeframe=timeframe,
        open_time=open_time,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=Decimal("1.5"),
        closed=closed,
    )


def make_funding(
    venue: VenueId, symbol: str, rate: str = "0.0000125", hours: int = 1
) -> FundingRate:
    return FundingRate(
        venue=venue,
        symbol=symbol,
        rate=Decimal(rate),
        interval_hours=hours,
        next_funding_time=None,
        ts=FAKE_NOW,
        unit_confirmed=funding_unit_confirmed(venue),
    )


# --------------------------------------------------------------------------- adapter


@dataclass
class _Call:
    method: str
    args: tuple[Any, ...]


class FakeMarketAdapter(ReadOnlyTradingMixin, VenueAdapter):
    """An in-memory, read-only adapter for hub, API and WebSocket tests.

    Use ``FakeMarketAdapter.for_venue(VenueId.LIGHTER)`` to get a class for another venue
    (``venue_id`` is a class attribute). Everything is configurable after construction:
    ``markets``, ``tickers``, ``candles`` (by (symbol, timeframe)), ``funding`` (by symbol),
    ``connect_errors`` (raised by the next connect() calls, in order), ``candles_error``.
    ``link`` is a LinkHealth the test can flip (``adapter.link.connected = False``).
    ``calls`` records every hub-facing call in order.
    """

    venue_id: ClassVar[VenueId] = VenueId.HYPERLIQUID
    status: ClassVar[AdapterStatus] = AdapterStatus.READ_ONLY
    ticker_poll_interval_s: ClassVar[float] = 0.05
    _classes: ClassVar[dict[VenueId, type[FakeMarketAdapter]]] = {}

    def __init__(
        self,
        settings: Settings,
        account: str = MAIN_ACCOUNT,
        *,
        transport: Transport | None = None,
        markets: Iterable[MarketMeta] = (),
        tickers: Iterable[Ticker] = (),
        trading_permit: Any = None,
    ) -> None:
        super().__init__(settings, account, trading_permit=trading_permit, transport=transport)
        self.markets: list[MarketMeta] = list(markets)
        self.tickers: list[Ticker] = list(tickers)
        self.candles: dict[tuple[str, Timeframe], list[Candle]] = {}
        self.funding: dict[str, FundingRate] = {}
        self.connect_errors: list[BaseException] = []
        self.candles_error: BaseException | None = None
        self.candles_delay_s = 0.0
        self.book_handlers: dict[str, BookHandler] = {}
        self.trade_handlers: dict[str, TradeHandler] = {}
        self.candle_handlers: dict[tuple[str, Timeframe], CandleHandler] = {}
        self.calls: list[_Call] = []
        self.closed = 0
        self.link = LinkHealth(name="ws")
        self.budget = RateLimitBudget(
            venue=self.venue_id, limit=600, remaining=600, window_seconds=60, updated_at=FAKE_NOW
        )
        self._loaded: dict[str, MarketMeta] = {}

    @classmethod
    def for_venue(cls, venue: VenueId) -> type[FakeMarketAdapter]:
        venue = VenueId(venue)
        if venue == cls.venue_id and cls is FakeMarketAdapter:
            return cls
        if venue not in cls._classes:
            cls._classes[venue] = type(
                f"Fake{venue.value.title()}Adapter", (cls,), {"venue_id": venue}
            )
        return cls._classes[venue]

    def _record(self, method: str, *args: Any) -> None:
        self.calls.append(_Call(method, args))

    def called(self, method: str) -> list[tuple[Any, ...]]:
        return [call.args for call in self.calls if call.method == method]

    def _known(self, symbol: str) -> str:
        if symbol not in self._loaded:
            raise UnknownSymbolError(self.venue_id, symbol)
        return symbol

    # --- lifecycle ---

    async def connect(self) -> None:
        self._record("connect")
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        self.register_link(self.link)
        self.link.connected = True
        self.link.last_heard_at = self.transport.clock()
        self.link.latency_ms = 12
        self._loaded = {meta.symbol: meta for meta in self.markets}

    async def close(self) -> None:
        self._record("close")
        self.closed += 1
        self.link.connected = False

    # --- markets ---

    async def get_markets(self) -> list[MarketMeta]:
        self._record("get_markets")
        self._loaded = {meta.symbol: meta for meta in self.markets}
        return list(self.markets)

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        return self._loaded[self._known(symbol)]

    def to_venue_symbol(self, symbol: str) -> str:
        # Binance-like names: SOL-PERP -> SOL, SOL-USDC-PERP -> SOLUSDC, SOL/USDC -> SOLUSDC.
        return self._known(symbol).replace("-PERP", "").replace("-", "").replace("/", "")

    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        for symbol, meta in self._loaded.items():
            if meta.market_type == market_type and self.to_venue_symbol(symbol) == venue_symbol:
                return symbol
        raise UnknownSymbolError(self.venue_id, venue_symbol)

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        return self.budget

    # --- streams ---

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        self._record("subscribe_book", self._known(symbol), depth)
        self.book_handlers[symbol] = on_book

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        self._record("subscribe_trades", self._known(symbol))
        self.trade_handlers[symbol] = on_trade

    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        self._record("subscribe_candles", self._known(symbol), Timeframe(timeframe))
        self.candle_handlers[(symbol, Timeframe(timeframe))] = on_candle

    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        check_stream_args(channel, timeframe)
        self._record("unsubscribe", symbol, channel, timeframe)
        if channel == "book":
            self.book_handlers.pop(symbol, None)
        elif channel == "trades":
            self.trade_handlers.pop(symbol, None)
        else:
            assert timeframe is not None
            self.candle_handlers.pop((symbol, Timeframe(timeframe)), None)

    async def emit_book(self, book: OrderBook) -> None:
        await self.book_handlers[book.symbol](book)

    async def emit_trades(self, trades: Iterable[Trade]) -> None:
        for trade in trades:
            await self.trade_handlers[trade.symbol](trade)

    async def emit_candle(self, candle: Candle) -> None:
        await self.candle_handlers[(candle.symbol, candle.timeframe)](candle)

    # --- REST-like reads ---

    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        self._record("get_candles", symbol, Timeframe(timeframe), end, limit)
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1 to 1000")
        if self.candles_delay_s:
            await asyncio.sleep(self.candles_delay_s)
        if self.candles_error is not None:
            raise self.candles_error
        self._known(symbol)
        rows = self.candles.get((symbol, Timeframe(timeframe)), [])
        if end is not None:
            rows = [c for c in rows if c.open_time < end]
        return rows[-limit:]

    async def get_funding(self, symbol: str) -> FundingRate:
        self._record("get_funding", symbol)
        self._known(symbol)
        if parse_symbol(symbol).market_type == MarketType.SPOT:
            raise ValueError(f"{symbol} is a spot market: only perps have funding")
        return self.funding.get(symbol) or make_funding(self.venue_id, symbol)

    async def get_tickers(self) -> list[Ticker]:
        self._record("get_tickers")
        return list(self.tickers)


async def wait_until(
    condition: Callable[[], bool | Awaitable[bool]], timeout_s: float = 2.0, step: float = 0.005
) -> None:
    """Poll ``condition`` until it is true (TimeoutError after ``timeout_s`` seconds)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        result = condition()
        if not isinstance(result, bool):
            result = await result
        if result:
            return
        if loop.time() >= deadline:
            raise TimeoutError("condition never became true")
        await asyncio.sleep(step)
