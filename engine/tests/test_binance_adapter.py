"""BinanceAdapter end to end, without the network: recorded REST responses (``mock_http``)
and recorded stream frames pushed through ``FakeWsConnector`` (D-066).

Covers the three links and their routes, subscription batching and re-sending after a
reconnect, the official book sync (nothing published while syncing, resync on a gap or a
crossed snapshot), trades, candles (closed exactly once), tickers, funding, candles over
REST, the REST budgets (usage header, HTTP 418/429 pause, 451), and that trading is refused
with nothing sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from market_fakes import (
    FakeWsConnection,
    FakeWsConnector,
    RecordingMockTransport,
    fixture_text,
    mock_http,
    wait_until,
)

from app.core.config import Settings
from app.domain.enums import AdapterStatus, MarketType, Side, Timeframe, VenueId
from app.domain.models import Candle, OrderBook, OrderRequest, Trade
from app.venues.base import MSG_TRADING_NOT_ENABLED, OrderRejectedLocally
from app.venues.binance import BinanceAdapter
from app.venues.binance.constants import (
    LINK_FUTURES_MARKET,
    LINK_FUTURES_PUBLIC,
    LINK_NAMES,
    LINK_SPOT,
    LINK_URLS,
    Product,
)
from app.venues.common.backoff import Backoff
from app.venues.common.jsonparse import loads
from app.venues.common.transport import Transport
from app.venues.errors import (
    UnknownSymbolError,
    VenueDataError,
    VenueRateLimited,
    VenueUnavailable,
)
from app.venues.factory import build_adapters

B = VenueId.BINANCE
FUTURES_L = 11782594216418  # lastUpdateId of futures_depth_SOLUSDC.json
FUTURES_LAST_U = 11782594460798  # u of the last recorded futures diff event
SPOT_LAST_U = 6916330000


async def until(condition: Callable[[], object], timeout_s: float = 2.0) -> None:
    """``wait_until`` for conditions that return any truthy value (lists, books, ...)."""
    await wait_until(lambda: bool(condition()), timeout_s)


def text(name: str) -> str:
    return fixture_text("binance", name)


def lines(name: str) -> list[str]:
    return text(name).splitlines()


def _premium_index(request: httpx2.Request) -> httpx2.Response:
    symbol = request.url.params.get("symbol")
    name = f"futures_premiumIndex_{symbol}.json" if symbol else "futures_premiumIndex.json"
    return httpx2.Response(200, content=text(name).encode("utf-8"))


def base_routes() -> dict[str, Any]:
    return {
        "GET /fapi/v1/exchangeInfo": text("futures_exchangeInfo.json"),
        "GET /api/v3/exchangeInfo": text("spot_exchangeInfo.json"),
        "GET /fapi/v1/time": text("futures_time.json"),
        "GET /fapi/v1/fundingInfo": text("futures_fundingInfo.json"),
        "GET /fapi/v1/ticker/24hr": text("futures_ticker_24hr.json"),
        "GET /fapi/v1/ticker/bookTicker": text("futures_bookTicker.json"),
        "GET /fapi/v1/premiumIndex": _premium_index,
        "GET /api/v3/ticker/24hr": text("spot_ticker_24hr_mini.json"),
        "GET /api/v3/ticker/bookTicker": text("spot_bookTicker.json"),
        "GET /fapi/v1/depth": text("futures_depth_SOLUSDC.json"),
        "GET /api/v3/depth": text("spot_depth_SOLUSDC.json"),
        "GET /fapi/v1/klines": text("futures_klines_BTCUSDT_1m.json"),
        "GET /api/v3/klines": text("spot_klines_SOLUSDC_1m.json"),
    }


class GatedHttp(httpx2.AsyncBaseTransport):
    """Holds requests to some paths until the test opens the gate (a slow snapshot)."""

    def __init__(self, inner: httpx2.AsyncBaseTransport, gated: set[str]) -> None:
        self.inner = inner
        self.gates = {path: asyncio.Event() for path in gated}
        self.waiting = dict.fromkeys(gated, 0)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        gate = self.gates.get(request.url.path)
        if gate is not None:
            self.waiting[request.url.path] += 1
            await gate.wait()
        return await self.inner.handle_async_request(request)

    def open(self, path: str) -> None:
        self.gates[path].set()


@dataclass
class Harness:
    adapter: BinanceAdapter
    connector: FakeWsConnector
    http: RecordingMockTransport
    gate: GatedHttp | None

    def requests(self, path: str) -> list[httpx2.Request]:
        return [r for r in self.http.requests if r.url.path == path]

    async def conn(self, link: str, index: int = -1) -> FakeWsConnection:
        """The newest (or ``index``-th) connection the adapter opened for ``link``."""
        url = LINK_URLS[link]

        def matching() -> list[FakeWsConnection]:
            return [c for c in self.connector.connections if c.url == url]

        await until(lambda: len(matching()) > (index if index >= 0 else 0))
        return matching()[index]

    async def connected(self) -> None:
        await self.adapter.connect()
        await until(lambda: self.adapter.health().connected)


Make = Callable[..., Harness]


@pytest.fixture
async def make() -> AsyncIterator[Make]:
    made: list[Harness] = []

    def _make(routes: dict[str, Any] | None = None, *, gated: tuple[str, ...] = ()) -> Harness:
        http = mock_http({**base_routes(), **(routes or {})})
        gate = GatedHttp(http, set(gated)) if gated else None
        connector = FakeWsConnector()
        adapter = BinanceAdapter(
            Settings.model_construct(),
            transport=Transport(http=gate or http, ws_connect=connector),
        )
        adapter.link_backoff = Backoff(base_s=0.01, cap_s=0.05)
        for stream_set in adapter.stream_sets.values():
            stream_set.min_gap_s = 0.0  # pacing is tested on its own; keep these fast
        harness = Harness(adapter, connector, http, gate)
        made.append(harness)
        return harness

    yield _make
    for harness in made:
        await harness.adapter.close()


def collector() -> tuple[list[Any], Callable[[Any], Any]]:
    seen: list[Any] = []

    async def handler(item: Any) -> None:
        seen.append(item)

    return seen, handler


def subscribes(conn: FakeWsConnection, method: str = "SUBSCRIBE") -> list[list[str]]:
    return [m["params"] for m in conn.sent_json() if m.get("method") == method]


# --------------------------------------------------------------------------- lifecycle


def test_the_factory_builds_the_read_only_adapter_without_io() -> None:
    adapter = build_adapters(Settings.model_construct())[(B, "main")]
    assert isinstance(adapter, BinanceAdapter)
    assert adapter.status == AdapterStatus.READ_ONLY
    assert adapter.ticker_poll_interval_s == 30.0
    assert adapter.control_messages_per_min is None  # its StreamSet paces control messages
    assert adapter.health().connected is False and adapter.link_health() == []


async def test_connect_loads_markets_then_opens_three_links(make: Make) -> None:
    h = make()
    await h.connected()
    # The markets come first: no link opens before both exchangeInfo answers arrived.
    assert {r.url.path for r in h.http.requests[:2]} == {
        "/fapi/v1/exchangeInfo",
        "/api/v3/exchangeInfo",
    }
    spot_info = h.requests("/api/v3/exchangeInfo")[0]
    assert spot_info.url.params["symbolStatus"] == "TRADING"
    assert spot_info.url.params["showPermissionSets"] == "false"
    assert len(h.requests("/fapi/v1/time")) == 1
    assert len(h.requests("/fapi/v1/fundingInfo")) == 1
    assert sorted(c.url for c in h.connector.connections) == sorted(LINK_URLS.values())
    assert [link.name for link in h.adapter.link_health()] == list(LINK_NAMES)
    await until(lambda: all(link.latency_ms == 5 for link in h.adapter.link_health()))
    health = h.adapter.health()
    assert health.connected and health.latency_ms == 5 and health.last_heard_at is not None
    assert h.adapter.venue_now is not None  # fed by GET /fapi/v1/time
    markets = await h.adapter.get_markets()
    assert {"SOL-USDC-PERP", "SOL-PERP", "SOL/USDC", "PRL-PERP"} <= {m.symbol for m in markets}
    assert h.adapter.to_venue_symbol("sol-usdc-perp") == "SOLUSDC"
    assert h.adapter.from_venue_symbol("SOLUSDC", MarketType.SPOT) == "SOL/USDC"
    meta = await h.adapter.get_market_meta("SOL-USDC-PERP")
    assert meta.quote == "USDC" and meta.tick_size == Decimal("0.0100")
    with pytest.raises(UnknownSymbolError):
        await h.adapter.get_market_meta("WIF-PERP")  # not in the trimmed fixture
    with pytest.raises(UnknownSymbolError):
        h.adapter.to_venue_symbol("HYPE-USDC-PERP")  # allowlisted, but not listed by Binance


async def test_one_dead_link_makes_the_venue_unhealthy(make: Make) -> None:
    h = make()
    await h.connected()
    h.connector.fail_next(1000)  # keep it down
    (await h.conn(LINK_SPOT)).close_from_server(1006, "gone")
    await until(lambda: not h.adapter.health().connected)
    states = {link.name: link.connected for link in h.adapter.link_health()}
    assert states == {LINK_FUTURES_PUBLIC: True, LINK_FUTURES_MARKET: True, LINK_SPOT: False}


async def test_close_is_idempotent_and_leaves_no_task_running(make: Make) -> None:
    h = make()
    await h.connected()
    await h.adapter.subscribe_book("SOL-USDC-PERP", 50, collector()[1])
    await h.adapter.close()
    await h.adapter.close()
    assert not h.adapter.health().connected
    await asyncio.sleep(0)
    leftovers = [
        t
        for t in asyncio.all_tasks()
        if not t.done() and t.get_name().startswith(("binance-", "link"))
    ]
    assert leftovers == []


async def test_connect_after_close_reopens_and_resubscribes(make: Make) -> None:
    h = make()
    await h.connected()
    await h.adapter.subscribe_trades("SOL-PERP", collector()[1])
    await h.adapter.close()
    await h.connected()
    conn = await h.conn(LINK_FUTURES_MARKET)
    await until(lambda: subscribes(conn) == [["solusdt@aggTrade"]])


async def test_http_451_is_reported_as_blocked_in_this_region(make: Make) -> None:
    h = make({"GET /fapi/v1/exchangeInfo": (451, "")})
    with pytest.raises(VenueUnavailable) as caught:
        await h.adapter.connect()
    assert caught.value.http_status == 451
    assert caught.value.reason == "blocked in this region (HTTP 451)"
    assert h.connector.connections == []  # no link opened without markets


# --------------------------------------------------------------------------- routes


async def test_each_stream_goes_to_its_link_in_one_batched_message(make: Make) -> None:
    h = make()
    await h.connected()
    _, handler = collector()
    for symbol in ("SOL-USDC-PERP", "BTC-PERP", "PRL-PERP"):
        await h.adapter.subscribe_book(symbol, 50, handler)
    await h.adapter.subscribe_trades("SOL-PERP", handler)
    await h.adapter.subscribe_candles("BTC-PERP", Timeframe.M15, handler)
    await h.adapter.subscribe_book("SOL/USDC", 50, handler)
    await h.adapter.subscribe_trades("SOL/USDC", handler)
    await h.adapter.subscribe_candles("SOL/USDC", Timeframe.H1, handler)
    public = await h.conn(LINK_FUTURES_PUBLIC)
    market = await h.conn(LINK_FUTURES_MARKET)
    spot = await h.conn(LINK_SPOT)
    await until(lambda: subscribes(public) and subscribes(market) and subscribes(spot))
    # Subscribed together, sent together: one message per link.
    assert subscribes(public) == [
        ["solusdc@depth@100ms", "btcusdt@depth@100ms", "prlusdt@depth@100ms"]
    ]
    assert subscribes(market) == [["solusdt@aggTrade", "btcusdt@kline_15m"]]
    assert subscribes(spot) == [["solusdc@depth@100ms", "solusdc@aggTrade", "solusdc@kline_1h"]]
    ids = [m["id"] for c in (public, market, spot) for m in c.sent_json()]
    assert all(isinstance(i, int) for i in ids)


async def test_unsubscribe_sends_unsubscribe_and_stops_delivery(make: Make) -> None:
    h = make()
    await h.connected()
    trades, handler = collector()
    await h.adapter.subscribe_trades("SOL-PERP", handler)
    market = await h.conn(LINK_FUTURES_MARKET)
    await until(lambda: subscribes(market))
    with pytest.raises(ValueError):
        await h.adapter.unsubscribe("SOL-PERP", "trades", timeframe=Timeframe.M1)
    await h.adapter.unsubscribe("SOL-PERP", "trades")
    await until(lambda: subscribes(market, "UNSUBSCRIBE") == [["solusdt@aggTrade"]])
    market.push_many(lines("ws_futures_market.jsonl"))
    await asyncio.sleep(0.05)
    assert trades == []
    await h.adapter.unsubscribe("SOL-PERP", "trades")  # not subscribed: a no-op
    await h.adapter.unsubscribe("NOT A SYMBOL", "book")


async def test_a_quick_subscribe_then_unsubscribe_sends_nothing(make: Make) -> None:
    h = make()
    await h.connected()
    await h.adapter.subscribe_trades("ETH-PERP", collector()[1])
    await h.adapter.unsubscribe("ETH-PERP", "trades")
    await asyncio.sleep(0.15)
    assert (await h.conn(LINK_FUTURES_MARKET)).sent_json() == []


async def test_subscriptions_survive_a_reconnect(make: Make) -> None:
    h = make()
    await h.connected()
    _, handler = collector()
    await h.adapter.subscribe_book("SOL-USDC-PERP", 50, handler)
    await h.adapter.subscribe_book("ETH-PERP", 50, handler)
    first = await h.conn(LINK_FUTURES_PUBLIC)
    await until(lambda: subscribes(first))
    first.close_from_server(1001, "going away")
    second = await h.conn(LINK_FUTURES_PUBLIC, 1)
    await until(lambda: subscribes(second))
    assert subscribes(second) == [["solusdc@depth@100ms", "ethusdt@depth@100ms"]]
    link = next(x for x in h.adapter.link_health() if x.name == LINK_FUTURES_PUBLIC)
    assert link.reconnects == 1


async def test_server_shutdown_reconnects_the_spot_link(make: Make) -> None:
    h = make()
    await h.connected()
    first = await h.conn(LINK_SPOT)
    first.push_many(lines("synthetic/ws_spot_server_shutdown.jsonl"))
    second = await h.conn(LINK_SPOT, 1)  # a new socket right away, before the old one drops
    assert second is not first

    def spot_link() -> Any:
        return next(x for x in h.adapter.link_health() if x.name == LINK_SPOT)

    await until(lambda: spot_link().reconnects == 1)
    assert spot_link().last_error == "venue shutdown (serverShutdown)"


async def test_links_reopen_before_the_24_hour_limit(make: Make) -> None:
    h = make()
    h.adapter.link_max_age_s = 0.05
    await h.connected()
    await h.conn(LINK_FUTURES_MARKET, 1)  # a second socket: the scheduled reopen happened


async def test_a_refused_subscribe_is_logged_with_what_was_asked(make: Make) -> None:
    h = make()
    await h.connected()
    await h.adapter.subscribe_trades("SOL-PERP", collector()[1])
    market = await h.conn(LINK_FUTURES_MARKET)
    await until(lambda: subscribes(market))
    market.push_many(lines("synthetic/ws_subscribe_error.jsonl"))
    await until(lambda: h.adapter.stats.last_error is not None)
    assert h.adapter.stats.last_error == (
        "Binance futures-market link refused SUBSCRIBE solusdt@aggTrade: "
        "Invalid request: unknown stream (code 2)"
    )


# --------------------------------------------------------------------------- order books


async def test_futures_book_snapshot_plus_buffered_diffs(make: Make) -> None:
    h = make(gated=("/fapi/v1/depth",))
    assert h.gate is not None
    await h.connected()
    books, handler = collector()
    await h.adapter.subscribe_book("SOL-USDC-PERP", 50, handler)
    public = await h.conn(LINK_FUTURES_PUBLIC)
    await until(lambda: subscribes(public))
    frames = lines("ws_futures_depth_SOLUSDC.jsonl")
    public.push_many(frames)
    entry = h.adapter._books["SOL-USDC-PERP"]
    await until(lambda: h.gate.waiting["/fapi/v1/depth"] == 1 and entry.sync.buffered == 43)
    assert books == []  # nothing is published while syncing
    h.gate.open("/fapi/v1/depth")
    await until(lambda: len(books) == 1)
    book: OrderBook = books[0]
    assert book.seq == FUTURES_LAST_U
    assert book.ts == datetime(2026, 10, 10, 14, 13, 19, 949000, tzinfo=UTC)  # the event's E
    assert (book.bids[0].price, book.bids[0].size) == (Decimal("109.6900"), Decimal("109.99"))
    assert (book.asks[0].price, book.asks[0].size) == (Decimal("109.7000"), Decimal("160.75"))
    assert len(book.bids) == len(book.asks) == 50  # the depth the hub asked for
    request = h.requests("/fapi/v1/depth")[0]
    assert dict(request.url.params) == {"symbol": "SOLUSDC", "limit": "1000"}
    assert h.adapter.stats.resyncs == {}


async def test_futures_book_live_updates_then_a_gap_resyncs(make: Make) -> None:
    h = make()
    await h.connected()
    books, handler = collector()
    resets: list[str] = []
    h.adapter.set_book_reset_listener(resets.append)
    await h.adapter.subscribe_book("SOL-USDC-PERP", 20, handler)
    public = await h.conn(LINK_FUTURES_PUBLIC)
    await until(lambda: subscribes(public))
    frames = lines("synthetic/ws_futures_depth_gap.jsonl")  # index 26 of the recording removed
    public.push_many(frames[:25])  # ack + events up to just before the gap
    await until(lambda: books and books[-1].seq == loads(frames[24])["data"]["u"])
    resets.clear()  # (the first sync's start)
    assert all(b.seq >= FUTURES_L for b in books)
    assert all(len(b.bids) == 20 for b in books)
    # frames[25] still continues the chain; frames[26]'s pu points at the removed event.
    public.push_many(frames[25:])
    await until(lambda: h.adapter.stats.resyncs.get("SOL-USDC-PERP") == 1)
    await until(lambda: len(h.requests("/fapi/v1/depth")) == 2)  # a new REST snapshot
    await asyncio.sleep(0.05)
    last_good = loads(frames[25])["data"]["u"]
    assert books[-1].seq == last_good  # the last event before the gap was published
    assert all(b.seq <= last_good for b in books)  # and nothing after the gap
    assert resets and set(resets) == {"SOL-USDC-PERP"}  # the hub drops the pre-gap book


async def test_a_crossed_snapshot_is_never_published(make: Make) -> None:
    h = make({"GET /fapi/v1/depth": text("synthetic/futures_depth_crossed.json")})
    await h.connected()
    books, handler = collector()
    await h.adapter.subscribe_book("SOL-USDC-PERP", 50, handler)
    public = await h.conn(LINK_FUTURES_PUBLIC)
    await until(lambda: subscribes(public))
    public.push_many(lines("ws_futures_depth_SOLUSDC.jsonl")[:30])
    await until(lambda: h.adapter.stats.resyncs.get("SOL-USDC-PERP") == 1)
    await asyncio.sleep(0.05)
    assert books == []


async def test_spot_book_uses_the_spot_procedure(make: Make) -> None:
    h = make()
    await h.connected()
    books, handler = collector()
    await h.adapter.subscribe_book("SOL/USDC", 50, handler)
    spot = await h.conn(LINK_SPOT)
    await until(lambda: subscribes(spot) == [["solusdc@depth@100ms"]])
    spot.push_many(lines("ws_spot_depth_SOLUSDC.jsonl"))
    await until(lambda: books and books[-1].seq == SPOT_LAST_U)
    last: OrderBook = books[-1]
    assert last.symbol == "SOL/USDC"
    assert last.bids[0].price == Decimal("109.74000000")
    assert last.asks[0].price == Decimal("109.75000000")
    request = h.requests("/api/v3/depth")[0]
    assert dict(request.url.params) == {"symbol": "SOLUSDC", "limit": "1000"}
    assert h.requests("/fapi/v1/depth") == []


async def test_a_spot_gap_resyncs(make: Make) -> None:
    h = make()
    await h.connected()
    books, handler = collector()
    await h.adapter.subscribe_book("SOL/USDC", 50, handler)
    spot = await h.conn(LINK_SPOT)
    await until(lambda: subscribes(spot))
    frames = lines("synthetic/ws_spot_depth_gap.jsonl")  # index 11 of the recording removed
    spot.push_many(frames[:11])
    await until(lambda: books)
    spot.push_many(frames[11:])
    await until(lambda: h.adapter.stats.resyncs.get("SOL/USDC") == 1)


async def test_a_reconnect_restarts_the_book_sync(make: Make) -> None:
    h = make()
    await h.connected()
    books, handler = collector()
    await h.adapter.subscribe_book("SOL-USDC-PERP", 50, handler)
    first = await h.conn(LINK_FUTURES_PUBLIC)
    await until(lambda: subscribes(first))
    frames = lines("ws_futures_depth_SOLUSDC.jsonl")
    first.push_many(frames)
    await until(lambda: books)
    resets: list[str] = []
    h.adapter.set_book_reset_listener(resets.append)
    first.close_from_server(1006, "dropped")
    second = await h.conn(LINK_FUTURES_PUBLIC, 1)
    await until(lambda: subscribes(second))
    assert "SOL-USDC-PERP" in resets  # the old connection's book is not live any more
    published = len(books)
    second.push_many(frames)  # a fresh stream: a new snapshot is fetched
    await until(lambda: len(h.requests("/fapi/v1/depth")) == 2)
    await until(lambda: len(books) > published)
    assert h.adapter.stats.resyncs == {}  # a reconnect is not a resync


async def test_book_validation(make: Make) -> None:
    h = make()
    await h.connected()
    with pytest.raises(ValueError):
        await h.adapter.subscribe_book("SOL-PERP", 0, collector()[1])
    with pytest.raises(UnknownSymbolError):
        await h.adapter.subscribe_book("WIF-PERP", 50, collector()[1])  # not in the fixture


# --------------------------------------------------------------------------- trades and candles


async def test_futures_trades_side_mapping_and_no_repeats(make: Make) -> None:
    h = make()
    await h.connected()
    trades, handler = collector()
    await h.adapter.subscribe_trades("SOL-PERP", handler)
    market = await h.conn(LINK_FUTURES_MARKET)
    await until(lambda: subscribes(market))
    frames = lines("ws_futures_market.jsonl")
    market.push_many(frames)
    await until(lambda: len(trades) == 17)
    first: Trade = trades[0]
    assert (first.symbol, first.trade_id, first.side) == ("SOL-PERP", "1104682425", Side.BUY)
    sells = [t for t in trades if t.side == Side.SELL]
    assert sells  # m=true frames are taker sells
    market.push(next(f for f in frames if "aggTrade" in f))  # the same trade again
    await asyncio.sleep(0.05)
    assert len(trades) == 17


async def test_futures_candles_close_exactly_once(make: Make) -> None:
    h = make()
    await h.connected()
    candles, handler = collector()
    await h.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, handler)
    market = await h.conn(LINK_FUTURES_MARKET)
    await until(lambda: subscribes(market) == [["btcusdt@kline_1m"]])
    frames = lines("ws_futures_market.jsonl")
    kline_frames = [f for f in frames if "@kline_1m" in f]
    market.push_many(frames)
    await until(lambda: len(candles) == len(kline_frames))
    closed = [c for c in candles if c.closed]
    assert len(closed) == 1 and closed[0].open_time == datetime(2026, 10, 10, 14, 13, tzinfo=UTC)
    market.push(next(f for f in kline_frames if '"x":true' in f))  # the closed bar again
    market.push(kline_frames[0])  # and an older forming update
    await asyncio.sleep(0.05)
    assert len(candles) == len(kline_frames)
    newest: Candle = candles[-1]
    assert newest.closed is False and newest.open_time > closed[0].open_time


async def test_spot_trades_and_candles_on_the_spot_link(make: Make) -> None:
    h = make()
    await h.connected()
    trades, on_trade = collector()
    candles, on_candle = collector()
    await h.adapter.subscribe_trades("SOL/USDT", on_trade)
    await h.adapter.subscribe_candles("SOL/USDC", Timeframe.M1, on_candle)
    spot = await h.conn(LINK_SPOT)
    await until(lambda: subscribes(spot) == [["solusdt@aggTrade", "solusdc@kline_1m"]])
    spot.push_many(lines("ws_spot_market.jsonl"))
    await until(lambda: len(trades) == 4 and len(candles) == 3)
    assert [c.closed for c in candles] == [False, True, False]
    assert trades[0].side == Side.SELL and trades[0].symbol == "SOL/USDT"


# --------------------------------------------------------------------------- tickers


async def test_tickers_cover_futures_and_spot_and_spend_the_documented_weight(
    make: Make,
) -> None:
    h = make()
    await h.adapter.connect()
    tickers = await h.adapter.get_tickers()
    by_symbol = {t.symbol: t for t in tickers}
    assert len(tickers) == 24  # 15 perps + 9 spot pairs in the fixtures
    sol = by_symbol["SOL-USDC-PERP"]
    assert sol.funding is not None
    assert (sol.funding.rate, sol.funding.interval_hours) == (Decimal("0.00010000"), 8)
    assert sol.funding.unit_confirmed is True
    assert by_symbol["LIT-PERP"].funding is not None
    assert by_symbol["LIT-PERP"].funding.interval_hours == 4
    assert by_symbol["SOL/USDC"].funding is None
    assert h.requests("/api/v3/ticker/24hr")[0].url.params["type"] == "MINI"
    budget = await h.adapter.get_rate_limit_budget()
    # Futures: exchangeInfo 1 + time 1 + 24hr 40 + bookTicker 5 + premiumIndex 10 = 57 of 1200;
    # spot: exchangeInfo 20 + 24hr 80 + bookTicker 4 = 104 of 3000. Futures has the lower share.
    assert (budget.limit, budget.remaining, budget.window_seconds) == (1200, 1143, 60)
    assert h.adapter.stats.parse_errors == 0


async def test_one_product_failing_still_returns_the_other(make: Make) -> None:
    h = make({"GET /api/v3/ticker/24hr": (503, "")})
    await h.adapter.connect()
    tickers = await h.adapter.get_tickers()
    assert {t.symbol for t in tickers} == {
        m.symbol for m in await h.adapter.get_markets() if m.market_type == MarketType.PERP
    }
    assert h.adapter.stats.last_error == "spot tickers: VenueUnavailable: HTTP 503"


async def test_both_products_failing_raises(make: Make) -> None:
    h = make({"GET /api/v3/ticker/24hr": (503, ""), "GET /fapi/v1/ticker/24hr": (502, "")})
    await h.adapter.connect()
    with pytest.raises(VenueUnavailable):
        await h.adapter.get_tickers()


# --------------------------------------------------------------------------- REST budgets


async def test_http_418_pauses_every_call_to_that_host(make: Make) -> None:
    h = make({"GET /fapi/v1/ticker/24hr": (418, '{"code":-1003}', {"Retry-After": "77"})})
    await h.adapter.connect()
    tickers = await h.adapter.get_tickers()  # spot still answers
    assert tickers and all("/" in t.symbol for t in tickers)
    assert h.adapter.stats.last_error is not None
    assert h.adapter.stats.last_error.startswith("futures tickers: VenueRateLimited")
    assert "HTTP 418" in h.adapter.stats.last_error
    before = len(h.http.requests)
    with pytest.raises(VenueRateLimited) as caught:
        await h.adapter.get_funding("SOL-USDC-PERP")
    assert 76 <= caught.value.retry_after_s <= 77
    assert len(h.http.requests) == before  # nothing was sent to the banned host
    await h.adapter.get_candles("SOL/USDC", Timeframe.M1, limit=10)  # spot is not paused


async def test_http_418_without_retry_after_pauses_for_120_seconds(make: Make) -> None:
    h = make({"GET /fapi/v1/premiumIndex": (418, "")})
    await h.adapter.connect()
    with pytest.raises(VenueRateLimited):
        await h.adapter.get_funding("SOL-USDC-PERP")
    with pytest.raises(VenueRateLimited) as caught:
        await h.adapter.get_funding("SOL-USDC-PERP")
    assert 119 <= caught.value.retry_after_s <= 120


async def test_http_429_pauses_with_its_retry_after(make: Make) -> None:
    h = make({"GET /api/v3/klines": (429, "", {"Retry-After": "5"})})
    await h.adapter.connect()
    with pytest.raises(VenueRateLimited):
        await h.adapter.get_candles("SOL/USDC", Timeframe.M1)
    with pytest.raises(VenueRateLimited) as caught:
        await h.adapter.get_candles("SOL/USDC", Timeframe.M1)
    assert caught.value.retry_after_s <= 5
    assert "paused" in str(caught.value)


async def test_server_reported_usage_blocks_the_budget(make: Make) -> None:
    def premium(request: httpx2.Request) -> httpx2.Response:
        response = _premium_index(request)
        return httpx2.Response(
            200, content=response.content, headers={"X-MBX-USED-WEIGHT-1M": "2000"}
        )

    h = make({"GET /fapi/v1/premiumIndex": premium})
    await h.adapter.connect()
    await h.adapter.get_funding("SOL-USDC-PERP")  # 2000 of 2400 used by this IP: > 80 %
    budget = await h.adapter.get_rate_limit_budget()
    assert (budget.limit, budget.remaining) == (1200, 0)
    with pytest.raises(VenueRateLimited):
        await h.adapter.get_funding("SOL-USDC-PERP")


async def test_book_ticker_usage_header_is_ignored(make: Make) -> None:
    h = make(
        {
            "GET /fapi/v1/ticker/bookTicker": (
                200,
                text("futures_bookTicker.json"),
                {"X-MBX-USED-WEIGHT-1M": "2399"},
            )
        }
    )
    await h.adapter.connect()
    await h.adapter.get_tickers()
    budget = await h.adapter.get_rate_limit_budget()
    assert budget.remaining > 0  # the docs: this header is "not accurate ... please ignore"


# --------------------------------------------------------------------------- funding and candles


async def test_get_funding(make: Make) -> None:
    h = make()
    await h.adapter.connect()
    rate = await h.adapter.get_funding("SOL-USDC-PERP")
    assert (rate.rate, rate.interval_hours, rate.unit_confirmed) == (
        Decimal("0.00010000"),
        8,
        True,
    )
    assert h.requests("/fapi/v1/premiumIndex")[0].url.params["symbol"] == "SOLUSDC"
    lit = await h.adapter.get_funding("LIT-PERP")
    assert (lit.rate, lit.interval_hours) == (Decimal("0.00005000"), 4)
    with pytest.raises(ValueError, match="SOL/USDC is a spot market: only perps have funding"):
        await h.adapter.get_funding("SOL/USDC")


async def test_get_funding_never_assumes_an_interval(make: Make) -> None:
    h = make({"GET /fapi/v1/fundingInfo": "[]"})
    await h.adapter.connect()
    with pytest.raises(VenueDataError, match="never assumed"):
        await h.adapter.get_funding("SOL-USDC-PERP")
    tickers = {t.symbol: t for t in await h.adapter.get_tickers()}
    assert tickers["SOL-USDC-PERP"].funding is None


async def test_rest_candles_closed_flags_and_request(make: Make) -> None:
    h = make()
    await h.adapter.connect()  # GET /fapi/v1/time sets the venue clock to 14:13:12.645
    candles = await h.adapter.get_candles("BTC-PERP", Timeframe.M1, limit=100)
    assert len(candles) == 100
    assert candles[-1].closed is False and all(c.closed for c in candles[:-1])
    request = h.requests("/fapi/v1/klines")[0]
    assert dict(request.url.params) == {"symbol": "BTCUSDT", "interval": "1m", "limit": "100"}
    # exchangeInfo 1 + time 1 + klines with limit 100: 2 (the documented weight).
    assert h.adapter._budgets[Product.FUTURES].remaining() == 1200 - 1 - 1 - 2

    end = datetime(2026, 10, 10, 14, 13, tzinfo=UTC)
    before_end = await h.adapter.get_candles("BTC-PERP", Timeframe.M1, end=end, limit=50)
    assert len(before_end) == 50 and before_end[-1].open_time == end - timedelta(minutes=1)
    assert all(c.open_time < end and c.closed for c in before_end)
    request = h.requests("/fapi/v1/klines")[1]
    assert request.url.params["endTime"] == str(1791641580000 - 1)

    spot = await h.adapter.get_candles("SOL/USDC", Timeframe.M1, limit=100)
    assert spot[0].symbol == "SOL/USDC" and len(spot) == 100
    assert h.requests("/api/v3/klines")[0].url.params["symbol"] == "SOLUSDC"


@pytest.mark.parametrize("limit", [0, 1001, True])
async def test_candle_limit_is_validated(make: Make, limit: Any) -> None:
    h = make()
    await h.adapter.connect()
    with pytest.raises(ValueError, match="limit must be 1 to 1000"):
        await h.adapter.get_candles("BTC-PERP", Timeframe.M1, limit=limit)


# --------------------------------------------------------------------------- trading refused


async def test_trading_is_refused_with_nothing_sent(make: Make) -> None:
    h = make()
    request = OrderRequest(
        client_id="1001",
        venue=B,
        account="main",
        symbol="SOL-USDC-PERP",
        side=Side.BUY,
        price=Decimal("100.00"),
        size=Decimal("1"),
    )
    with pytest.raises(OrderRejectedLocally) as caught:
        await h.adapter.place_order(request)
    assert caught.value.errors == [MSG_TRADING_NOT_ENABLED]
    with pytest.raises(NotImplementedError, match="read-only market data adapter"):
        await h.adapter.cancel_order("SOL-USDC-PERP", client_id="1001")
    with pytest.raises(NotImplementedError, match="read-only market data adapter"):
        await h.adapter.get_balances()
    assert h.http.requests == [] and h.connector.connections == []


# --------------------------------------------------------------------------- MARKET_DATA_BASES


def _one_symbol(name: str) -> Callable[[httpx2.Request], httpx2.Response]:
    """A per-symbol answer cut from the bulk fixture: ``symbol=X`` gives X's object,
    ``symbols=["X","Y"]`` gives those rows (what Binance does)."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        rows = loads(text(name))
        one = request.url.params.get("symbol")
        many = request.url.params.get("symbols")
        if one is not None:
            body: Any = next(row for row in rows if row["symbol"] == one)
        elif many is not None:
            wanted = set(loads(many))
            body = [row for row in rows if row["symbol"] in wanted]
        else:
            body = rows
        return httpx2.Response(200, json=body)

    return answer


async def test_market_data_bases_ask_binance_for_those_symbols_only(make: Make) -> None:
    h = make(
        {
            "GET /fapi/v1/ticker/24hr": _one_symbol("futures_ticker_24hr.json"),
            "GET /fapi/v1/ticker/bookTicker": _one_symbol("futures_bookTicker.json"),
            "GET /fapi/v1/premiumIndex": _one_symbol("futures_premiumIndex.json"),
            "GET /api/v3/ticker/24hr": _one_symbol("spot_ticker_24hr_mini.json"),
            "GET /api/v3/ticker/bookTicker": _one_symbol("spot_bookTicker.json"),
        }
    )
    h.adapter._settings = Settings.model_construct(market_data_bases=("BTC",))
    await h.adapter.connect()
    metas = await h.adapter.get_markets()
    assert metas and {m.base for m in metas} == {"BTC"}
    tickers = await h.adapter.get_tickers()
    assert {t.symbol for t in tickers} == {m.symbol for m in metas}
    perps = {h.adapter.to_venue_symbol(m.symbol) for m in metas if m.market_type == MarketType.PERP}
    for path in ("/fapi/v1/ticker/24hr", "/fapi/v1/ticker/bookTicker", "/fapi/v1/premiumIndex"):
        asked = [r.url.params.get("symbol") for r in h.requests(path)]
        assert set(asked) >= perps and None not in asked  # never the all-symbol call
    for path in ("/api/v3/ticker/24hr", "/api/v3/ticker/bookTicker"):
        for request in h.requests(path):
            assert all(name.startswith("BTC") for name in loads(request.url.params["symbols"]))
    assert h.adapter.stats.parse_errors == 0
