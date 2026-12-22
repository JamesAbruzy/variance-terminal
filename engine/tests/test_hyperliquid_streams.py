"""HyperliquidAdapter's WebSocket side: recorded frames replayed through a fake socket.

The real adapter and the real ``WsLink`` run; only the socket (``FakeWsConnector``) and
``POST /info`` (recorded metadata) are fakes, so nothing touches the network (D-066).

A "drain" pushes a marker error frame and waits until the adapter has handled it: frames are
handled in arrival order, so everything pushed before the marker has been handled too, and a
test can assert that something was NOT published.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from market_fakes import FakeWsConnection, FakeWsConnector, fixture_text, mock_http, wait_until

from app.api.schemas import WsBook
from app.core.config import Settings
from app.domain.enums import Side, Timeframe, TradingMode, VenueId
from app.domain.models import Candle, OrderBook, Trade
from app.engine.market_data import hub as hub_module
from app.engine.market_data.config import HubConfig
from app.engine.market_data.hub import MarketDataHub
from app.engine.market_data.streams import StreamKey
from app.engine.state import EngineState
from app.venues.common.jsonparse import ms_to_dt
from app.venues.common.transport import Transport
from app.venues.errors import UnknownSymbolError
from app.venues.hyperliquid import HyperliquidAdapter
from app.venues.hyperliquid.constants import APP_PING, GREETING, WS_URL

HL = VenueId.HYPERLIQUID
NOW = datetime(2026, 10, 10, 14, 10, 16, tzinfo=UTC)
PONG = '{"channel":"pong"}'
_markers = itertools.count()


class Mono:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


class FakeInfo:
    """``POST /info`` for the metadata calls; ``perp`` may be swapped for a changed list."""

    def __init__(self) -> None:
        self.perp = fixture_text("hyperliquid", "metaAndAssetCtxs.json")
        self.spot = fixture_text("hyperliquid", "spotMetaAndAssetCtxs.json")
        self.http = mock_http({"POST /info": self._answer})

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
        kind = json.loads(request.content)["type"]
        return httpx2.Response(200, text=self.perp if kind == "metaAndAssetCtxs" else self.spot)


class Sink:
    """A hub-like handler: records what the adapter publishes, in order."""

    def __init__(self) -> None:
        self.items: list[Any] = []

    async def __call__(self, item: Any) -> None:
        self.items.append(item)


class Venue:
    """One adapter wired to fakes. ``conn(i)`` is the i-th socket it opened."""

    def __init__(self, mono: Mono | None = None) -> None:
        self.info = FakeInfo()
        self.mono = mono or Mono()
        self.connector = FakeWsConnector()
        transport = Transport(
            http=self.info.http,
            ws_connect=self.connector,
            clock=lambda: NOW,
            monotonic=self.mono,
            random=lambda: 0.0,  # shortest backoff jitter: reconnects take ~0.4 s
        )
        self.adapter = HyperliquidAdapter(Settings(_env_file=None), transport=transport)

    def prepare(self, *frames: str) -> FakeWsConnection:
        """The next socket: answers app pings, and receives ``frames`` first."""
        conn = FakeWsConnection(WS_URL)
        conn.answer_app_pings(APP_PING, PONG)
        conn.push_many(frames)
        self.connector.prepare(conn)
        return conn

    async def connect(self, *first_frames: str) -> FakeWsConnection:
        index = len(self.connector.connections)
        self.prepare(*first_frames)
        await self.adapter.connect()
        conn = await self.connector.wait_for_connection(index)
        await wait_until(lambda: self.adapter.health().connected)
        return conn

    async def reconnect(self, conn: FakeWsConnection) -> FakeWsConnection:
        index = len(self.connector.connections)
        self.prepare()
        conn.close_from_server(1001, "going away")
        new = await self.connector.wait_for_connection(index, timeout_s=5.0)
        await wait_until(lambda: self.adapter.health().connected, timeout_s=5.0)
        return new

    async def drain(self, conn: FakeWsConnection) -> None:
        marker = f"drain-{next(_markers)}"
        conn.push_json({"channel": "error", "data": marker})
        await wait_until(lambda: self.adapter.stats.last_error == f"venue error: {marker}")


@pytest.fixture
async def venue() -> AsyncIterator[Venue]:
    made = Venue()
    try:
        yield made
    finally:
        await made.adapter.close()


def lines(name: str) -> list[str]:
    return [line for line in fixture_text("hyperliquid", name).splitlines() if line]


def first_btc_book() -> str:
    return next(line for line in lines("ws_book.jsonl") if '"l2Book","data":{"coin":"BTC"' in line)


def subscribes(conn: FakeWsConnection) -> list[dict[str, Any]]:
    return [m["subscription"] for m in conn.sent_json() if m.get("method") == "subscribe"]


def recorded(name: str, channel: str, coin: str | None = None) -> list[dict[str, Any]]:
    found = [json.loads(line) for line in lines(name)]
    found = [f for f in found if f.get("channel") == channel]
    return [f for f in found if coin is None or f["data"]["coin"] == coin]


# --------------------------------------------------------------------------- the link


async def test_one_link_pings_and_measures_its_latency(venue: Venue) -> None:
    conn = await venue.connect()
    assert venue.connector.urls == [WS_URL]
    assert [link.name for link in venue.adapter.link_health()] == ["ws"]
    await wait_until(lambda: venue.adapter.health().latency_ms is not None)
    assert APP_PING in conn.sent  # {"method":"ping"}, answered with {"channel":"pong"}
    health = venue.adapter.health()
    assert health.connected is True and health.last_heard_at == NOW
    assert health.latency_ms == 0  # the fake monotonic clock does not move


async def test_the_non_json_greeting_is_heard_and_ignored(
    venue: Venue, caplog: pytest.LogCaptureFixture
) -> None:
    greeting = fixture_text("hyperliquid", "synthetic/ws_greeting.txt")
    assert greeting == GREETING
    with caplog.at_level(logging.WARNING):
        conn = await venue.connect(greeting)
        await venue.drain(conn)
    link = venue.adapter._link
    assert link is not None and (link.bad_frames, link.handler_errors) == (0, 0)
    assert venue.adapter.stats.parse_errors == 0
    assert "unexpected text frame" not in caplog.text
    with caplog.at_level(logging.WARNING):
        conn.push("something else")
        await venue.drain(conn)
    assert "unexpected text frame" in caplog.text


async def test_subscriptions_are_sent_once_and_again_after_every_reconnect(venue: Venue) -> None:
    adapter = venue.adapter
    await adapter.get_markets()
    book = Sink()
    await adapter.subscribe_book("BTC-PERP", 50, book)  # while disconnected: accepted
    conn = await venue.connect()
    await adapter.subscribe_trades("BTC-PERP", Sink())
    await adapter.subscribe_candles("BTC-PERP", Timeframe.M1, Sink())
    newer = Sink()
    await adapter.subscribe_book("BTC-PERP", 50, newer)  # replaces the handler, not re-sent
    expected = [
        {"type": "l2Book", "coin": "BTC"},  # no nSigFigs: full precision, 20 levels
        {"type": "trades", "coin": "BTC"},
        {"type": "candle", "coin": "BTC", "interval": "1m"},
    ]
    assert subscribes(conn) == expected
    again = await venue.reconnect(conn)
    await wait_until(lambda: len(subscribes(again)) == 3)
    assert subscribes(again) == expected
    assert adapter.link_health()[0].reconnects == 1
    again.push(first_btc_book())
    await wait_until(lambda: len(newer.items) == 1)
    assert book.items == []  # one handler per stream: the newest


# --------------------------------------------------------------------------- books


async def test_recorded_snapshots_become_books(venue: Venue) -> None:
    conn = await venue.connect()
    btc, hype = Sink(), Sink()
    await venue.adapter.subscribe_book("BTC-PERP", 50, btc)
    await venue.adapter.subscribe_book("HYPE/USDC", 5, hype)
    conn.push_many(lines("ws_book.jsonl"))  # also bbo frames, acks and pongs
    await venue.drain(conn)
    frames = recorded("ws_book.jsonl", "l2Book", "BTC")
    assert len(btc.items) == len(frames) == 15
    assert len(hype.items) == 15
    for book, frame in zip(btc.items, frames, strict=True):
        assert isinstance(book, OrderBook)
        data = frame["data"]
        assert (book.venue, book.symbol, book.seq) == (HL, "BTC-PERP", None)
        assert book.ts == ms_to_dt(data["time"]) and book.received_at == NOW
        assert len(book.bids) == len(book.asks) == 20  # all the venue has (50 asked)
        assert [(lv.price, lv.size) for lv in book.bids] == [
            (Decimal(lv["px"]), Decimal(lv["sz"])) for lv in data["levels"][0]
        ]
        assert [(lv.price, lv.size) for lv in book.asks] == [
            (Decimal(lv["px"]), Decimal(lv["sz"])) for lv in data["levels"][1]
        ]
    assert all(len(b.bids) == len(b.asks) == 5 for b in hype.items)  # the depth asked for
    assert hype.items[0].symbol == "HYPE/USDC"
    assert venue.adapter.stats.parse_errors == 0


async def test_every_snapshot_replaces_the_whole_book(venue: Venue) -> None:
    conn = await venue.connect()
    sink = Sink()
    await venue.adapter.subscribe_book("BTC-PERP", 50, sink)
    first = recorded("ws_book.jsonl", "l2Book", "BTC")[0]
    smaller = copy.deepcopy(first)
    smaller["data"]["levels"] = [first["data"]["levels"][0][5:6], first["data"]["levels"][1][:1]]
    conn.push_json(first)
    conn.push_json(smaller)
    await wait_until(lambda: len(sink.items) == 2)
    assert len(sink.items[0].bids) == 20
    assert len(sink.items[1].bids) == len(sink.items[1].asks) == 1  # nothing merged


async def test_crossed_or_locked_snapshots_are_never_published() -> None:
    venue = Venue()
    try:
        conn = await venue.connect()
        sink = Sink()
        await venue.adapter.subscribe_book("BTC-PERP", 50, sink)
        crossed, locked, valid = lines("synthetic/ws_crossed_book.jsonl")
        conn.push_many([crossed, locked, valid])
        await venue.drain(conn)
        assert sink.items == []
        assert venue.adapter.stats.resyncs == {"BTC-PERP": 2}
        # The second failure came under 2 s after the first: the ResyncGuard asks for a 2 s
        # pause, so even the valid snapshot waits. After it, the next snapshot is published.
        venue.mono.t += 2.0
        conn.push(valid)
        await wait_until(lambda: len(sink.items) == 1)
        book = sink.items[0]
        assert (book.bids[0].price, book.asks[0].price) == (Decimal("82730.0"), Decimal("82731.0"))
    finally:
        await venue.adapter.close()


async def test_book_resets_are_signalled_to_the_hub(venue: Venue) -> None:
    resets: list[str] = []
    venue.adapter.set_book_reset_listener(resets.append)
    conn = await venue.connect()
    await venue.adapter.subscribe_book("BTC-PERP", 50, Sink())
    await venue.adapter.subscribe_trades("BTC-PERP", Sink())  # not a book: no reset for it
    crossed, _locked, _valid = lines("synthetic/ws_crossed_book.jsonl")
    conn.push(crossed)  # a snapshot that is no possible book
    await venue.drain(conn)
    assert resets == ["BTC-PERP"]  # the last good book is no longer the venue's state
    await venue.reconnect(conn)
    assert resets == ["BTC-PERP", "BTC-PERP"]  # a new connection: every book starts over
    await venue.adapter.close()
    assert resets == ["BTC-PERP"] * 3


# --------------------------------------------------------------------------- trades


async def test_trades_are_published_oldest_first_with_the_taker_side(venue: Venue) -> None:
    conn = await venue.connect()
    sink = Sink()
    await venue.adapter.subscribe_trades("BTC-PERP", sink)
    conn.push_many(lines("ws_trades.jsonl"))
    await venue.drain(conn)
    raw = [t for frame in recorded("ws_trades.jsonl", "trades") for t in frame["data"]]
    assert len(sink.items) == len(raw)
    trades: list[Trade] = sink.items
    assert [t.trade_id for t in trades] == [str(t["tid"]) for t in raw]
    assert [t.ts for t in trades] == sorted(t.ts for t in trades)
    assert [t.side for t in trades] == [Side.BUY if t["side"] == "B" else Side.SELL for t in raw]
    assert trades[0].price == Decimal(raw[0]["px"]) and trades[0].symbol == "BTC-PERP"


async def test_the_replay_after_a_reconnect_is_not_published_twice(venue: Venue) -> None:
    conn = await venue.connect()
    sink = Sink()
    await venue.adapter.subscribe_trades("BTC-PERP", sink)
    messages = [line for line in lines("ws_trades.jsonl") if '"channel":"trades"' in line]
    conn.push(messages[0])
    await wait_until(lambda: len(sink.items) == 30)
    again = await venue.reconnect(conn)
    await wait_until(lambda: {"type": "trades", "coin": "BTC"} in subscribes(again))
    again.push(messages[0])  # the venue replays the recent trades on subscribe
    again.push(messages[1])
    await venue.drain(again)
    assert len(sink.items) == 30 + len(json.loads(messages[1])["data"])
    keys = [(t.ts, t.trade_id) for t in sink.items]
    assert len(keys) == len(set(keys))


# --------------------------------------------------------------------------- candles


async def test_a_live_bar_is_closed_exactly_once_on_the_venues_rollover(venue: Venue) -> None:
    conn = await venue.connect()
    sink = Sink()
    await venue.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, sink)
    conn.push_many(lines("ws_candle.jsonl"))
    await venue.drain(conn)
    updates = [frame["data"] for frame in recorded("ws_candle.jsonl", "candle")]
    rollover = next(i for i, u in enumerate(updates) if u["t"] != updates[0]["t"])
    candles: list[Candle] = sink.items
    assert len(candles) == len(updates) + 1  # every update, plus the one closed bar
    closed = [c for c in candles if c.closed]
    assert len(closed) == 1
    final = closed[0]
    assert candles.index(final) == rollover  # published right before the new bar's first update
    last_a = updates[rollover - 1]
    assert final.open_time == ms_to_dt(last_a["t"])
    assert (final.close, final.high, final.volume) == (
        Decimal(last_a["c"]),
        Decimal(last_a["h"]),
        Decimal(last_a["v"]),
    )
    assert candles[rollover + 1].open_time == ms_to_dt(updates[rollover]["t"])
    assert not candles[rollover + 1].closed and not candles[-1].closed


async def test_a_bar_that_may_have_missed_updates_is_never_closed(venue: Venue) -> None:
    conn = await venue.connect()
    sink = Sink()
    await venue.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, sink)
    updates = [line for line in lines("ws_candle.jsonl") if '"channel":"candle"' in line]
    rollover = next(
        i
        for i, u in enumerate(updates)
        if json.loads(u)["data"]["t"] != json.loads(updates[0])["data"]["t"]
    )
    conn.push_many(updates[:3])
    await wait_until(lambda: len(sink.items) == 3)
    again = await venue.reconnect(conn)
    again.push(updates[rollover])  # the next bar: bar A's last updates may have been missed
    await venue.drain(again)
    assert [c.closed for c in sink.items] == [False] * 4


async def test_a_bar_refreshed_after_a_reconnect_closes_normally(venue: Venue) -> None:
    conn = await venue.connect()
    sink = Sink()
    await venue.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, sink)
    updates = [line for line in lines("ws_candle.jsonl") if '"channel":"candle"' in line]
    conn.push(updates[0])
    await wait_until(lambda: len(sink.items) == 1)
    again = await venue.reconnect(conn)
    again.push_many(updates[23:27])  # bar A again (fresh values), then bar B starts
    await venue.drain(again)
    assert sum(1 for c in sink.items if c.closed) == 1


# --------------------------------------------------------------------------- unsubscribe & errors


async def test_unsubscribe_sends_the_original_subscription(venue: Venue) -> None:
    conn = await venue.connect()
    sink = Sink()
    await venue.adapter.subscribe_book("BTC-PERP", 20, sink)
    await venue.adapter.unsubscribe("btc-perp", "book")
    assert conn.sent_json()[-1] == {
        "method": "unsubscribe",
        "subscription": {"type": "l2Book", "coin": "BTC"},
    }
    sent = len(conn.sent)
    await venue.adapter.unsubscribe("SOL-PERP", "trades")  # never subscribed: nothing to send
    with pytest.raises(ValueError, match="timeframe"):
        await venue.adapter.unsubscribe("BTC-PERP", "candles")
    assert len([t for t in conn.sent[sent:] if t != APP_PING]) == 0
    conn.push(first_btc_book())
    await venue.drain(conn)
    assert sink.items == []


async def test_subscribe_refuses_unknown_markets_and_bad_depth(venue: Venue) -> None:
    conn = await venue.connect()
    for symbol in ("PRL-PERP", "SOL-USDC-PERP", "BTC/USDC"):
        with pytest.raises(UnknownSymbolError):
            await venue.adapter.subscribe_book(symbol, 20, Sink())
    with pytest.raises(ValueError, match="depth"):
        await venue.adapter.subscribe_book("BTC-PERP", 0, Sink())
    assert subscribes(conn) == []  # an unknown coin would make the venue drop the socket


async def test_venue_error_frames_are_logged_and_reading_goes_on(
    venue: Venue, caplog: pytest.LogCaptureFixture
) -> None:
    conn = await venue.connect()
    with caplog.at_level(logging.WARNING):
        conn.push_many(lines("ws_errors.jsonl"))
        await wait_until(
            lambda: (venue.adapter.stats.last_error or "").startswith(
                "venue error: Error parsing JSON"
            )
        )
    assert "Already subscribed" in caplog.text
    assert venue.adapter.stats.parse_errors == 0
    assert venue.adapter.health().connected is True


async def test_bad_frames_are_counted_and_nothing_is_published(venue: Venue) -> None:
    conn = await venue.connect()
    published = Sink()
    await venue.adapter.subscribe_book("BTC-PERP", 20, published)
    await venue.adapter.subscribe_trades("BTC-PERP", published)
    await venue.adapter.subscribe_candles("BTC-PERP", Timeframe.M1, published)
    bad = lines("synthetic/ws_bad_frames.jsonl")
    conn.push_many(bad)
    await venue.drain(conn)
    assert published.items == []
    assert venue.adapter.stats.parse_errors == len(bad) == 7
    link = venue.adapter._link
    assert link is not None and (link.bad_frames, link.handler_errors) == (0, 0)
    assert venue.adapter.health().connected is True


async def test_a_market_that_left_the_list_is_not_resubscribed(
    venue: Venue, caplog: pytest.LogCaptureFixture
) -> None:
    conn = await venue.connect()
    await venue.adapter.subscribe_book("BTC-PERP", 20, Sink())
    await venue.adapter.subscribe_book("SOL-PERP", 20, Sink())
    original = venue.info.perp
    meta, ctxs = json.loads(original)
    index = next(i for i, a in enumerate(meta["universe"]) if a["name"] == "BTC")
    del meta["universe"][index], ctxs[index]
    venue.info.perp = json.dumps([meta, ctxs])
    await venue.adapter.get_markets()  # the hub's 5-minute refresh: BTC is gone
    with caplog.at_level(logging.WARNING):
        again = await venue.reconnect(conn)
        await venue.drain(again)
    # Re-sending BTC would make Hyperliquid drop the whole socket, again and again.
    assert subscribes(again) == [{"type": "l2Book", "coin": "SOL"}]
    assert "BTC-PERP is no longer listed" in caplog.text
    venue.info.perp = original
    await venue.adapter.get_markets()  # it is back: the stream resumes on the next socket
    third = await venue.reconnect(again)
    await wait_until(lambda: len(subscribes(third)) == 2)
    assert {s["coin"] for s in subscribes(third)} == {"BTC", "SOL"}


# --------------------------------------------------------------------------- close


async def link_tasks() -> list[str]:
    return [t.get_name() for t in asyncio.all_tasks() if t.get_name().startswith("link")]


async def test_close_is_quick_idempotent_and_leaves_no_task(venue: Venue) -> None:
    conn = await venue.connect()
    await venue.adapter.subscribe_book("BTC-PERP", 20, Sink())
    assert await link_tasks()
    started = time.monotonic()
    await venue.adapter.close()
    assert time.monotonic() - started < 2.0
    await venue.adapter.close()
    assert conn.closed
    assert venue.adapter.health().connected is False
    await asyncio.sleep(0)
    assert await link_tasks() == []


async def test_connect_after_close_resumes_every_stream(venue: Venue) -> None:
    conn = await venue.connect()
    await venue.adapter.subscribe_trades("BTC-PERP", Sink())
    await venue.adapter.close()
    assert conn.closed
    again = await venue.connect()
    await wait_until(lambda: subscribes(again) == [{"type": "trades", "coin": "BTC"}])


# --------------------------------------------------------------------------- with the real hub


async def test_the_market_data_hub_drives_the_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The adapter behind the real MarketDataHub (D-057): markets, pinned watchlist books,
    a browser-like book subscription and a ticker row with hourly funding."""

    async def no_event_log(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(hub_module, "log_event", no_event_log)
    venue = Venue()
    conn = venue.prepare()
    hub = MarketDataHub(
        {(HL, "main"): venue.adapter},
        settings=Settings(
            _env_file=None, market_data_enabled=True, market_data_venues="hyperliquid"
        ),
        clock=lambda: NOW,
        engine_state=EngineState.create(TradingMode.PAPER, NOW),
        sessionmaker=None,
        config=HubConfig(book_push_s=0.02, ticker_push_s=0.02, health_check_s=0.01),
    )
    await hub.start()
    try:
        await wait_until(lambda: hub.status().venues[0].state == "ready", timeout_s=5.0)
        status = hub.status().venues[0]
        assert (status.id, status.market_count, status.connected) == (HL, 491, True)
        pinned = {"BTC", "ETH", "SOL", "HYPE", "LIT"}  # the watchlist as Hyperliquid lists it
        await wait_until(lambda: {s["coin"] for s in subscribes(conn)} == pinned)
        assert all(s["type"] == "l2Book" for s in subscribes(conn))

        sink = HubSinkRecorder()
        await hub.subscribe(sink, StreamKey("book", HL, "BTC-PERP", None), depth=10)
        conn.push(first_btc_book())
        await wait_until(lambda: bool(sink.books()))
        book = sink.books()[-1]
        assert len(book.bids) == len(book.asks) == 10 and book.seq is None
        assert hub.status().venues[0].books  # the pinned books are reported

        await wait_until(lambda: bool(hub.tickers_response().tickers))
        row = next(t for t in hub.tickers_response().tickers if t.symbol == "SOL-PERP")
        assert row.funding is not None
        assert (row.funding.interval_hours, row.funding.unit_confirmed) == (1, False)
        assert row.funding.rate == row.funding.rate_1h  # hourly already
        budget = hub.status().venues[0].rest_budget
        assert budget is not None and budget.limit == 600
    finally:
        await hub.stop()
    assert venue.adapter.health().connected is False


class HubSinkRecorder:
    def __init__(self) -> None:
        self.pushed: list[Any] = []

    def push(self, key: Any, message: Any) -> None:
        self.pushed.append(message)

    def books(self) -> list[WsBook]:
        return [m for m in self.pushed if isinstance(m, WsBook)]
