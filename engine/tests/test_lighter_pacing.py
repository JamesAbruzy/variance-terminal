"""Pacing of Lighter's own WebSocket messages (D-125, Phase 4 contract §8.16).

``MessagePacer`` on its own, then the Lighter adapter on a fake socket: a reconnect with more
streams than the window holds sends at most 150 messages in the first minute and the rest
after; a dropped stream's queued subscribe is never sent; pongs and resyncs are paced and
never make the socket's reader wait.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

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
from app.domain.enums import Timeframe
from app.venues.common.backoff import Backoff
from app.venues.common.pacer import MessagePacer
from app.venues.common.transport import Transport
from app.venues.lighter import LighterAdapter
from app.venues.lighter import adapter as lighter_module
from app.venues.lighter.constants import (
    APP_PING,
    CLIENT_MESSAGE_WINDOW_S,
    LIGHTER_CLIENT_MESSAGES_PER_MIN,
)

FIXED_NOW = datetime(2026, 10, 10, 14, 14, 30, tzinfo=UTC)
PONG = '{"type":"pong"}'


class FakeMono:
    """A monotonic clock that only moves when the test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# --------------------------------------------------------------------------- MessagePacer


async def test_the_pacer_allows_the_limit_then_waits_for_the_window() -> None:
    mono = FakeMono()
    pacer = MessagePacer(3, 60.0, monotonic=mono, poll_s=0.002)
    assert [await pacer.acquire() for _ in range(3)] == [True, True, True]
    assert pacer.sent_in_window() == 3
    assert pacer.retry_after_s() == 60.0
    waiting = asyncio.create_task(pacer.acquire())
    await asyncio.sleep(0.02)
    assert not waiting.done()  # the window is full
    mono.advance(59.9)
    await asyncio.sleep(0.02)
    assert not waiting.done()
    mono.advance(0.2)  # the oldest message left the window
    assert await asyncio.wait_for(waiting, 1.0) is True
    assert pacer.sent_in_window() == 1  # the three old ones expired, the new one counts
    assert pacer.waits == 1


async def test_the_pacer_drops_a_message_no_longer_needed_and_takes_nothing() -> None:
    mono = FakeMono()
    pacer = MessagePacer(1, 60.0, monotonic=mono, poll_s=0.002)
    assert await pacer.acquire()
    wanted = True
    waiting = asyncio.create_task(pacer.acquire(lambda: wanted))
    await asyncio.sleep(0.01)
    wanted = False
    assert await asyncio.wait_for(waiting, 1.0) is False
    mono.advance(61)
    assert pacer.sent_in_window() == 0  # the dropped message took no slot
    assert await pacer.acquire(lambda: False) is False  # not needed: never sent, never counted
    assert pacer.sent_in_window() == 0


def test_try_acquire_takes_all_or_nothing_and_never_waits() -> None:
    mono = FakeMono()
    pacer = MessagePacer(3, 10.0, monotonic=mono)
    assert pacer.try_acquire(2)
    assert not pacer.try_acquire(2)  # only one slot left: neither is taken
    assert pacer.sent_in_window() == 2
    assert pacer.try_acquire()
    assert not pacer.try_acquire()
    pacer.reset()  # a new connection: an empty window
    assert pacer.sent_in_window() == 0
    with pytest.raises(ValueError):
        pacer.try_acquire(0)


def test_pacer_arguments_are_checked() -> None:
    with pytest.raises(ValueError):
        MessagePacer(0, monotonic=FakeMono())
    with pytest.raises(TypeError):
        MessagePacer(True, monotonic=FakeMono())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MessagePacer(5, 0, monotonic=FakeMono())


def test_the_lighter_limits() -> None:
    # 150 of Lighter's 200 a minute; the link's 24 pings a minute fit in the rest.
    assert LIGHTER_CLIENT_MESSAGES_PER_MIN == 150
    assert CLIENT_MESSAGE_WINDOW_S == 60.0
    assert LIGHTER_CLIENT_MESSAGES_PER_MIN + 60 / 2.5 <= 200


# --------------------------------------------------------------------------- the adapter


@dataclass
class Harness:
    adapter: LighterAdapter
    connector: FakeWsConnector
    http: RecordingMockTransport
    mono: FakeMono

    @property
    def ws(self) -> FakeWsConnection:
        return self.connector.connections[-1]

    def channel_messages(self, conn: FakeWsConnection | None = None) -> list[dict[str, Any]]:
        sent = (conn or self.ws).sent_json()
        return [m for m in sent if m.get("type") in ("subscribe", "unsubscribe")]

    def client_messages(self, conn: FakeWsConnection | None = None) -> list[dict[str, Any]]:
        """Everything the adapter sent except the link's own pings (those are not paced)."""
        return [m for m in (conn or self.ws).sent_json() if m != {"type": "ping"}]


Factory = Callable[..., Awaitable[Harness]]


@pytest.fixture
async def make(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    # Keep the batches of 20 but without the real 0.25 s pause between them.
    monkeypatch.setattr(lighter_module, "SUBSCRIBE_BATCH_PAUSE_S", 0.0)
    built: list[Harness] = []

    async def _make(*, connect: bool = True) -> Harness:
        connector = FakeWsConnector()
        for _ in range(3):
            conn = FakeWsConnection("")
            conn.answer_app_pings(APP_PING, PONG)
            connector.prepare(conn)
        http = mock_http(
            {
                "GET /": fixture_text("lighter", "status.json"),
                "GET /api/v1/orderBookDetails": fixture_text("lighter", "orderBookDetails.json"),
            }
        )
        mono = FakeMono()
        transport = Transport(
            http=http, ws_connect=connector, clock=lambda: FIXED_NOW, monotonic=mono
        )
        adapter = LighterAdapter(Settings(_env_file=None), transport=transport)
        adapter.link_backoff = Backoff(base_s=0.01, cap_s=0.05)
        adapter.maintenance_interval_s = 0.005
        adapter.pacer.poll_s = 0.002
        # The books never get a snapshot here; no snapshot-timeout resyncs while the test
        # moves the clock a minute forward.
        adapter.snapshot_timeout_s = 1e9
        harness = Harness(adapter=adapter, connector=connector, http=http, mono=mono)
        built.append(harness)
        if connect:
            await adapter.connect()
        return harness

    yield _make
    for harness in built:
        await harness.adapter.close()


async def _register_streams(h: Harness, count: int) -> list[tuple[str, str]]:
    """Register ``count`` streams (books, trades and every native candle resolution of each
    listed market) while the socket is closed: accepted, nothing sent. Returns (symbol,
    channel kind) pairs in registration order."""
    await h.adapter.get_markets()
    symbols = sorted(meta.symbol for meta in await h.adapter.get_markets())
    registered: list[tuple[str, str]] = []

    async def noop(_item: Any) -> None:
        return None

    timeframes = [Timeframe.M1, Timeframe.M15, Timeframe.H1, Timeframe.H4, Timeframe.H12]
    for symbol in symbols:
        if len(registered) >= count:
            break
        await h.adapter.subscribe_book(symbol, 50, noop)
        registered.append((symbol, "book"))
        for tf in timeframes:
            if len(registered) >= count:
                break
            await h.adapter.subscribe_candles(symbol, tf, noop)
            registered.append((symbol, tf.value))
        if len(registered) < count:
            await h.adapter.subscribe_trades(symbol, noop)
            registered.append((symbol, "trades"))
    assert len(registered) == count, "the fixture lists too few markets for this test"
    return registered


async def test_a_reconnect_with_152_streams_sends_150_in_the_first_minute_then_the_rest(
    make: Factory,
) -> None:
    h = await make(connect=False)
    await _register_streams(h, 152)  # + the two ticker channels = 154 subscribes
    await h.adapter.connect()  # connect() does not wait a minute for the window
    first = h.ws
    assert h.adapter.health().connected is True
    assert len(h.channel_messages(first)) == 150  # the window is full
    assert h.channel_messages(first)[:2] == [
        {"type": "subscribe", "channel": "market_stats/all"},
        {"type": "subscribe", "channel": "spot_market_stats/all"},
    ]
    await asyncio.sleep(0.05)
    assert len(h.channel_messages(first)) == 150  # nothing more before the window frees
    h.mono.advance(60.1)
    await wait_until(lambda: len(h.channel_messages(first)) == 154)
    channels = [m["channel"] for m in h.channel_messages(first)]
    assert len(set(channels)) == 154  # each channel once

    # A reconnect starts a new window: again 150 at once, the rest after a minute.
    first.close_from_server(1001, "going away")
    second = await h.connector.wait_for_connection(1)
    await wait_until(lambda: h.adapter.health().connected and len(h.channel_messages(second)) > 0)
    await asyncio.sleep(0.05)
    assert len(h.channel_messages(second)) == 150
    h.mono.advance(60.1)
    await wait_until(lambda: len(h.channel_messages(second)) == 154)
    assert len(h.client_messages(second)) == 154  # no pong, no unsubscribe: only these


async def test_a_dropped_streams_queued_subscribe_is_never_sent(make: Factory) -> None:
    h = await make(connect=False)
    registered = await _register_streams(h, 152)
    await h.adapter.connect()
    first = h.ws
    assert len(h.channel_messages(first)) == 150
    sent_channels = {m["channel"] for m in h.channel_messages(first)}
    # The last registered stream did not fit: drop it while its subscribe waits.
    symbol, kind = registered[-1]
    market_id = h.adapter._market(symbol).market_id
    channel = {
        "book": f"order_book/{market_id}",
        "trades": f"trade/{market_id}",
    }.get(kind, f"candle/{market_id}/{kind}")
    assert channel not in sent_channels
    if kind == "book":
        await h.adapter.unsubscribe(symbol, "book")
    elif kind == "trades":
        await h.adapter.unsubscribe(symbol, "trades")
    else:
        await h.adapter.unsubscribe(symbol, "candles", timeframe=Timeframe(kind))
    h.mono.advance(60.1)
    await wait_until(lambda: len(h.channel_messages(first)) == 153)
    await asyncio.sleep(0.05)
    channels = [m["channel"] for m in h.channel_messages(first)]
    assert channel not in channels  # neither a subscribe nor an unsubscribe went out
    assert len(channels) == 153


async def test_pongs_are_paced_and_never_block_the_reader(make: Factory) -> None:
    h = await make()
    sent = len(h.client_messages())
    assert h.adapter.pacer.try_acquire(LIGHTER_CLIENT_MESSAGES_PER_MIN - sent)  # fill it
    server_ping, _shutdown = fixture_text("lighter", "synthetic/ws_control.jsonl").splitlines()
    h.ws.push(server_ping)
    h.ws.push(fixture_text("lighter", "ws_session_start.jsonl").splitlines()[0])
    await wait_until(lambda: h.ws._frames.empty())
    await asyncio.sleep(0.05)
    assert {"type": "pong"} not in h.ws.sent_json()  # waits for the window
    assert h.adapter.health().connected is True  # the reader kept reading meanwhile
    h.mono.advance(60.1)
    await wait_until(lambda: {"type": "pong"} in h.ws.sent_json())


async def test_a_resync_waits_for_the_pacer_without_blocking_the_reader(make: Factory) -> None:
    h = await make()
    books: list[Any] = []

    async def on_book(book: Any) -> None:
        books.append(book)

    await h.adapter.subscribe_book("BTC-PERP", 50, on_book)
    used = h.adapter.pacer.sent_in_window()
    assert h.adapter.pacer.try_acquire(LIGHTER_CLIENT_MESSAGES_PER_MIN - used)
    before = len(h.channel_messages())
    snapshot, _diff, gap = fixture_text("lighter", "synthetic/order_book_gap.jsonl").splitlines()
    h.ws.push(snapshot)
    h.ws.push(gap)  # a gap: the book must be resynced, but the window is full
    await wait_until(lambda: h.ws._frames.empty())
    await asyncio.sleep(0.05)
    assert len(books) == 1
    assert len(h.channel_messages()) == before  # postponed, not sent past the limit
    assert h.adapter.stats.resyncs == {"BTC-PERP": 1}
    h.mono.advance(60.1)  # the window frees; the maintenance loop sends the pair
    await wait_until(lambda: len(h.channel_messages()) == before + 2)
    assert h.channel_messages()[before:] == [
        {"type": "unsubscribe", "channel": "order_book/1"},
        {"type": "subscribe", "channel": "order_book/1"},
    ]


async def test_a_subscribe_waits_for_the_window_then_goes(make: Factory) -> None:
    h = await make()
    used = h.adapter.pacer.sent_in_window()
    assert h.adapter.pacer.try_acquire(LIGHTER_CLIENT_MESSAGES_PER_MIN - used)

    async def noop(_item: Any) -> None:
        return None

    task = asyncio.create_task(h.adapter.subscribe_trades("SOL-PERP", noop))
    await asyncio.sleep(0.05)
    assert not task.done()
    assert {"type": "subscribe", "channel": "trade/2"} not in h.channel_messages()
    h.mono.advance(60.1)
    await asyncio.wait_for(task, 2.0)
    assert {"type": "subscribe", "channel": "trade/2"} in h.channel_messages()
