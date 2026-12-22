"""The Lighter adapter end to end, against recorded frames and responses (no network).

The real adapter code runs on a fake WebSocket (market_fakes.FakeWsConnector) and a mock
HTTP transport answering from tests/fixtures/lighter/. The monotonic clock is frozen and
moved by hand where a test needs time to pass (resync pacing, snapshot timeouts).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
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
from app.venues.common.backoff import Backoff
from app.venues.common.jsonparse import loads
from app.venues.common.transport import Transport
from app.venues.errors import (
    UnknownSymbolError,
    VenueDataError,
    VenueRateLimited,
    VenueUnavailable,
)
from app.venues.lighter import LighterAdapter
from app.venues.lighter.constants import APP_PING
from app.venues.lighter.parse import parse_markets
from app.venues.lighter.streams import ResampledCandles

LI = VenueId.LIGHTER
# A fixed wall clock just after the recording (status.json says 14:14:15 UTC).
FIXED_NOW = datetime(2026, 10, 10, 14, 14, 30, tzinfo=UTC)
PONG = '{"type":"pong"}'


def ms(moment: datetime) -> int:
    return (moment - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1)


def frames(name: str) -> list[str]:
    return [line for line in fixture_text("lighter", name).splitlines() if line]


class FakeMono:
    """A monotonic clock that only moves when the test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def json_rows(name: str) -> list[dict[str, Any]]:
    """Candle rows of a recorded response, as plain JSON (floats). Re-serialising them gives
    the recorded text back exactly (checked in test_fake_candle_server_is_exact)."""
    rows: list[dict[str, Any]] = json.loads(fixture_text("lighter", name))["c"]
    return rows


def candle_server(
    rows: dict[tuple[str, str], list[dict[str, Any]]],
) -> Callable[[httpx2.Request], httpx2.Response]:
    """Answers GET /api/v1/candles the way Lighter did on 2026-10-10: the newest
    max(count_back, bars in [start, end]) bars with t <= end_timestamp, at most 500."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        q = request.url.params
        bars = rows.get((q["market_id"], q["resolution"]), [])
        end, start, count = int(q["end_timestamp"]), int(q["start_timestamp"]), int(q["count_back"])
        eligible = [bar for bar in bars if bar["t"] <= end]
        in_window = sum(1 for bar in eligible if bar["t"] >= start)
        take = min(500, max(count, in_window))
        page = eligible[-take:] if take else []
        body = {"code": 200, "r": q["resolution"], "c": page}
        return httpx2.Response(200, text=json.dumps(body, separators=(",", ":")))

    return handler


RECORDED_CANDLES = {
    ("1", "1m"): json_rows("candles_btc_1m.json"),
    ("2", "1d"): json_rows("candles_sol_1d.json"),
}


@dataclass
class Harness:
    adapter: LighterAdapter
    connector: FakeWsConnector
    http: RecordingMockTransport
    mono: FakeMono
    books: list[OrderBook] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)
    candles: list[Candle] = field(default_factory=list)

    @property
    def ws(self) -> FakeWsConnection:
        return self.connector.connections[-1]

    def channel_messages(self, conn: FakeWsConnection | None = None) -> list[dict[str, Any]]:
        """Subscribe/unsubscribe messages sent on a connection (pings left out)."""
        sent = (conn or self.ws).sent_json()
        return [m for m in sent if m.get("type") in ("subscribe", "unsubscribe")]

    async def on_book(self, book: OrderBook) -> None:
        self.books.append(book)

    async def on_trade(self, trade: Trade) -> None:
        self.trades.append(trade)

    async def on_candle(self, candle: Candle) -> None:
        self.candles.append(candle)

    async def push(self, *lines: str) -> None:
        """Push frames and give the adapter's reader time to handle all of them."""
        for line in lines:
            self.ws.push(line)
        await wait_until(lambda: self.ws._frames.empty(), timeout_s=5.0)
        await asyncio.sleep(0.01)


def _prepared_connection() -> FakeWsConnection:
    conn = FakeWsConnection("")
    conn.answer_app_pings(APP_PING, PONG)
    return conn


Factory = Callable[..., Awaitable[Harness]]


@pytest.fixture
async def make() -> AsyncIterator[Factory]:
    built: list[Harness] = []

    async def _make(
        *,
        routes: dict[str, Any] | None = None,
        connect: bool = True,
        candles: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        snapshot_timeout_s: float = 10.0,
    ) -> Harness:
        connector = FakeWsConnector()
        for _ in range(3):  # the first connection and two reconnects answer app pings
            connector.prepare(_prepared_connection())
        all_routes: dict[str, Any] = {
            "GET /": fixture_text("lighter", "status.json"),
            "GET /api/v1/orderBookDetails": fixture_text("lighter", "orderBookDetails.json"),
            "GET /api/v1/candles": candle_server(candles or RECORDED_CANDLES),
        }
        all_routes.update(routes or {})
        http = mock_http(all_routes)
        mono = FakeMono()
        transport = Transport(
            http=http, ws_connect=connector, clock=lambda: FIXED_NOW, monotonic=mono
        )
        adapter = LighterAdapter(Settings(_env_file=None), transport=transport)
        adapter.link_backoff = Backoff(base_s=0.01, cap_s=0.05)
        adapter.maintenance_interval_s = 0.005
        adapter.snapshot_timeout_s = snapshot_timeout_s
        harness = Harness(adapter=adapter, connector=connector, http=http, mono=mono)
        built.append(harness)
        if connect:
            await adapter.connect()
        return harness

    yield _make
    for harness in built:
        await harness.adapter.close()


def sub(channel: str) -> dict[str, str]:
    return {"type": "subscribe", "channel": channel}


def unsub(channel: str) -> dict[str, str]:
    return {"type": "unsubscribe", "channel": channel}


# --------------------------------------------------------------------------- lifecycle


async def test_connect_reads_clock_and_markets_then_subscribes_tickers_first(make: Factory) -> None:
    h = await make()
    paths = [(r.method, r.url.path, dict(r.url.params)) for r in h.http.requests]
    assert paths == [
        ("GET", "/", {}),
        ("GET", "/api/v1/orderBookDetails", {"filter": "all"}),
    ]
    assert h.connector.urls == ["wss://mainnet.zklighter.elliot.ai/stream"]
    assert h.channel_messages() == [sub("market_stats/all"), sub("spot_market_stats/all")]
    assert h.adapter.status == AdapterStatus.READ_ONLY
    assert h.adapter.ticker_poll_interval_s == 2.0
    assert h.adapter.control_messages_per_min == 100  # half of 200 a minute per socket
    budget = await h.adapter.get_rate_limit_budget()
    assert (budget.limit, budget.remaining, budget.window_seconds) == (30, 28, 60)


async def test_markets_and_symbols(make: Factory) -> None:
    h = await make()
    metas = await h.adapter.get_markets()
    symbols = {meta.symbol for meta in metas}
    assert {"BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "LIT-PERP", "PRL-PERP"} <= symbols
    assert "VARIATIONAL-PERP" not in symbols and "SOL-USDC-PERP" not in symbols
    assert h.adapter.to_venue_symbol("PRL-PERP") == "PRL"
    assert h.adapter.to_venue_symbol("lit/usdc") == "LIT/USDC"
    assert h.adapter.from_venue_symbol("rhQQQ/USDC", "spot") == "RHQQQ/USDC"  # type: ignore[arg-type]
    meta = await h.adapter.get_market_meta("PRL-PERP")
    assert meta.tick_size == Decimal("0.0001")
    with pytest.raises(UnknownSymbolError, match=r"Unknown market XYZ-PERP on lighter."):
        await h.adapter.get_market_meta("XYZ-PERP")
    with pytest.raises(UnknownSymbolError):
        await h.adapter.subscribe_book("SOL-USDC-PERP", 50, h.on_book)


async def test_a_rate_limited_venue_raises(make: Factory) -> None:
    with pytest.raises(VenueRateLimited):
        await make(routes={"GET /": (405, "")})  # Lighter's rate-limit answer


async def test_connect_gives_up_when_the_socket_never_opens(make: Factory) -> None:
    h = await make(connect=False)
    h.connector.fail_next(1000)
    h.adapter.connect_timeout_s = 0.2
    with pytest.raises(VenueUnavailable, match=r"WebSocket did not connect within 0.2 s"):
        await h.adapter.connect()
    assert h.adapter.health().connected is False


async def test_close_is_idempotent_and_leaves_nothing_running(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_candles("SOL-PERP", Timeframe.W1, h.on_candle)
    await h.adapter.close()
    await h.adapter.close()
    assert h.adapter.health().connected is False
    names = {task.get_name() for task in asyncio.all_tasks()}
    assert not any(name.startswith(("lighter", "link:lighter")) for name in names)


async def test_subscriptions_made_before_connect_are_sent_on_open(make: Factory) -> None:
    h = await make(connect=False)
    await h.adapter.get_markets()  # markets known, socket not open yet
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)  # accepted while disconnected
    await h.adapter.subscribe_trades("PRL-PERP", h.on_trade)
    await h.adapter.connect()
    assert h.channel_messages() == [
        sub("market_stats/all"),
        sub("spot_market_stats/all"),
        sub("order_book/1"),
        sub("trade/4097"),
    ]


async def test_reconnect_after_close(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    await h.adapter.close()
    await h.adapter.connect()  # safe again after close(); the registry is re-sent
    assert len(h.connector.connections) == 2
    assert sub("order_book/1") in h.channel_messages(h.connector.connections[1])


async def test_trading_is_refused_without_io() -> None:
    adapter = LighterAdapter(Settings(_env_file=None))  # the real transport: never used
    order = OrderRequest(
        client_id="1",
        venue=LI,
        account="main",
        symbol="SOL-PERP",
        side=Side.BUY,
        price=Decimal("100"),
        size=Decimal("1"),
    )
    with pytest.raises(OrderRejectedLocally) as refused:
        await adapter.place_order(order)
    assert refused.value.errors == [MSG_TRADING_NOT_ENABLED]
    with pytest.raises(NotImplementedError, match=r"Lighter: cancel_order is not implemented yet"):
        await adapter.cancel_order("SOL-PERP", client_id="1")


# --------------------------------------------------------------------------- health


async def test_app_ping_pong_and_heard(make: Factory) -> None:
    h = await make()
    await wait_until(lambda: h.adapter.link_health()[0].latency_ms is not None)
    health = h.adapter.health()
    assert health.connected is True
    assert health.last_heard_at == FIXED_NOW  # the pong counted as heard
    assert health.latency_ms is not None and health.latency_ms >= 0
    assert [link.name for link in h.adapter.link_health()] == ["ws"]


async def test_server_ping_is_answered_and_shutdown_reconnects(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    first = h.ws
    server_ping, shutdown = frames("synthetic/ws_control.jsonl")
    await h.push(server_ping)
    assert {"type": "pong"} in first.sent_json()
    first.push(shutdown)
    second = await h.connector.wait_for_connection(1)
    await wait_until(lambda: h.adapter.health().connected and len(h.channel_messages(second)) == 3)
    # A fresh connection: tickers first, then every registered stream, books from scratch.
    assert h.channel_messages(second) == [
        sub("market_stats/all"),
        sub("spot_market_stats/all"),
        sub("order_book/1"),
    ]
    assert h.adapter.link_health()[0].reconnects == 1
    await h.push(frames("ws_order_book_btc.jsonl")[0])
    assert len(h.books) == 1  # the new snapshot publishes


async def test_greeting_and_venue_errors_are_harmless(make: Factory) -> None:
    h = await make()
    await h.push(*frames("ws_session_start.jsonl"), *frames("ws_errors.jsonl"))
    assert h.adapter.health().connected is True
    assert h.adapter.stats.last_error == "venue error 30005: Invalid Channel: (marketId)"


# --------------------------------------------------------------------------- books


def oracle_book(lines: list[str], depth: int = 50) -> tuple[list[Any], list[Any]]:
    """An independent replay of recorded book frames with plain dicts."""
    bids: dict[Decimal, Decimal] = {}
    asks: dict[Decimal, Decimal] = {}
    for line in lines:
        message = json.loads(line)
        book = message["order_book"]
        if message["type"] == "subscribed/order_book":
            bids.clear()
            asks.clear()
        for side, levels in ((bids, book["bids"]), (asks, book["asks"])):
            for level in levels:
                price, size = Decimal(level["price"]), Decimal(level["size"])
                if size == 0:
                    side.pop(price, None)
                else:
                    side[price] = size
    top_bids = sorted(bids.items(), reverse=True)[:depth]
    top_asks = sorted(asks.items())[:depth]
    return top_bids, top_asks


def levels(book: OrderBook) -> tuple[list[Any], list[Any]]:
    return [(lv.price, lv.size) for lv in book.bids], [(lv.price, lv.size) for lv in book.asks]


async def test_recorded_snapshot_and_diffs_give_the_expected_book(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    assert h.channel_messages()[-1] == sub("order_book/1")
    recorded = frames("ws_order_book_btc.jsonl")
    await h.push(recorded[0])
    snapshot = h.books[0]
    assert snapshot.seq == 24285196413  # the snapshot's nonce
    assert snapshot.ts == datetime(2026, 10, 10, 14, 14, 16, 454643, tzinfo=UTC)  # microseconds
    assert snapshot.received_at == FIXED_NOW
    assert levels(snapshot) == oracle_book(recorded[:1])
    assert len(snapshot.bids) == len(snapshot.asks) == 50  # the hub's depth, of ~1500 levels

    await h.push(*recorded[1:])
    assert len(h.books) == len(recorded)  # every applied message is published
    assert levels(h.books[-1]) == oracle_book(recorded)
    assert h.books[-1].seq == json.loads(recorded[-1])["order_book"]["nonce"]
    assert all(b.bids[0].price < b.asks[0].price for b in h.books)  # never crossed
    assert h.adapter.stats.resyncs == {}


async def test_a_gap_resyncs_and_nothing_is_published_while_syncing(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    recorded = frames("ws_order_book_btc.jsonl")
    await h.push(*recorded[:11])
    assert len(h.books) == 11
    before = len(h.channel_messages())
    await h.push(recorded[12])  # recorded[11] is missing: begin_nonce != last nonce
    assert h.channel_messages()[before:] == [unsub("order_book/1"), sub("order_book/1")]
    assert h.adapter.stats.resyncs == {"BTC-PERP": 1}
    await h.push(*recorded[13:30])  # late updates of the old subscription
    assert len(h.books) == 11  # nothing published while syncing
    await h.push(recorded[0])  # the fresh snapshot
    assert len(h.books) == 12
    assert levels(h.books[-1]) == oracle_book(recorded[:1])


async def test_synthetic_gap_after_a_valid_diff(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 5, h.on_book)
    snapshot, diff, gap = frames("synthetic/order_book_gap.jsonl")
    await h.push(snapshot, diff)
    assert levels(h.books[-1]) == (
        [
            (Decimal("82749.5"), Decimal("0.10000")),
            (Decimal("82749.0"), Decimal("0.40000")),
            (Decimal("82748.0"), Decimal("2.00000")),
        ],
        [(Decimal("82751.0"), Decimal("1.00000"))],  # 82750.0 was deleted by size "0.00000"
    )
    await h.push(gap)  # begin_nonce 107, but the last nonce was 105
    assert len(h.books) == 2
    assert h.adapter.stats.resyncs == {"BTC-PERP": 1}


async def test_a_crossed_snapshot_is_never_published(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    crossed, late_update = frames("synthetic/order_book_crossed.jsonl")
    before = len(h.channel_messages())
    await h.push(crossed, late_update)
    assert h.books == []
    assert h.channel_messages()[before:] == [unsub("order_book/1"), sub("order_book/1")]
    assert h.adapter.stats.resyncs == {"BTC-PERP": 1}


async def test_resyncs_are_paced_by_the_guard(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    snapshot, _diff, gap = frames("synthetic/order_book_gap.jsonl")
    await h.push(snapshot, gap)  # first gap: resynced at once
    sent = len(h.channel_messages())
    await h.push(snapshot, gap)  # second gap within 2 s: postponed
    assert len(h.channel_messages()) == sent
    assert h.adapter.stats.resyncs == {"BTC-PERP": 2}
    h.mono.advance(2.1)  # the guard's minimum interval has passed
    await wait_until(lambda: len(h.channel_messages()) == sent + 2)
    assert h.channel_messages()[sent:] == [unsub("order_book/1"), sub("order_book/1")]


async def test_a_book_without_a_snapshot_is_resubscribed(make: Factory) -> None:
    # Lighter's error frames name no channel (observed), so a refused subscribe shows up as
    # a snapshot that never comes.
    h = await make(snapshot_timeout_s=1.0)
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    sent = len(h.channel_messages())
    h.mono.advance(1.1)
    await wait_until(lambda: len(h.channel_messages()) == sent + 2)
    assert h.channel_messages()[sent:] == [unsub("order_book/1"), sub("order_book/1")]
    assert h.adapter.stats.resyncs == {"BTC-PERP": 1}


async def test_unsubscribe_book_stops_publishing(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    await h.adapter.unsubscribe("btc-perp", "book")
    assert h.channel_messages()[-1] == unsub("order_book/1")
    await h.push(frames("ws_order_book_btc.jsonl")[0])
    assert h.books == []
    with pytest.raises(ValueError):
        await h.adapter.unsubscribe("BTC-PERP", "book", timeframe=Timeframe.M1)


# --------------------------------------------------------------------------- trades


async def test_trades_replay_is_published_oldest_first_once(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_trades("BTC-PERP", h.on_trade)
    assert h.channel_messages()[-1] == sub("trade/1")
    recorded = frames("ws_trade_btc.jsonl")
    await h.push(recorded[0])  # the subscribe answer: 50 trades + 38 liquidations
    assert len(h.trades) == 88
    keys = [(t.ts, int(t.trade_id or 0)) for t in h.trades]
    assert keys == sorted(keys)  # the venue lists newest first; we publish oldest first
    await h.push(recorded[0])  # the same replay again (as after a reconnect)
    assert len(h.trades) == 88
    await h.push(*recorded[1:])
    rows = {
        row["trade_id_str"]: row
        for line in recorded
        for row in json.loads(line)["trades"] + json.loads(line)["liquidation_trades"]
    }
    assert {t.trade_id for t in h.trades} == set(rows)
    assert len(h.trades) == len(rows)  # each id exactly once
    for trade in h.trades:  # the taker side: a maker ask means the taker bought
        assert trade.side == (Side.BUY if rows[trade.trade_id or ""]["is_maker_ask"] else Side.SELL)


# --------------------------------------------------------------------------- live candles


async def test_live_candle_closes_exactly_once_at_the_rollover(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, h.on_candle)
    assert h.channel_messages()[-1] == sub("candle/1/1m")
    recorded = frames("ws_candle_btc_1m.jsonl")
    await h.push(*recorded)
    closed = [c for c in h.candles if c.closed]
    assert len(closed) == 1  # the recording crosses one minute boundary
    rollover = loads(recorded[56])  # the frame that carries both bars
    old_row = rollover["candles"][0]
    assert closed[0].open_time == datetime(2026, 10, 10, 14, 14, tzinfo=UTC)
    assert closed[0].close == old_row["c"] and closed[0].high == old_row["h"]
    assert closed[0].volume == Decimal(old_row["v"]).quantize(Decimal("0.00001"), ROUND_HALF_EVEN)
    after = h.candles[h.candles.index(closed[0]) + 1 :]
    assert after and all(c.open_time.minute == 15 and not c.closed for c in after)


async def test_a_later_bar_alone_closes_the_previous_one(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, h.on_candle)
    recorded = frames("ws_candle_btc_1m.jsonl")
    await h.push(*recorded)
    last = h.candles[-1]
    later = (
        '{"candles":[{"t":1791641760000,"o":82749.5,"h":82749.5,"l":82749.5,"c":82749.5,'
        '"v":0.001,"V":82.7,"i":1}],"channel":"candle:1:1m","timestamp":1791641760100,'
        '"type":"update/candle"}'
    )
    await h.push(later)
    assert h.candles[-2] == last.evolve(closed=True)  # our last view of it is final
    assert h.candles[-1].open_time == datetime(2026, 10, 10, 14, 16, tzinfo=UTC)
    assert sum(1 for c in h.candles if c.closed) == 2


def _day_rows() -> dict[datetime, dict[str, Decimal]]:
    rows = loads(fixture_text("lighter", "candles_sol_1d.json"))["c"]
    return {datetime.fromtimestamp(row["t"] // 1000, UTC): row for row in rows}


def _q(value: Any) -> Decimal:
    return Decimal(value).quantize(Decimal("0.001"), ROUND_HALF_EVEN)  # SOL tick and lot


def expected_bar(days: list[dict[str, Any]]) -> tuple[Decimal, ...]:
    return (
        _q(days[0]["o"]),
        max(_q(d["h"]) for d in days),
        min(_q(d["l"]) for d in days),
        _q(days[-1]["c"]),
        sum((_q(d.get("v", 0)) for d in days), Decimal(0)),
    )


def ohlcv(candle: Candle) -> tuple[Decimal, ...]:
    return candle.open, candle.high, candle.low, candle.close, candle.volume


async def test_live_weekly_bar_is_seeded_updated_and_closed_once(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_candles("SOL-PERP", Timeframe.W1, h.on_candle)
    assert h.channel_messages()[-1] == sub("candle/2/1d")
    await wait_until(lambda: len(h.candles) == 1)  # the REST seed of the current week
    seed_request = h.http.requests[-1]
    assert seed_request.url.params["resolution"] == "1d"
    assert seed_request.url.params["count_back"] == "8"
    monday = datetime(2026, 10, 5, tzinfo=UTC)
    week = [row for day, row in sorted(_day_rows().items()) if day >= monday]
    assert len(week) == 6  # Monday to Saturday 2026-10-10
    first = h.candles[0]
    assert (first.open_time, first.timeframe, first.closed) == (monday, Timeframe.W1, False)
    assert ohlcv(first) == expected_bar(week)

    live = frames("ws_candle_sol_1d.jsonl")  # today's live 1d bar
    await h.push(*live)
    today = loads(live[-1])["candles"][-1]
    assert len(h.candles) == 1 + len(live)
    assert ohlcv(h.candles[-1]) == expected_bar([*week[:-1], today])
    assert not any(c.closed for c in h.candles)

    # Sunday's final bar and Monday's first bar in one message: the week closes once.
    (rollover,) = frames("synthetic/candle_sol_1d_week_rollover.jsonl")
    sunday, next_monday = loads(rollover)["candles"]
    await h.push(rollover)
    closed = [c for c in h.candles if c.closed]
    assert len(closed) == 1
    assert closed[0].open_time == monday
    assert ohlcv(closed[0]) == expected_bar([*week[:-1], today, sunday])
    assert h.candles[-1].open_time == datetime(2026, 10, 12, tzinfo=UTC)
    assert ohlcv(h.candles[-1]) == expected_bar([next_monday])
    assert h.candles[-1].closed is False


async def test_shared_candle_channel_is_released_by_the_last_user(make: Factory) -> None:
    h = await make()
    await h.adapter.subscribe_candles("SOL-PERP", Timeframe.D1, h.on_candle)
    await h.adapter.subscribe_candles("SOL-PERP", Timeframe.W1, h.on_candle)
    assert h.channel_messages().count(sub("candle/2/1d")) == 1  # one venue channel
    await h.adapter.unsubscribe("SOL-PERP", "candles", timeframe=Timeframe.W1)
    assert unsub("candle/2/1d") not in h.channel_messages()  # 1d still uses it
    await h.adapter.unsubscribe("SOL-PERP", "candles", timeframe=Timeframe.D1)
    assert h.channel_messages()[-1] == unsub("candle/2/1d")


# --------------------------------------------------------------------------- REST candles


async def test_fake_candle_server_is_exact() -> None:
    for name in ("candles_btc_1m.json", "candles_sol_1d.json"):
        text = fixture_text("lighter", name)
        assert json.dumps(json.loads(text), separators=(",", ":")) == text


async def test_rest_candles_closed_by_the_venue_clock(make: Factory) -> None:
    h = await make()
    candles = await h.adapter.get_candles("BTC-PERP", Timeframe.M1, limit=100)
    request = h.http.requests[-1]
    assert request.url.path == "/api/v1/candles"
    assert dict(request.url.params) == {
        "market_id": "1",
        "resolution": "1m",
        "start_timestamp": str(ms(FIXED_NOW) + 60_000 - 100 * 60_000),
        "end_timestamp": str(ms(FIXED_NOW) + 60_000),
        "count_back": "100",
    }
    assert len(candles) == 100
    times = [c.open_time for c in candles]
    assert times == sorted(set(times))
    # The venue clock reads 14:14:15 (status.json): the 14:14 bar is still forming.
    assert candles[-1].open_time == datetime(2026, 10, 10, 14, 14, tzinfo=UTC)
    assert candles[-1].closed is False
    assert all(c.closed for c in candles[:-1])


async def test_rest_candles_without_a_venue_clock_leave_only_the_newest_open(
    make: Factory,
) -> None:
    h = await make(connect=False)
    await h.adapter.get_markets()  # no GET / and no frames: the venue clock is unknown
    candles = await h.adapter.get_candles("BTC-PERP", Timeframe.M1, limit=5)
    assert [c.closed for c in candles] == [True, True, True, True, False]


def synthetic_minutes(count: int) -> list[dict[str, Any]]:
    start = ms(datetime(2026, 10, 9, tzinfo=UTC))
    return [
        {"t": start + i * 60_000, "o": 100.5, "h": 101.5, "l": 99.5, "c": 100.5, "v": 1.25}
        for i in range(count)
    ]


async def test_rest_candles_page_backwards(make: Factory) -> None:
    rows = synthetic_minutes(1200)
    h = await make(candles={("1", "1m"): rows})
    before = len(h.http.requests)
    candles = await h.adapter.get_candles("BTC-PERP", Timeframe.M1, limit=1000)
    pages = h.http.requests[before:]
    assert [p.url.params["count_back"] for p in pages] == ["500", "500"]
    oldest_first_page = rows[-500]["t"]
    assert pages[1].url.params["end_timestamp"] == str(oldest_first_page - 1)
    assert [ms(c.open_time) for c in candles] == [row["t"] for row in rows[-1000:]]


async def test_rest_candles_stop_at_the_start_of_history(make: Factory) -> None:
    rows = synthetic_minutes(700)
    h = await make(candles={("1", "1m"): rows})
    before = len(h.http.requests)
    candles = await h.adapter.get_candles("BTC-PERP", Timeframe.M1, limit=1000)
    assert len(h.http.requests) - before == 2  # 500, then 200 (fewer than asked: the start)
    assert len(candles) == 700


async def test_rest_candles_before_end(make: Factory) -> None:
    h = await make()
    rows = RECORDED_CANDLES[("1", "1m")]
    end = datetime.fromtimestamp(rows[300]["t"] // 1000, UTC)
    candles = await h.adapter.get_candles("BTC-PERP", Timeframe.M1, end=end, limit=50)
    assert h.http.requests[-1].url.params["end_timestamp"] == str(ms(end) - 1)
    assert len(candles) == 50
    assert all(c.open_time < end for c in candles)
    assert candles[-1].open_time == end - timedelta(minutes=1)


async def test_rest_candle_arguments(make: Factory) -> None:
    h = await make()
    for limit in (0, 1001):
        with pytest.raises(ValueError, match="limit must be 1 to 1000"):
            await h.adapter.get_candles("BTC-PERP", Timeframe.M1, limit=limit)
    with pytest.raises(UnknownSymbolError):
        await h.adapter.get_candles("NOPE-PERP", Timeframe.M1)


async def test_rest_weekly_bars_are_resampled_from_days(make: Factory) -> None:
    h = await make()
    bars = await h.adapter.get_candles("SOL-PERP", Timeframe.W1, limit=10)
    request = h.http.requests[-1]
    assert (request.url.params["resolution"], request.url.params["count_back"]) == ("1d", "77")
    assert len(bars) == 10
    days = _day_rows()
    for bar in bars:
        assert bar.open_time.weekday() == 0  # ISO weeks: Monday 00:00 UTC
        members = [
            days[d] for d in sorted(days) if bar.open_time <= d < bar.open_time + timedelta(days=7)
        ]
        assert ohlcv(bar) == expected_bar(members)
    assert bars[-1].open_time == datetime(2026, 10, 5, tzinfo=UTC)
    assert bars[-1].closed is False  # the venue clock is Saturday 10-10
    assert all(bar.closed for bar in bars[:-1])


async def test_rest_three_day_bars_use_epoch_alignment(make: Factory) -> None:
    h = await make()
    bars = await h.adapter.get_candles("SOL-PERP", Timeframe.D3, limit=5)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    assert all((bar.open_time - epoch).days % 3 == 0 for bar in bars)
    assert bars[-1].open_time == datetime(2026, 10, 10, tzinfo=UTC)  # 20736 days: a 3d start
    assert ohlcv(bars[-1]) == expected_bar([_day_rows()[datetime(2026, 10, 10, tzinfo=UTC)]])
    assert bars[-1].closed is False and all(bar.closed for bar in bars[:-1])


async def test_rest_weekly_bars_before_end_use_whole_weeks(make: Factory) -> None:
    h = await make()
    end = datetime(2026, 9, 30, 12, tzinfo=UTC)  # a Wednesday
    bars = await h.adapter.get_candles("SOL-PERP", Timeframe.W1, end=end, limit=3)
    # The days are fetched up to the end of the week holding `end` (Monday 10-05) ...
    assert h.http.requests[-1].url.params["end_timestamp"] == str(
        ms(datetime(2026, 10, 5, tzinfo=UTC)) - 1
    )
    # ... so the last bar (the week of 09-28, opened before `end`) has all seven days.
    days = _day_rows()
    week = [days[datetime(2026, 9, 28, tzinfo=UTC) + timedelta(days=i)] for i in range(7)]
    assert bars[-1].open_time == datetime(2026, 9, 28, tzinfo=UTC)
    assert ohlcv(bars[-1]) == expected_bar(week)
    assert all(bar.open_time < end for bar in bars)


# --------------------------------------------------------------------------- tickers & funding


async def test_tickers_from_the_stats_channels(make: Factory) -> None:
    h = await make()
    assert await h.adapter.get_tickers() == []
    with pytest.raises(VenueDataError):
        await h.adapter.get_funding("PRL-PERP")  # no market_stats row yet
    perp_frames = frames("ws_market_stats.jsonl")
    await h.push(*perp_frames, *frames("ws_spot_market_stats.jsonl"))
    tickers = {t.symbol: t for t in await h.adapter.get_tickers()}
    assert {"BTC-PERP", "PRL-PERP", "SOL-PERP", "LIT/USDC", "ETH/USDC"} <= set(tickers)
    assert "VARIATIONAL-PERP" not in tickers  # force reduce-only: not a listed market
    prl = await h.adapter.get_funding("PRL-PERP")
    assert (prl.rate, prl.interval_hours, prl.unit_confirmed) == (Decimal("0.000012"), 1, False)
    assert tickers["LIT/USDC"].funding is None
    # Updates carry only the markets that changed; BTC shows its newest row.
    newest_btc = [json.loads(f)["market_stats"]["1"] for f in perp_frames if '"1":{' in f][-1]
    assert tickers["BTC-PERP"].bid == Decimal(newest_btc["best_bid_price"])
    assert tickers["BTC-PERP"].ts == datetime.fromtimestamp(
        json.loads([f for f in perp_frames if '"1":{' in f][-1])["timestamp"] / 1000, UTC
    )
    with pytest.raises(ValueError, match="LIT/USDC is a spot market: only perps have funding"):
        await h.adapter.get_funding("LIT/USDC")


async def test_a_bad_stats_row_is_counted_and_dropped(make: Factory) -> None:
    h = await make()
    await h.push(frames("ws_market_stats.jsonl")[0])
    assert any(t.symbol == "BTC-PERP" for t in await h.adapter.get_tickers())
    bad = (
        '{"channel":"market_stats:all","market_stats":{"1":{"market_id":1,'
        '"best_bid_price":"1e400"}},"timestamp":1791641660000,"type":"update/market_stats"}'
    )
    await h.push(bad)
    assert h.adapter.stats.parse_errors == 1
    assert not any(t.symbol == "BTC-PERP" for t in await h.adapter.get_tickers())


# --------------------------------------------------------------------------- dead feeds


async def test_tickers_are_never_served_from_a_dead_link(make: Factory) -> None:
    h = await make()
    await h.push(*frames("ws_market_stats.jsonl"))
    assert any(t.symbol == "BTC-PERP" for t in await h.adapter.get_tickers())
    h.connector.fail_next(10_000)  # the venue is gone: every reconnect fails
    h.ws.close_from_server(1006, "gone")
    await wait_until(lambda: not h.adapter.health().connected)
    with pytest.raises(VenueUnavailable, match="the WebSocket that feeds tickers is not connected"):
        await h.adapter.get_tickers()
    with pytest.raises(VenueUnavailable, match="not connected"):
        await h.adapter.get_funding("BTC-PERP")


async def test_the_ticker_cache_starts_over_on_every_connection(make: Factory) -> None:
    h = await make()
    await h.push(*frames("ws_market_stats.jsonl"))
    assert (await h.adapter.get_funding("PRL-PERP")).rate == Decimal("0.000012")
    h.ws.push(frames("synthetic/ws_control.jsonl")[1])  # the venue's shutdown notice
    second = await h.connector.wait_for_connection(1)
    await wait_until(lambda: h.adapter.health().connected and len(h.channel_messages(second)) >= 2)
    # Rows from the old connection are gone; the new subscribe answer lists every market.
    assert await h.adapter.get_tickers() == []
    with pytest.raises(VenueDataError):
        await h.adapter.get_funding("PRL-PERP")
    await h.push(frames("ws_market_stats.jsonl")[0])
    assert any(t.symbol == "PRL-PERP" for t in await h.adapter.get_tickers())


async def test_a_silent_ticker_channel_serves_no_rows(make: Factory) -> None:
    h = await make()
    assert h.adapter.stats_silent_s == 60.0  # perps update about every second
    h.adapter.stats_silent_s = 4.0  # short here: the link itself dies after 10 s of silence
    spot = frames("ws_spot_market_stats.jsonl")
    await h.push(*frames("ws_market_stats.jsonl"), *spot[:2])
    symbols = {t.symbol for t in await h.adapter.get_tickers()}
    assert "BTC-PERP" in symbols and "LIT/USDC" in symbols
    h.mono.advance(3)
    await h.push(spot[2])  # spot keeps talking ...
    h.mono.advance(2)  # ... the perp channel has been silent for 5 s
    await h.push(spot[3])
    symbols = {t.symbol for t in await h.adapter.get_tickers()}
    assert "LIT/USDC" in symbols and "BTC-PERP" not in symbols
    with pytest.raises(VenueDataError, match="no live market_stats funding"):
        await h.adapter.get_funding("BTC-PERP")
    h.mono.advance(5)
    await h.push('{"type":"pong"}')  # the link itself is alive, both channels are silent
    with pytest.raises(VenueUnavailable, match="no market_stats update for 4 s"):
        await h.adapter.get_tickers()


async def test_book_resets_are_signalled_to_the_hub(make: Factory) -> None:
    h = await make()
    resets: list[str] = []
    h.adapter.set_book_reset_listener(resets.append)
    await h.adapter.subscribe_book("BTC-PERP", 50, h.on_book)
    snapshot, _diff, gap = frames("synthetic/order_book_gap.jsonl")
    await h.push(snapshot)
    assert resets == []
    await h.push(gap)  # a sequence gap: the published book is no longer the venue's
    assert resets == ["BTC-PERP"]
    h.ws.push(frames("synthetic/ws_control.jsonl")[1])  # reconnect: every book starts over
    await h.connector.wait_for_connection(1)
    await wait_until(lambda: resets == ["BTC-PERP", "BTC-PERP"])


# --------------------------------------------------------------------------- reconnects


LATER_1416 = (
    '{"candles":[{"t":1791641760000,"o":82749.5,"h":82749.5,"l":82749.5,"c":82749.5,'
    '"v":0.001,"V":82.7,"i":1}],"channel":"candle:1:1m","timestamp":1791641760100,'
    '"type":"subscribed/candle"}'
)
LATER_1417 = (
    '{"candles":[{"t":1791641820000,"o":82751.0,"h":82751.0,"l":82751.0,"c":82751.0,'
    '"v":0.002,"V":165.5,"i":2}],"channel":"candle:1:1m","timestamp":1791641820100,'
    '"type":"update/candle"}'
)


async def reconnect(h: Harness, channel: str) -> FakeWsConnection:
    """The venue restarts (shutdown notice); wait until ``channel`` is subscribed again."""
    index = len(h.connector.connections)
    h.ws.push(frames("synthetic/ws_control.jsonl")[1])
    conn = await h.connector.wait_for_connection(index)
    await wait_until(lambda: h.adapter.health().connected and sub(channel) in h.channel_messages())
    return conn


async def test_a_bar_seen_before_a_reconnect_is_never_closed_with_stale_values(
    make: Factory,
) -> None:
    h = await make()
    await h.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, h.on_candle)
    await h.push(frames("ws_candle_btc_1m.jsonl")[0])  # the 14:14 bar as first seen
    await reconnect(h, "candle/1/1m")  # updates of the 14:14 bar are missed meanwhile
    # The new subscribe answer carries only the venue's CURRENT bar (14:16).
    await h.push(LATER_1416)
    assert not any(c.closed for c in h.candles)  # 14:14 is never finalised from old values
    assert (h.candles[-1].open_time, h.candles[-1].closed) == (
        datetime(2026, 10, 10, 14, 16, tzinfo=UTC),
        False,
    )
    await h.push(LATER_1417)  # from here on, the venue's rollovers close bars as usual
    closed = [c for c in h.candles if c.closed]
    assert [c.open_time for c in closed] == [datetime(2026, 10, 10, 14, 16, tzinfo=UTC)]


async def test_a_bar_the_venue_sends_again_after_a_reconnect_closes_normally(
    make: Factory,
) -> None:
    h = await make()
    await h.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, h.on_candle)
    recorded = frames("ws_candle_btc_1m.jsonl")
    await h.push(recorded[0])
    await reconnect(h, "candle/1/1m")
    await h.push(*recorded[1:])  # the venue's own updates of 14:14, then the rollover
    closed = [c for c in h.candles if c.closed]
    old_row = loads(recorded[56])["candles"][0]
    assert len(closed) == 1 and closed[0].open_time == datetime(2026, 10, 10, 14, 14, tzinfo=UTC)
    assert closed[0].close == old_row["c"]  # the venue's final values, not our old view


async def test_a_weekly_bucket_is_never_closed_from_days_seen_before_a_reconnect() -> None:
    markets = {
        m.symbol: m
        for m in parse_markets(loads(fixture_text("lighter", "orderBookDetails.json"))).markets
    }
    published: list[Candle] = []

    async def collect(candle: Candle) -> None:
        published.append(candle)

    stream = ResampledCandles(market=markets["SOL-PERP"], timeframe=Timeframe.W1, handler=collect)

    def day(when: datetime, close: str) -> Candle:
        price = Decimal(close)
        return Candle(
            venue=LI,
            symbol="SOL-PERP",
            timeframe=Timeframe.D1,
            open_time=when,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=Decimal("1"),
            closed=False,
        )

    monday = datetime(2026, 10, 5, tzinfo=UTC)
    for offset in range(3):  # Monday to Wednesday, live from the bucket's first day
        await stream.on_rows([day(monday + timedelta(days=offset), "100")])
    assert published and not any(c.closed for c in published)
    stream.restart()  # a reconnect: Thursday to Sunday were missed
    count = len(published)
    await stream.on_rows([day(datetime(2026, 10, 12, tzinfo=UTC), "120")])  # next Monday
    assert not any(c.closed for c in published)  # the old week is not finalised from old days
    assert published[count:] and published[-1].open_time == datetime(2026, 10, 12, tzinfo=UTC)
    # With the REST seed (the venue's final days) in place, a rollover closes the week again.
    stream.restart()
    await stream.seed(
        [day(datetime(2026, 10, 12, tzinfo=UTC) + timedelta(days=i), "121") for i in range(2)]
    )
    await stream.on_rows([day(datetime(2026, 10, 19, tzinfo=UTC), "130")])
    (closed,) = [c for c in published if c.closed]
    assert closed.open_time == datetime(2026, 10, 12, tzinfo=UTC) and closed.close == Decimal("121")


async def test_market_data_bases_subscribe_only_those_markets_stats(make: Factory) -> None:
    h = await make(connect=False)
    h.adapter._settings = Settings(_env_file=None, market_data_bases="BTC")
    await h.adapter.connect()
    metas = await h.adapter.get_markets()
    assert metas and {m.base for m in metas} == {"BTC"}
    expected = [
        sub(
            f"{'spot_market_stats' if m.market_type == MarketType.SPOT else 'market_stats'}"
            f"/{h.adapter._markets[m.symbol].market_id}"
        )
        for m in sorted(metas, key=lambda m: h.adapter._markets[m.symbol].market_id)
    ]
    assert h.channel_messages() == expected
    assert sub("market_stats/all") not in h.channel_messages()
