"""The hub's engine market listeners (Phase 4 contract §8.2, D-128).

Inline, in-order, unthrottled delivery before the browser fan-out; the current book on
registration; ``on_book_invalid`` on resyncs and disconnects; listener errors counted and
contained; streams held like pins; precedence over browser streams at the 50-stream cap; the
connection listener; the market-data REST budget and the book depth per venue.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from helpers import FakeClock
from market_fakes import (
    FAKE_NOW,
    FakeMarketAdapter,
    make_book,
    make_trade,
    perp_meta,
    wait_until,
)
from pydantic import BaseModel

from app.api.schemas import WsBook, WsError
from app.core.config import Settings
from app.domain.enums import TradingMode, VenueId
from app.domain.models import MarketMeta, OrderBook, Trade
from app.engine.market_data import hub as hub_module
from app.engine.market_data.config import HubConfig
from app.engine.market_data.errors import (
    MarketDataDisabled,
    TooManySubscriptions,
    UnknownMarket,
    VenueNotAvailable,
)
from app.engine.market_data.hub import MarketDataHub
from app.engine.market_data.listeners import MarketView
from app.engine.market_data.streams import StreamKey
from app.engine.state import EngineState
from app.venues.errors import VenueUnavailable

HL, LI, BN = VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE
FAST = HubConfig(
    book_push_s=0.05,
    trades_push_s=0.05,
    candle_push_s=0.08,
    ticker_push_s=0.03,
    unsubscribe_grace_s=0.1,
    markets_refresh_s=60.0,
    connect_retry_initial_s=0.02,
    connect_retry_max_s=0.3,
    health_check_s=0.01,
    event_debounce_s=30.0,
)


class ListSink:
    def __init__(self) -> None:
        self.pushed: list[tuple[StreamKey, BaseModel]] = []

    def push(self, key: StreamKey, message: BaseModel) -> None:
        self.pushed.append((key, message))

    def of(self, kind: type[BaseModel]) -> list[Any]:
        return [message for _key, message in self.pushed if isinstance(message, kind)]


class Recorder:
    """A MarketListener that records everything, in order."""

    def __init__(self, *, log: list[str] | None = None, name: str = "listener") -> None:
        self.events: list[tuple[str, Any]] = []
        self._log = log
        self._name = name

    def on_book(self, book: OrderBook) -> None:
        self.events.append(("book", book))
        if self._log is not None:
            self._log.append(f"{self._name}:book")

    def on_trade(self, trade: Trade, received_at: datetime) -> None:
        self.events.append(("trade", (trade, received_at)))
        if self._log is not None:
            self._log.append(f"{self._name}:trade")

    def on_book_invalid(self, venue: VenueId, symbol: str, reason: str) -> None:
        self.events.append(("invalid", (venue, symbol, reason)))

    def of(self, kind: str) -> list[Any]:
        return [value for k, value in self.events if k == kind]


class Exploding(Recorder):
    def on_book(self, book: OrderBook) -> None:
        raise RuntimeError("listener bug")

    def on_trade(self, trade: Trade, received_at: datetime) -> None:
        raise RuntimeError("listener bug")


def fake(venue: VenueId, markets: list[MarketMeta] | None = None) -> FakeMarketAdapter:
    if markets is None:
        markets = [perp_meta(venue, base) for base in ("BTC", "ETH", "SOL", "DOGE")]
    return FakeMarketAdapter.for_venue(venue)(Settings(_env_file=None), markets=markets)


class Harness:
    def __init__(self, hub: MarketDataHub, adapters: dict[VenueId, Any], clock: FakeClock):
        self.hub = hub
        self.adapters = adapters
        self.clock = clock

    async def ready(self, *venues: VenueId) -> None:
        for venue in venues or tuple(self.hub.venues):
            await wait_until(
                lambda v=venue: (
                    next(s for s in self.hub.status().venues if s.id == v).state == "ready"
                )
            )


@pytest.fixture
async def make_hub(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    hubs: list[MarketDataHub] = []

    async def _make(
        adapters: dict[VenueId, Any] | None = None,
        *,
        enabled: bool = True,
        venues: str = "hyperliquid,lighter,binance",
        config: HubConfig = FAST,
    ) -> Harness:
        async def fake_log_event(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(hub_module, "log_event", fake_log_event)
        if adapters is None:
            adapters = {venue: fake(venue) for venue in (HL, LI, BN)}
        clock = FakeClock(FAKE_NOW)
        settings = Settings(_env_file=None, market_data_enabled=enabled, market_data_venues=venues)
        hub = MarketDataHub(
            {(venue, "main"): adapter for venue, adapter in adapters.items()},
            settings=settings,
            clock=clock,
            engine_state=EngineState.create(TradingMode.PAPER, FAKE_NOW),
            sessionmaker=None,
            config=config,
        )
        hubs.append(hub)
        await hub.start()
        return Harness(hub, adapters, clock)

    yield _make
    for hub in hubs:
        await hub.stop()


def test_the_hub_is_a_market_view() -> None:
    # Every MarketView member exists on the hub (the paper venue depends on exactly these).
    members = [
        "venues",
        "market_meta",
        "markets",
        "live_book",
        "live_ticker",
        "book_depth_cap",
        "rest_budget",
        "add_market_listener",
        "remove_market_listener",
        "add_connection_listener",
        "candles",
    ]
    for name in members:
        assert hasattr(MarketDataHub, name), name
        assert hasattr(MarketView, name), name


async def test_every_book_and_trade_arrives_inline_in_order_before_the_browsers(
    make_hub: Any,
) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    order: list[str] = []
    listener = Recorder(log=order)
    handle = await h.hub.add_market_listener(HL, "doge-perp", listener)
    assert (handle.venue, handle.symbol, handle.channels) == (
        HL,
        "DOGE-PERP",
        frozenset({"book", "trades"}),
    )
    sink = ListSink()
    await h.hub.subscribe(sink, StreamKey("book", HL, "DOGE-PERP"), depth=5)
    await wait_until(lambda: "DOGE-PERP" in adapter.book_handlers)
    await wait_until(lambda: "DOGE-PERP" in adapter.trade_handlers)

    # A sink push is recorded in the same list, so the order is visible.
    original_push = sink.push

    def push(key: StreamKey, message: BaseModel) -> None:
        order.append("browser")
        original_push(key, message)

    sink.push = push  # type: ignore[method-assign]
    for i in range(5):  # five books in a burst: the browser gets a coalesced subset
        await adapter.emit_book(make_book(HL, "DOGE-PERP", bids=[(f"1.0{i}", "1")], seq=i))
    assert [book.seq for book in listener.of("book")] == [0, 1, 2, 3, 4]  # every one, inline
    assert order[:2] == ["listener:book", "browser"]  # the engine first
    h.clock.advance(seconds=1)
    trades = [make_trade(HL, "DOGE-PERP", str(i)) for i in range(150)]
    await adapter.emit_trades(trades)
    got = listener.of("trade")
    assert [t.trade_id for t, _at in got] == [str(i) for i in range(150)]  # never coalesced
    assert all(at == FAKE_NOW + timedelta(seconds=1) for _t, at in got)  # the hub's clock
    await wait_until(lambda: len(sink.of(WsBook)) >= 2)


async def test_the_current_book_is_delivered_at_once_but_no_trades(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    first = Recorder()
    await h.hub.add_market_listener(HL, "DOGE-PERP", first)
    await wait_until(lambda: "DOGE-PERP" in adapter.book_handlers)
    await adapter.emit_book(make_book(HL, "DOGE-PERP", seq=7))
    await adapter.emit_trades([make_trade(HL, "DOGE-PERP", "1")])
    late = Recorder()
    await h.hub.add_market_listener(HL, "DOGE-PERP", late)
    assert [book.seq for book in late.of("book")] == [7]
    assert late.of("trade") == []  # past trades are never replayed
    assert [book.seq for book in first.of("book")] == [7]  # the first listener got it once


async def test_book_resets_and_disconnects_invalidate_the_book_once(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    listener = Recorder()
    await h.hub.add_market_listener(HL, "DOGE-PERP", listener, channels=frozenset({"book"}))
    await wait_until(lambda: "DOGE-PERP" in adapter.book_handlers)
    await adapter.emit_book(make_book(HL, "DOGE-PERP"))
    adapter.book_reset("DOGE-PERP")
    assert listener.of("invalid") == [(HL, "DOGE-PERP", "book resync")]
    assert h.hub.live_book(HL, "DOGE-PERP") is None
    await adapter.emit_book(make_book(HL, "DOGE-PERP", seq=2))
    adapter.link.connected = False  # the venue went away: the health loop drops its books
    await wait_until(lambda: len(listener.of("invalid")) == 2)
    await asyncio.sleep(FAST.health_check_s * 5)
    assert listener.of("invalid")[1] == (HL, "DOGE-PERP", "venue disconnected")
    assert len(listener.of("invalid")) == 2  # once per drop, not every health tick


async def test_a_listener_that_raises_is_counted_and_never_stops_the_others(
    make_hub: Any,
) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    bad, good = Exploding(), Recorder()
    await h.hub.add_market_listener(HL, "DOGE-PERP", bad)
    await h.hub.add_market_listener(HL, "DOGE-PERP", good)
    await wait_until(lambda: "DOGE-PERP" in adapter.trade_handlers)
    await adapter.emit_book(make_book(HL, "DOGE-PERP"))
    await adapter.emit_trades([make_trade(HL, "DOGE-PERP", "1")])
    assert len(good.of("book")) == 1 and len(good.of("trade")) == 1
    assert h.hub.listener_errors()[HL] == 2


async def test_a_listener_holds_its_streams_like_a_pin(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    sink = ListSink()
    key = StreamKey("trades", HL, "DOGE-PERP")
    await h.hub.subscribe(sink, key)
    handle = await h.hub.add_market_listener(HL, "DOGE-PERP", Recorder())
    await h.hub.unsubscribe(sink, key)  # the browser leaves
    await asyncio.sleep(FAST.unsubscribe_grace_s * 3)
    assert adapter.called("unsubscribe") == []  # the listener still holds both streams
    h.hub.remove_market_listener(handle)
    h.hub.remove_market_listener(handle)  # twice: fine
    await wait_until(lambda: len(adapter.called("unsubscribe")) == 2)  # after the grace
    assert sorted(adapter.called("unsubscribe")) == [
        ("DOGE-PERP", "book", None),
        ("DOGE-PERP", "trades", None),
    ]


async def test_listeners_end_the_newest_browser_stream_at_the_cap_never_a_pin_or_listener(
    make_hub: Any,
) -> None:
    markets = [perp_meta(BN, f"C{i}") for i in range(120)]
    h = await make_hub(
        {BN: fake(BN, markets)},
        venues="binance",
        config=HubConfig(**{**FAST.__dict__, "unsubscribe_grace_s": 60.0}),
    )
    await h.ready()
    sinks = [ListSink() for _ in range(49)]
    engine = Recorder()
    await h.hub.add_market_listener(BN, "C0-PERP", engine, channels=frozenset({"trades"}))
    for i in range(1, 50):  # the channel is now full: 1 listener + 49 browsers
        await h.hub.subscribe(sinks[i - 1], StreamKey("trades", BN, f"C{i}-PERP"))
    # A browser cannot squeeze in...
    with pytest.raises(TooManySubscriptions):
        await h.hub.subscribe(ListSink(), StreamKey("trades", BN, "C55-PERP"))
    # ...but a running grid takes the newest browser stream's slot.
    grid = Recorder()
    await h.hub.add_market_listener(BN, "C55-PERP", grid, channels=frozenset({"trades"}))
    ended = sinks[-1].of(WsError)
    assert [(e.code, e.message) for e in ended] == [
        ("too_many_subscriptions", "Binance needs this slot for a running grid.")
    ]
    assert all(not s.of(WsError) for s in sinks[:-1])
    assert h.hub.status().venues[2].subscriptions.trades == 50
    # Listeners on new markets take the remaining browser slots one by one...
    for i in range(60, 108):
        await h.hub.add_market_listener(
            BN, f"C{i}-PERP", Recorder(), channels=frozenset({"trades"})
        )
    assert all(s.of(WsError) for s in sinks)  # every browser stream was ended in turn
    # ...and once only engine streams remain, the next one is refused.
    with pytest.raises(TooManySubscriptions, match="Binance already has 50 trades"):
        await h.hub.add_market_listener(BN, "C110-PERP", Recorder(), channels=frozenset({"trades"}))
    # The first listener's stream was never ended.
    assert engine.of("invalid") == []


async def test_a_watchlist_pin_never_ends_a_listener_stream(make_hub: Any) -> None:
    markets = [perp_meta(LI, f"C{i}") for i in range(60)]
    adapter = fake(LI, markets)
    h = await make_hub({LI: adapter}, venues="lighter")
    await h.ready()
    for i in range(50):
        await h.hub.add_market_listener(LI, f"C{i}-PERP", Recorder(), channels=frozenset({"book"}))
    # A market refresh lists a watchlist market: the pin finds no browser stream to end.
    adapter.markets = [*markets, perp_meta(LI, "BTC")]
    await h.hub._refresh_markets(h.hub._venues[LI])
    streams = h.hub._streams
    assert all(s.listeners for s in streams.values() if s.key.symbol.startswith("C"))
    assert StreamKey("book", LI, "BTC-PERP") in streams


async def test_listener_registration_is_validated_like_subscribe(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    with pytest.raises(UnknownMarket):
        await h.hub.add_market_listener(HL, "XYZ-PERP", Recorder())
    with pytest.raises(VenueNotAvailable):
        await h.hub.add_market_listener(BN, "BTC-PERP", Recorder())
    with pytest.raises(ValueError):
        await h.hub.add_market_listener(HL, "BTC-PERP", Recorder(), channels=frozenset())
    with pytest.raises(ValueError):
        await h.hub.add_market_listener(HL, "BTC-PERP", Recorder(), channels=frozenset({"candles"}))
    off = await make_hub(enabled=False)
    with pytest.raises(MarketDataDisabled):
        await off.hub.add_market_listener(HL, "BTC-PERP", Recorder())


async def test_a_refused_stream_keeps_its_listener_waiting_for_the_next_refresh(
    make_hub: Any,
) -> None:
    adapter = fake(HL)
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    await h.ready()
    listener = Recorder()
    original = adapter.subscribe_trades
    failures = [VenueUnavailable("refused")]

    async def refusing(symbol: str, on_trade: Any) -> None:
        if failures:
            raise failures.pop()
        await original(symbol, on_trade)

    adapter.subscribe_trades = refusing  # type: ignore[method-assign]
    await h.hub.add_market_listener(HL, "DOGE-PERP", listener, channels=frozenset({"trades"}))
    stream = h.hub._streams[StreamKey("trades", HL, "DOGE-PERP")]
    await wait_until(lambda: stream.adapter_state == "pending")
    assert stream.listeners  # still registered
    await h.hub._refresh_markets(h.hub._venues[HL])  # the next refresh subscribes it again
    await wait_until(lambda: "DOGE-PERP" in adapter.trade_handlers)
    await adapter.emit_trades([make_trade(HL, "DOGE-PERP", "9")])
    assert [t.trade_id for t, _at in listener.of("trade")] == ["9"]


async def test_connection_listeners_follow_the_event_log_entries(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    calls: list[tuple[VenueId, bool, str | None]] = []
    h.hub.add_connection_listener(lambda *args: calls.append(args))
    h.hub.add_connection_listener(lambda *args: 1 / 0)  # a broken one is contained
    await h.ready()
    await wait_until(lambda: len(calls) == 1)
    assert calls[0] == (HL, True, None)
    link = h.adapters[HL].link
    link.connected = False
    link.last_error = "no frame for 10.0 s: link presumed dead"
    h.clock.advance(seconds=31)
    await wait_until(lambda: len(calls) == 2)
    assert calls[1] == (HL, False, "ws: no frame for 10.0 s: link presumed dead")


async def test_rest_budget_depth_cap_and_markets(make_hub: Any) -> None:
    h = await make_hub()
    await h.ready()
    await wait_until(lambda: h.hub.rest_budget(HL) is not None)
    budget = h.hub.rest_budget(HL)
    assert budget is not None and (budget.limit, budget.remaining) == (600, 600)
    assert h.hub.rest_budget(VenueId.OKX) is None
    assert h.hub.book_depth_cap(HL) == 20  # Hyperliquid's l2Book: 20 levels (D-077)
    assert h.hub.book_depth_cap(LI) == 50
    assert h.hub.book_depth_cap(BN) == 50
    assert [m.symbol for m in h.hub.markets(LI)] == [
        "BTC-PERP",
        "DOGE-PERP",
        "ETH-PERP",
        "SOL-PERP",
    ]
    with pytest.raises(VenueNotAvailable):
        h.hub.markets(VenueId.OKX)
