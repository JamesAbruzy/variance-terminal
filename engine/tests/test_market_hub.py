"""The market data hub with in-memory fake adapters: lifecycle, watchlist and pins, reference
counts, throttled fan-out, tickers, health events, limits, candle history (Phase 2 §9)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from helpers import FakeClock
from market_fakes import (
    FAKE_NOW,
    FakeMarketAdapter,
    make_book,
    make_candle,
    make_funding,
    make_trade,
    perp_meta,
    spot_meta,
    wait_until,
)
from pydantic import BaseModel

from app.api.schemas import WsBook, WsCandle, WsError, WsTickers, WsTrades
from app.core.config import Settings
from app.domain.enums import AdapterStatus, MarketType, Timeframe, TradingMode, VenueId
from app.domain.models import MarketMeta, Ticker
from app.engine.market_data import hub as hub_module
from app.engine.market_data.config import HubConfig
from app.engine.market_data.errors import (
    MarketDataDisabled,
    TooManySubscriptions,
    UnknownMarket,
    VenueNotAvailable,
)
from app.engine.market_data.hub import MarketDataHub
from app.engine.market_data.streams import StreamKey
from app.engine.market_data.watchlist import MAX_WATCHLIST_PINS
from app.engine.state import EngineState
from app.venues.errors import (
    UnknownSymbolError,
    VenueDataError,
    VenueRateLimited,
    VenueUnavailable,
)
from app.venues.stubs import STUB_CLASSES

HL, LI, BN = VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE
FAST = HubConfig(
    book_push_s=0.05,
    trades_push_s=0.05,
    candle_push_s=0.08,
    ticker_push_s=0.03,
    unsubscribe_grace_s=0.1,
    markets_refresh_s=60.0,
    candle_cache_s=5.0,
    connect_retry_initial_s=0.02,
    connect_retry_max_s=0.3,
    health_check_s=0.01,
    event_debounce_s=30.0,
)


class ListSink:
    """A HubSink that records every push."""

    def __init__(self) -> None:
        self.pushed: list[tuple[StreamKey, BaseModel]] = []

    def push(self, key: StreamKey, message: BaseModel) -> None:
        self.pushed.append((key, message))

    def of(self, kind: type[BaseModel]) -> list[Any]:
        return [message for _key, message in self.pushed if isinstance(message, kind)]


def markets_for(venue: VenueId) -> list[MarketMeta]:
    if venue == HL:  # no PRL perp on Hyperliquid (2026-10-10)
        bases = ["BTC", "ETH", "SOL", "HYPE", "LIT", "DOGE"]
        return [perp_meta(HL, b) for b in bases] + [spot_meta(HL, "HYPE")]
    if venue == LI:
        return [perp_meta(LI, b) for b in ["BTC", "ETH", "SOL", "HYPE", "LIT", "PRL", "DOGE"]]
    perps = [perp_meta(BN, b) for b in ["BTC", "ETH", "SOL", "HYPE", "LIT", "PRL", "DOGE"]]
    usdc = [perp_meta(BN, b, "USDC") for b in ["BTC", "ETH", "SOL"]]
    return perps + usdc + [spot_meta(BN, "SOL", "USDC")]


def fake(venue: VenueId, markets: Iterable[MarketMeta] | None = None) -> FakeMarketAdapter:
    return FakeMarketAdapter.for_venue(venue)(
        Settings(_env_file=None), markets=markets if markets is not None else markets_for(venue)
    )


class Harness:
    def __init__(
        self,
        hub: MarketDataHub,
        adapters: dict[VenueId, Any],
        events: list[tuple[str, str, str]],
        clock: FakeClock,
        state: EngineState,
    ) -> None:
        self.hub = hub
        self.adapters = adapters
        self.events = events
        self.clock = clock
        self.state = state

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
        start: bool = True,
    ) -> Harness:
        events: list[tuple[str, str, str]] = []

        async def fake_log_event(
            _sm: Any, level: str, source: str, message: str, data: Any = None, *, now: Any = None
        ) -> None:
            events.append((level, source, message))

        monkeypatch.setattr(hub_module, "log_event", fake_log_event)
        if adapters is None:
            adapters = {venue: fake(venue) for venue in (HL, LI, BN)}
        clock = FakeClock(FAKE_NOW)
        state = EngineState.create(TradingMode.PAPER, FAKE_NOW)
        settings = Settings(_env_file=None, market_data_enabled=enabled, market_data_venues=venues)
        hub = MarketDataHub(
            {(venue, "main"): adapter for venue, adapter in adapters.items()},
            settings=settings,
            clock=clock,
            engine_state=state,
            sessionmaker=None,
            config=config,
        )
        hubs.append(hub)
        if start:
            await hub.start()
        return Harness(hub, adapters, events, clock, state)

    yield _make
    for hub in hubs:
        await hub.stop()


# =========================================================================== lifecycle


async def test_switched_off_market_data_starts_nothing(make_hub: Any) -> None:
    h = await make_hub(enabled=False)
    await asyncio.sleep(0.05)
    for adapter in h.adapters.values():
        assert adapter.calls == []
    status = h.hub.status()
    assert status.enabled is False
    assert [(v.id, v.state, v.last_error) for v in status.venues] == [
        (HL, "disabled", None),
        (LI, "disabled", None),
        (BN, "disabled", None),
    ]
    markets = h.hub.markets_response()
    assert markets.markets == [] and all(
        v.state == "disabled" and v.error is None for v in markets.venues
    )
    assert h.hub.watchlist_response().entries == []
    assert h.hub.tickers_response().tickers == []
    with pytest.raises(MarketDataDisabled):
        await h.hub.subscribe(ListSink(), StreamKey("book", HL, "BTC-PERP"))
    with pytest.raises(MarketDataDisabled):
        await h.hub.candles(HL, "BTC-PERP", Timeframe.M1)


async def test_start_connects_loads_markets_and_pins_the_watchlist(make_hub: Any) -> None:
    h = await make_hub()
    await h.ready()
    for venue, adapter in h.adapters.items():
        assert [c.method for c in adapter.calls[:2]] == ["connect", "get_markets"]
        pinned = sorted(args[0] for args in adapter.called("subscribe_book"))
        assert all(args[1] == 50 for args in adapter.called("subscribe_book"))  # hub depth
        expected = {
            HL: ["BTC-PERP", "ETH-PERP", "HYPE-PERP", "LIT-PERP", "SOL-PERP"],
            LI: ["BTC-PERP", "ETH-PERP", "HYPE-PERP", "LIT-PERP", "PRL-PERP", "SOL-PERP"],
            # Binance's PRL is a different coin (PRL@binance, D-075): never pinned.
            BN: [
                "BTC-PERP",
                "BTC-USDC-PERP",
                "ETH-PERP",
                "ETH-USDC-PERP",
                "HYPE-PERP",
                "LIT-PERP",
                "SOL-PERP",
                "SOL-USDC-PERP",
            ],
        }[venue]
        await wait_until(lambda a=adapter, n=len(expected): len(a.called("subscribe_book")) == n)
        pinned = sorted(args[0] for args in adapter.called("subscribe_book"))
        assert pinned == expected
    status = {v.id: v for v in h.hub.status().venues}
    assert status[BN].market_count == 11
    assert status[BN].subscriptions.book == 8
    assert status[BN].connected is True
    assert status[BN].links[0].latency_ms == 12


async def test_the_watchlist_order(make_hub: Any) -> None:
    h = await make_hub()
    await h.ready()
    entries = [(e.venue, e.symbol, e.quote) for e in h.hub.watchlist_response().entries]
    assert entries[:4] == [
        (HL, "BTC-PERP", "USDC"),
        (LI, "BTC-PERP", "USDC"),
        (BN, "BTC-PERP", "USDT"),
        (BN, "BTC-USDC-PERP", "USDC"),
    ]
    by_venue = {venue: [s for v, s, _q in entries if v == venue] for venue in (HL, LI, BN)}
    assert "PRL-PERP" not in by_venue[HL]  # absent base: simply absent
    assert len(by_venue[HL]) == 5 and len(by_venue[LI]) == 6 and len(by_venue[BN]) == 8
    assert "HYPE-USDC-PERP" not in by_venue[BN]
    assert h.hub.watchlist_response().bases == ["BTC", "ETH", "SOL", "HYPE", "LIT", "PRL"]
    # The owner's PRL is Lighter's (D-075): Binance's PRL is another coin and stays out.
    prl = [(v, s) for v, s, _q in entries if s.startswith("PRL")]
    assert prl == [(LI, "PRL-PERP")]
    lighter_prl = next(e for e in h.hub.watchlist_response().entries if e.symbol == "PRL-PERP")
    assert (lighter_prl.asset, lighter_prl.asset_note) == ("PRL", None)


async def test_connect_failures_retry_with_a_reason(make_hub: Any) -> None:
    adapter = fake(LI)
    adapter.connect_errors = [
        VenueUnavailable("connect failed (ConnectError)"),
        RuntimeError("boom"),
    ]
    h = await make_hub({LI: adapter})
    await wait_until(lambda: h.hub.status().venues[1].state == "error")
    assert h.hub.status().venues[1].last_error == "connect failed (ConnectError)"
    assert h.hub.markets_response().venues[1].error == "connect failed (ConnectError)"
    await h.ready(LI)
    assert [c.method for c in adapter.calls].count("connect") == 3
    assert [c.method for c in adapter.calls].count("close") == 2  # a clean slate between tries
    assert h.hub.status().venues[1].last_error is None


async def test_http_451_waits_the_long_delay(make_hub: Any) -> None:
    adapter = fake(BN)
    adapter.connect_errors = [
        VenueUnavailable("blocked in this region (HTTP 451)", http_status=451)
    ]
    h = await make_hub({BN: adapter})
    loop = asyncio.get_running_loop()
    started = loop.time()
    await wait_until(lambda: h.hub.status().venues[2].state == "error")
    await h.ready(BN)
    assert loop.time() - started >= FAST.connect_retry_max_s * 0.9


async def test_disabled_and_placeholder_venues(make_hub: Any) -> None:
    placeholder = STUB_CLASSES[LI](Settings(_env_file=None))
    h = await make_hub({HL: fake(HL), LI: placeholder, BN: fake(BN)}, venues="hyperliquid,lighter")
    await h.ready(HL)
    states = {v.id: (v.state, v.error) for v in h.hub.markets_response().venues}
    assert states == {
        HL: ("ready", None),
        LI: ("disabled", "adapter not built yet"),
        BN: ("disabled", None),
    }
    assert h.adapters[BN].calls == []
    sink = ListSink()
    with pytest.raises(VenueNotAvailable, match="switched off in MARKET_DATA_VENUES"):
        await h.hub.subscribe(sink, StreamKey("book", BN, "BTC-PERP"))
    with pytest.raises(VenueNotAvailable, match="adapter not built yet"):
        await h.hub.subscribe(sink, StreamKey("book", LI, "BTC-PERP"))
    with pytest.raises(VenueNotAvailable) as exc:
        await h.hub.subscribe(sink, StreamKey("book", VenueId.OKX, "BTC-PERP"))
    assert str(exc.value) == "OKX market data is not available right now: it arrives in Phase 6."
    assert h.hub.venues == [HL]


async def test_stop_closes_the_adapters_it_started(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready(HL)
    await h.hub.stop()
    assert h.adapters[HL].closed == 1
    assert h.adapters[BN].closed == 0  # never started
    await h.hub.stop()  # idempotent
    assert h.adapters[HL].closed == 1


# =========================================================================== subscriptions


async def test_subscriptions_are_reference_counted_with_a_grace_period(make_hub: Any) -> None:
    h = await make_hub()
    await h.ready()
    adapter = h.adapters[HL]
    key = StreamKey("book", HL, "DOGE-PERP")
    one, two = ListSink(), ListSink()
    await h.hub.subscribe(one, key, depth=5)
    await h.hub.subscribe(two, key)
    await h.hub.subscribe(one, key)  # duplicate: nothing changes
    await wait_until(lambda: ("DOGE-PERP", 50) in adapter.called("subscribe_book"))
    assert adapter.called("subscribe_book").count(("DOGE-PERP", 50)) == 1
    await h.hub.unsubscribe(one, key)
    await h.hub.unsubscribe(two, key)
    await h.hub.unsubscribe(two, key)  # not held any more: fine
    assert adapter.called("unsubscribe") == []  # the grace period keeps it
    await h.hub.subscribe(one, key)  # back within the grace period: no venue churn
    await asyncio.sleep(FAST.unsubscribe_grace_s * 2)
    assert adapter.called("unsubscribe") == []
    assert adapter.called("subscribe_book").count(("DOGE-PERP", 50)) == 1
    await h.hub.unsubscribe(one, key)
    await wait_until(lambda: adapter.called("unsubscribe") == [("DOGE-PERP", "book", None)])
    await h.hub.subscribe(one, key)  # a new reference subscribes again
    await wait_until(lambda: adapter.called("subscribe_book").count(("DOGE-PERP", 50)) == 2)


async def test_pinned_books_are_never_unsubscribed(make_hub: Any) -> None:
    h = await make_hub()
    await h.ready()
    sink = ListSink()
    key = StreamKey("book", HL, "BTC-PERP")
    await h.hub.subscribe(sink, key)
    await h.hub.unsubscribe(sink, key)
    await asyncio.sleep(FAST.unsubscribe_grace_s * 2)
    assert h.adapters[HL].called("unsubscribe") == []


async def test_book_fan_out_coalesces_to_the_latest(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    key = StreamKey("book", HL, "DOGE-PERP")
    sink = ListSink()
    await h.hub.subscribe(sink, key, depth=1)
    await wait_until(lambda: "DOGE-PERP" in adapter.book_handlers)
    for i in range(5):
        await adapter.emit_book(
            make_book(
                HL, "DOGE-PERP", bids=[(f"1.0{i}", "1"), ("0.5", "1")], asks=[("2", "1")], seq=i
            )
        )
    books = sink.of(WsBook)
    assert len(books) == 1 and books[0].seq == 0  # the first went out at once
    await wait_until(lambda: len(sink.of(WsBook)) == 2)
    latest = sink.of(WsBook)[1]
    assert latest.seq == 4  # the newest state, not every update
    assert len(latest.bids) == 1  # the sink's depth
    await asyncio.sleep(FAST.book_push_s * 2)
    assert len(sink.of(WsBook)) == 2  # nothing new, nothing sent
    assert h.state.last_venue_read_at == h.clock()
    # a later subscriber gets the latest book at once
    late = ListSink()
    await h.hub.subscribe(late, key, depth=50)
    assert late.of(WsBook)[0].seq == 4 and len(late.of(WsBook)[0].bids) == 2


async def test_trades_snapshot_then_batches(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    key = StreamKey("trades", HL, "DOGE-PERP")
    first = ListSink()
    await h.hub.subscribe(first, key)
    snapshot = first.of(WsTrades)
    assert len(snapshot) == 1 and snapshot[0].snapshot is True and snapshot[0].trades == []
    await wait_until(lambda: "DOGE-PERP" in adapter.trade_handlers)
    await adapter.emit_trades(make_trade(HL, "DOGE-PERP", str(i)) for i in range(120))
    await wait_until(lambda: sum(len(m.trades) for m in first.of(WsTrades)) >= 100)
    await asyncio.sleep(FAST.trades_push_s * 2)
    ids = [t.trade_id for m in first.of(WsTrades) for t in m.trades]
    # The snapshot was this sink's last push, so the burst waited out the 50 ms throttle and
    # went out as one batch of what the hub keeps: the last 100 trades, oldest first.
    assert ids == [str(i) for i in range(20, 120)]
    assert len(first.of(WsTrades)) == 2
    assert all(len(m.trades) <= 100 for m in first.of(WsTrades))
    assert all(not m.snapshot for m in first.of(WsTrades)[1:])
    second = ListSink()
    await h.hub.subscribe(second, key)
    snap = second.of(WsTrades)[0]
    assert snap.snapshot is True
    assert [t.trade_id for t in snap.trades] == [str(i) for i in range(70, 120)]  # last 50


async def test_closed_candles_go_out_at_once(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    key = StreamKey("candles", HL, "DOGE-PERP", Timeframe.M1)
    sink = ListSink()
    await h.hub.subscribe(sink, key)
    await wait_until(lambda: ("DOGE-PERP", Timeframe.M1) in adapter.candle_handlers)
    t0 = FAKE_NOW
    t1 = t0 + timedelta(minutes=1)
    await adapter.emit_candle(make_candle(HL, "DOGE-PERP", Timeframe.M1, t0, close="1.0"))
    await adapter.emit_candle(make_candle(HL, "DOGE-PERP", Timeframe.M1, t0, close="1.1"))
    await adapter.emit_candle(
        make_candle(HL, "DOGE-PERP", Timeframe.M1, t0, close="1.2", closed=True)
    )
    await adapter.emit_candle(make_candle(HL, "DOGE-PERP", Timeframe.M1, t1, close="1.3"))
    got = [(m.candle.open_time, str(m.candle.close), m.candle.closed) for m in sink.of(WsCandle)]
    assert got == [(t0, "1.0", False), (t0, "1.2", True)]  # the closed bar did not wait
    await wait_until(lambda: len(sink.of(WsCandle)) == 3)
    assert sink.of(WsCandle)[2].candle.close == Decimal("1.3")
    await asyncio.sleep(FAST.candle_push_s * 2)
    assert len(sink.of(WsCandle)) == 3  # the forming t0 bar never comes back after its close
    late = ListSink()
    await h.hub.subscribe(late, key)
    assert late.of(WsCandle)[0].candle.open_time == t1  # the latest bar at once


async def test_subscribing_while_loading_is_accepted(make_hub: Any) -> None:
    adapter = fake(HL)
    adapter.connect_errors = [VenueUnavailable("not yet")]
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    known, unknown = ListSink(), ListSink()
    await h.hub.subscribe(known, StreamKey("book", HL, "DOGE-PERP"))
    await h.hub.subscribe(unknown, StreamKey("trades", HL, "XYZ-PERP"))
    await h.hub.subscribe(unknown, StreamKey("ticker", HL, "XYZ-PERP"))
    await h.ready()
    await wait_until(lambda: ("DOGE-PERP", 50) in adapter.called("subscribe_book"))
    await wait_until(lambda: len(unknown.of(WsError)) == 2)
    errors = unknown.of(WsError)
    assert {e.code for e in errors} == {"unknown_market"}
    assert errors[0].message == "Unknown market XYZ-PERP on hyperliquid."
    assert adapter.called("subscribe_trades") == []
    # once loaded, an unknown market is refused straight away
    with pytest.raises(UnknownMarket, match=r"Unknown market XYZ-PERP on hyperliquid\."):
        await h.hub.subscribe(ListSink(), StreamKey("book", HL, "XYZ-PERP"))


async def test_detach_drops_every_key_of_a_sink(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    sink = ListSink()
    await h.hub.subscribe(sink, StreamKey("book", HL, "DOGE-PERP"))
    await h.hub.subscribe(sink, StreamKey("trades", HL, "DOGE-PERP"))
    await h.hub.subscribe(sink, StreamKey("ticker", HL, "DOGE-PERP"))
    await wait_until(lambda: len(h.adapters[HL].called("subscribe_trades")) == 1)
    h.hub.detach(sink)
    await wait_until(lambda: len(h.adapters[HL].called("unsubscribe")) == 2)
    h.hub.detach(sink)  # twice: fine


# =========================================================================== limits


async def test_one_hundred_keys_per_sink(make_hub: Any) -> None:
    markets = [perp_meta(HL, f"C{i}") for i in range(120)]
    h = await make_hub({HL: fake(HL, markets)}, venues="hyperliquid")
    await h.ready()
    sink = ListSink()
    for i in range(100):
        await h.hub.subscribe(sink, StreamKey("ticker", HL, f"C{i}-PERP"))
    with pytest.raises(TooManySubscriptions) as exc:
        await h.hub.subscribe(sink, StreamKey("ticker", HL, "C100-PERP"))
    assert str(exc.value) == "This connection already has 100 subscriptions."


async def test_fifty_venue_streams_per_channel_with_idle_ones_given_up(make_hub: Any) -> None:
    markets = [perp_meta(BN, f"C{i}") for i in range(60)]
    h = await make_hub(
        {BN: fake(BN, markets)},
        venues="binance",
        config=HubConfig(**{**FAST.__dict__, "unsubscribe_grace_s": 60.0}),
    )
    await h.ready()
    sinks = [ListSink() for _ in range(3)]
    for i in range(50):
        await h.hub.subscribe(sinks[i % 3], StreamKey("trades", BN, f"C{i}-PERP"))
    with pytest.raises(TooManySubscriptions) as exc:
        await h.hub.subscribe(sinks[0], StreamKey("trades", BN, "C55-PERP"))
    assert str(exc.value) == "Binance already has 50 trades subscriptions."
    await wait_until(lambda: len(h.adapters[BN].called("subscribe_trades")) == 50)
    # a stream that only lives on in its grace period makes room
    await h.hub.unsubscribe(sinks[0], StreamKey("trades", BN, "C0-PERP"))
    await h.hub.subscribe(sinks[0], StreamKey("trades", BN, "C55-PERP"))
    await wait_until(lambda: ("C0-PERP", "trades", None) in h.adapters[BN].called("unsubscribe"))
    assert h.hub.status().venues[2].subscriptions.trades == 50


# =========================================================================== tickers


async def test_ticker_rows_merge_book_and_ticker(make_hub: Any) -> None:
    adapter = fake(HL)
    adapter.tickers = [
        Ticker(
            venue=HL,
            symbol="BTC-PERP",
            mid=Decimal("82794.5"),
            mark=Decimal("82794"),
            volume_24h_quote=Decimal("1000"),
            funding=make_funding(HL, "BTC-PERP", "0.0000125"),
            ts=FAKE_NOW,
        ),
        Ticker(venue=HL, symbol="DOGE-PERP", bid=Decimal("0.1"), ask=Decimal("0.2"), ts=FAKE_NOW),
        Ticker(venue=HL, symbol="NOTLISTED-PERP", ts=FAKE_NOW),  # dropped: not in the markets
    ]
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    await h.ready()
    await wait_until(lambda: len(h.hub.tickers_response().tickers) == 2)
    rows = {r.symbol: r for r in h.hub.tickers_response().tickers}
    assert rows["BTC-PERP"].price_source is None and rows["BTC-PERP"].mid == Decimal("82794.5")
    assert rows["BTC-PERP"].funding is not None and rows["BTC-PERP"].funding.unit_confirmed is False
    assert rows["DOGE-PERP"].price_source == "ticker"
    assert h.state.last_venue_read_at is not None
    # a fresh pinned book takes over the bid and ask
    await adapter.emit_book(
        make_book(
            HL, "BTC-PERP", bids=[("82794", "1")], asks=[("82795", "1")], received_at=h.clock()
        )
    )
    row = next(r for r in h.hub.tickers_response().tickers if r.symbol == "BTC-PERP")
    assert (row.price_source, row.bid, row.ask, str(row.spread_bps)) == (
        "book",
        Decimal("82794"),
        Decimal("82795"),
        "0.12",
    )
    # the book goes stale: back to the ticker's mid
    h.clock.advance(seconds=6)
    row = next(r for r in h.hub.tickers_response().tickers if r.symbol == "BTC-PERP")
    assert row.price_source is None and row.updated_at == h.clock()
    # filters
    assert h.hub.tickers_response(market_type=MarketType.SPOT).tickers == []


async def test_an_adapter_with_a_slow_book_feed_sets_its_own_freshness(make_hub: Any) -> None:
    # D-067: Hyperliquid's 20-level book arrives about every 5 s, so its adapter keeps a book
    # live for 12 s instead of the hub's 5 s. A disconnected venue still loses it at once.
    slow_class = type("SlowBookFake", (FakeMarketAdapter.for_venue(HL),), {"book_fresh_s": 12.0})
    adapter = slow_class(Settings(_env_file=None), markets=markets_for(HL))
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    await h.ready()
    await adapter.emit_book(
        make_book(
            HL, "BTC-PERP", bids=[("82794", "1")], asks=[("82795", "1")], received_at=h.clock()
        )
    )

    def btc_row() -> Any:
        return next(r for r in h.hub.tickers_response().tickers if r.symbol == "BTC-PERP")

    h.clock.advance(seconds=6)  # stale under the hub's 5 s, live under the adapter's 12 s
    assert btc_row().price_source == "book"
    adapter.link.connected = False  # the venue drops: never show its last book as live
    assert btc_row().price_source is None
    adapter.link.connected = True
    assert btc_row().price_source == "book"
    h.clock.advance(seconds=6)  # 12 s old: stale even for the slow feed
    assert btc_row().price_source is None


async def test_ticker_subscriptions_push_changed_rows_once_a_second(make_hub: Any) -> None:
    adapter = fake(HL)
    adapter.tickers = [Ticker(venue=HL, symbol="SOL-PERP", mark=Decimal("100"), ts=FAKE_NOW)]
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    await h.ready()
    await wait_until(lambda: len(h.hub.tickers_response().tickers) == 1)
    sink = ListSink()
    await h.hub.subscribe(sink, StreamKey("ticker", HL, "SOL-PERP"))
    assert [r.mark for m in sink.of(WsTickers) for r in m.tickers] == [Decimal("100")]  # at once
    await asyncio.sleep(FAST.ticker_push_s * 3)
    assert len(sink.of(WsTickers)) == 1  # unchanged rows are not re-sent
    adapter.tickers = [Ticker(venue=HL, symbol="SOL-PERP", mark=Decimal("101"), ts=FAKE_NOW)]
    await wait_until(lambda: len(sink.of(WsTickers)) == 2)
    assert sink.of(WsTickers)[1].tickers[0].mark == Decimal("101")


# =========================================================================== health events


async def test_connection_changes_go_to_the_event_log_debounced(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    await wait_until(lambda: len(h.events) == 1)
    assert h.events[0] == ("info", "venue:hyperliquid", "Hyperliquid market data connected")
    link = h.adapters[HL].link
    link.connected = False
    link.last_error = "no frame for 10.0 s: link presumed dead"
    await asyncio.sleep(FAST.health_check_s * 5)
    assert len(h.events) == 1  # within 30 s of the last entry: not logged yet
    link.connected = True
    link.connected = False
    h.clock.advance(seconds=31)
    await wait_until(lambda: len(h.events) == 2)
    assert h.events[1] == (
        "warning",
        "venue:hyperliquid",
        "Hyperliquid market data disconnected: ws: no frame for 10.0 s: link presumed dead",
    )
    h.clock.advance(seconds=31)
    await asyncio.sleep(FAST.health_check_s * 5)
    assert len(h.events) == 2  # no change, no entry


# =========================================================================== REST views


async def test_markets_response_order_and_filters(make_hub: Any) -> None:
    h = await make_hub()
    await h.ready()
    listing = h.hub.markets_response()
    keys = [(m.venue, m.market_type, m.symbol) for m in listing.markets]
    venues_seen = [k[0] for k in keys]
    assert venues_seen == sorted(venues_seen, key=[HL, LI, BN].index)  # registry order
    hl = [k for k in keys if k[0] == HL]
    assert hl[-1] == (HL, "spot", "HYPE/USDC")  # perps before spot
    assert [k[2] for k in hl[:-1]] == sorted(k[2] for k in hl[:-1])
    usdc = next(m for m in listing.markets if m.symbol == "SOL-USDC-PERP")
    assert (usdc.venue_symbol, usdc.quote, usdc.maker_fee) == ("SOLUSDC", "USDC", None)
    only_spot = h.hub.markets_response(BN, MarketType.SPOT)
    assert [m.symbol for m in only_spot.markets] == ["SOL/USDC"]
    assert len(only_spot.venues) == 3  # every market-data venue is still listed


async def test_status_shape(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    h.adapters[HL].stats.resyncs["BTC-PERP"] = 2
    h.adapters[HL].stats.parse_errors = 3
    await wait_until(lambda: h.hub.status().venues[0].rest_budget is not None)
    venue = h.hub.status().venues[0]
    assert venue.state == "ready" and venue.connected is True
    assert [link.name for link in venue.links] == ["ws"]
    assert venue.rest_budget is not None and venue.rest_budget.limit == 600
    assert venue.parse_errors == 3
    btc = next(b for b in venue.books if b.symbol == "BTC-PERP")
    assert btc.resyncs == 2 and btc.last_update_at is None
    assert [b.symbol for b in venue.books] == sorted(b.symbol for b in venue.books)


# =========================================================================== candles


async def test_candle_history_is_cached_and_merged(make_hub: Any) -> None:
    adapter = fake(HL)
    adapter.candles[("SOL-PERP", Timeframe.M1)] = [
        make_candle(HL, "SOL-PERP", Timeframe.M1, FAKE_NOW + timedelta(minutes=i), closed=i < 2)
        for i in range(3)
    ]
    adapter.candles_delay_s = 0.05
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    await h.ready()
    first, second = await asyncio.gather(
        h.hub.candles(HL, "sol-perp", Timeframe.M1, limit=500),
        h.hub.candles(HL, "SOL-PERP", Timeframe.M1, limit=500),
    )
    assert len(first) == 3 and first == second
    assert len(adapter.called("get_candles")) == 1  # merged
    await h.hub.candles(HL, "SOL-PERP", Timeframe.M1, limit=500)
    assert len(adapter.called("get_candles")) == 1  # cached
    await h.hub.candles(HL, "SOL-PERP", Timeframe.M1, limit=2)
    assert len(adapter.called("get_candles")) == 2  # another request


async def test_candle_errors(make_hub: Any) -> None:
    adapter = fake(HL)
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    with pytest.raises(VenueNotAvailable, match="still loading"):
        await h.hub.candles(HL, "SOL-PERP", Timeframe.M1)
    await h.ready()
    with pytest.raises(UnknownMarket):
        await h.hub.candles(HL, "XYZ-PERP", Timeframe.M1)
    with pytest.raises(VenueNotAvailable, match="switched off"):
        await h.hub.candles(BN, "SOL-PERP", Timeframe.M1)
    adapter.candles_error = VenueRateLimited(3.2, venue=HL)
    with pytest.raises(VenueRateLimited):
        await h.hub.candles(HL, "SOL-PERP", Timeframe.M1, limit=7)
    adapter.candles_error = VenueUnavailable("HTTP 502", venue=HL)
    with pytest.raises(VenueUnavailable):
        await h.hub.candles(HL, "SOL-PERP", Timeframe.M1, limit=8)
    # A body the adapter could not read is "not available right now", never an internal error.
    adapter.candles_error = VenueDataError("expected a list, got dict", field="c", venue=HL)
    with pytest.raises(VenueNotAvailable) as unreadable:
        await h.hub.candles(HL, "SOL-PERP", Timeframe.M1, limit=9)
    assert str(unreadable.value) == (
        "Hyperliquid market data is not available right now: the venue sent a candle response "
        "that could not be read."
    )
    # The adapter's symbol map dropped the market (a refresh): an unknown market.
    adapter.candles_error = UnknownSymbolError(HL, "SOL-PERP")
    with pytest.raises(UnknownMarket, match=r"Unknown market SOL-PERP on hyperliquid\."):
        await h.hub.candles(HL, "SOL-PERP", Timeframe.M1, limit=10)


async def test_a_refused_stream_is_reported_to_its_sinks(make_hub: Any) -> None:
    adapter = fake(HL)
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    await h.ready()

    async def refuse(*_args: Any) -> None:
        raise VenueUnavailable("subscribe rejected", venue=HL)

    adapter.subscribe_trades = refuse  # type: ignore[method-assign]
    sink = ListSink()
    await h.hub.subscribe(sink, StreamKey("trades", HL, "DOGE-PERP"))
    await wait_until(lambda: len(sink.of(WsError)) == 1)
    error = sink.of(WsError)[0]
    assert error.code == "venue_unavailable"
    assert (
        error.message == "Hyperliquid market data is not available right now: subscribe rejected."
    )
    assert h.hub.status().venues[0].subscriptions.trades == 0


async def test_a_placeholder_status_is_not_implemented() -> None:
    assert STUB_CLASSES[HL](Settings(_env_file=None)).status == AdapterStatus.NOT_IMPLEMENTED


# =========================================================================== live data only


def btc_row(h: Any, venue: VenueId) -> Any:
    return next(r for r in h.hub.tickers_response(venue).tickers if r.symbol == "BTC-PERP")


async def test_a_new_subscriber_never_gets_a_frozen_book(make_hub: Any) -> None:
    h = await make_hub()
    await h.ready()
    adapter = h.adapters[LI]
    key = StreamKey("book", LI, "BTC-PERP")  # a pinned watchlist book
    await wait_until(lambda: "BTC-PERP" in adapter.book_handlers)
    await adapter.emit_book(make_book(LI, "BTC-PERP", received_at=h.clock(), seq=1))
    first = ListSink()
    await h.hub.subscribe(first, key)
    assert [b.seq for b in first.of(WsBook)] == [1]  # a current book goes out at once
    # A quiet market: no change for a minute, the link and the sync intact. Lighter and
    # Binance send a book only when it changes, so this IS the venue's current book.
    h.clock.advance(seconds=60)
    quiet = ListSink()
    await h.hub.subscribe(quiet, key)
    assert [b.seq for b in quiet.of(WsBook)] == [1]
    # The venue disconnects: while it is down a new subscriber gets nothing ...
    adapter.link.connected = False
    gone = ListSink()
    await h.hub.subscribe(gone, key)
    assert gone.of(WsBook) == []
    # ... and the book is dropped, so even after the link is back the pre-disconnect book is
    # never handed out as the current state (the repro: a 10-minute-old book as current).
    await asyncio.sleep(FAST.health_check_s * 5)
    adapter.link.connected = True
    h.clock.advance(minutes=10)
    again = ListSink()
    await h.hub.subscribe(again, key)
    assert again.of(WsBook) == []
    # The next real book goes to everyone again.
    await adapter.emit_book(make_book(LI, "BTC-PERP", received_at=h.clock(), seq=2))
    await wait_until(lambda: [b.seq for b in again.of(WsBook)] == [2])
    status = next(v for v in h.hub.status().venues if v.id == LI)
    book_status = next(b for b in status.books if b.symbol == "BTC-PERP")
    assert book_status.last_update_at == h.clock()  # System Monitoring still sees when


async def test_books_that_keep_arriving_are_pushed_even_when_one_link_is_down(
    make_hub: Any,
) -> None:
    # Binance runs three links and is "connected" only when all are. A book that just arrived
    # on a healthy link is live: it still goes to the subscribers that already have the
    # stream. Only the INITIAL state for a new subscriber needs the venue connected.
    h = await make_hub(venues="binance")
    await h.ready()
    adapter = h.adapters[BN]
    key = StreamKey("book", BN, "DOGE-PERP")
    sink = ListSink()
    await h.hub.subscribe(sink, key)
    await wait_until(lambda: "DOGE-PERP" in adapter.book_handlers)
    adapter.link.connected = False  # e.g. the spot link died
    await adapter.emit_book(make_book(BN, "DOGE-PERP", received_at=h.clock(), seq=7))
    await wait_until(lambda: [b.seq for b in sink.of(WsBook)] == [7])
    newcomer = ListSink()
    await h.hub.subscribe(newcomer, key)
    assert newcomer.of(WsBook) == []


async def test_a_book_the_adapter_resets_is_not_handed_out(make_hub: Any) -> None:
    h = await make_hub(venues="hyperliquid")
    await h.ready()
    adapter = h.adapters[HL]
    key = StreamKey("book", HL, "DOGE-PERP")
    sink = ListSink()
    await h.hub.subscribe(sink, key)
    await wait_until(lambda: "DOGE-PERP" in adapter.book_handlers)
    await adapter.emit_book(make_book(HL, "DOGE-PERP", received_at=h.clock(), seq=1))
    await wait_until(lambda: len(sink.of(WsBook)) == 1)
    adapter.book_reset("doge-perp")  # a sequence gap: the adapter resyncs the book
    late = ListSink()
    await h.hub.subscribe(late, key)
    assert late.of(WsBook) == []  # the pre-gap book is not the venue's state any more
    await adapter.emit_book(make_book(HL, "DOGE-PERP", received_at=h.clock(), seq=2))
    await wait_until(lambda: [b.seq for b in late.of(WsBook)] == [2])
    adapter.book_reset("NOT A SYMBOL")  # never raises into the adapter
    await h.hub.stop()
    adapter.book_reset("DOGE-PERP")  # the listener is removed on stop


async def test_ticker_rows_never_come_from_a_dead_feed(make_hub: Any) -> None:
    adapter = fake(LI)
    adapter.tickers = [
        Ticker(
            venue=LI,
            symbol="BTC-PERP",
            bid=Decimal("100"),
            ask=Decimal("101"),
            mark=Decimal("100.5"),
            ts=FAKE_NOW,
        )
    ]
    h = await make_hub({LI: adapter}, venues="lighter")
    await h.ready()
    await wait_until(lambda: any(r.symbol == "BTC-PERP" for r in h.hub.tickers_response().tickers))
    assert (btc_row(h, LI).price_source, btc_row(h, LI).mid) == ("ticker", Decimal("100.5"))
    # The same cached rows again are not new data: the heartbeat's "venue read" stays put.
    h.state.last_venue_read_at = None
    await asyncio.sleep(adapter.ticker_poll_interval_s * 5)
    assert len(adapter.called("get_tickers")) > 3 and h.state.last_venue_read_at is None
    adapter.tickers = [adapter.tickers[0].evolve(ts=FAKE_NOW + timedelta(seconds=1))]
    await wait_until(lambda: h.state.last_venue_read_at == h.clock())

    # The polls start failing (Lighter: its WebSocket is down). The last good rows count for
    # max(3 polls, 10 s), then the row loses every ticker value: no mid, no spread.
    async def failing() -> list[Ticker]:
        raise VenueUnavailable("the WebSocket that feeds tickers is not connected", venue=LI)

    adapter.get_tickers = failing  # type: ignore[method-assign]
    await asyncio.sleep(adapter.ticker_poll_interval_s * 4)
    assert btc_row(h, LI).price_source == "ticker"  # within 10 s: still shown
    h.clock.advance(seconds=11)
    await wait_until(lambda: btc_row(h, LI).price_source is None)
    row = btc_row(h, LI)
    assert (row.bid, row.ask, row.mid, row.spread_bps, row.mark) == (None, None, None, None, None)
    status = h.hub.status().venues[1]
    assert status.last_error == "tickers: the WebSocket that feeds tickers is not connected"


async def test_a_ticker_older_than_five_minutes_is_never_used(make_hub: Any) -> None:
    adapter = fake(HL)
    adapter.tickers = [
        Ticker(venue=HL, symbol="BTC-PERP", bid=Decimal("1"), ask=Decimal("2"), ts=FAKE_NOW)
    ]
    h = await make_hub({HL: adapter}, venues="hyperliquid")
    await h.ready()
    await wait_until(lambda: any(r.symbol == "BTC-PERP" for r in h.hub.tickers_response().tickers))
    h.clock.advance(seconds=299)
    await asyncio.sleep(adapter.ticker_poll_interval_s * 3)  # the polls keep succeeding
    assert btc_row(h, HL).mid == Decimal("1.5")
    h.clock.advance(seconds=2)  # ... but the ticker's own venue time is now 301 s old
    await asyncio.sleep(adapter.ticker_poll_interval_s * 3)
    assert btc_row(h, HL).mid is None and btc_row(h, HL).price_source is None


# =========================================================================== asset identity


async def test_watchlist_entries_carry_their_cross_venue_asset(make_hub: Any) -> None:
    adapters = {venue: fake(venue) for venue in (HL, LI, BN)}

    def mark(venue: VenueId, symbol: str, price: str) -> Ticker:
        return Ticker(venue=venue, symbol=symbol, mark=Decimal(price), ts=FAKE_NOW)

    adapters[HL].tickers = [mark(HL, "BTC-PERP", "82750"), mark(HL, "ETH-PERP", "2000")]
    adapters[LI].tickers = [
        mark(LI, "BTC-PERP", "82749.7"),
        mark(LI, "ETH-PERP", "2001"),
        mark(LI, "PRL-PERP", "1.4037"),  # the recorded marks (2026-10-10)
    ]
    adapters[BN].tickers = [
        mark(BN, "BTC-PERP", "82760"),
        mark(BN, "ETH-PERP", "2600"),  # 30 % away from the other two: not the same coin
        mark(BN, "PRL-PERP", "0.11245"),
    ]
    h = await make_hub(adapters)
    await h.ready()
    await wait_until(lambda: len(h.hub.tickers_response().tickers) == 8)
    entries = {(e.venue, e.symbol): e for e in h.hub.watchlist_response().entries}
    assert {entries[(v, "BTC-PERP")].asset for v in (HL, LI, BN)} == {"BTC"}
    assert entries[(BN, "BTC-USDC-PERP")].asset == "BTC"  # no price yet: nothing to compare
    # The known clash: two different coins share the ticker PRL. The owner's PRL is Lighter's
    # (D-075), so Lighter's is the asset PRL and Binance's (PRL@binance) is not listed at all.
    assert (BN, "PRL-PERP") not in entries
    assert entries[(LI, "PRL-PERP")].asset == "PRL"
    assert entries[(LI, "PRL-PERP")].asset_note is None  # no other PRL to compare with
    # A clash the table does not know yet is caught by the price check.
    assert entries[(HL, "ETH-PERP")].asset == entries[(LI, "ETH-PERP")].asset == "ETH"
    assert entries[(BN, "ETH-PERP")].asset == "ETH@binance"
    assert entries[(BN, "ETH-PERP")].asset_note == (
        "Its price differs by more than 10 % from ETH on other venues: treated as a different coin."
    )
    assert all(e.asset_note is None for e in entries.values() if e.base in ("BTC", "SOL"))


# =========================================================================== venue limits


async def test_pins_never_take_a_venue_past_fifty_books(make_hub: Any) -> None:
    gate = asyncio.Event()

    class SlowLighter(FakeMarketAdapter.for_venue(LI)):  # type: ignore[misc]
        async def get_markets(self) -> list[MarketMeta]:
            await gate.wait()
            return await super().get_markets()

    markets = markets_for(LI) + [perp_meta(LI, f"C{i}") for i in range(60)]
    adapter = SlowLighter(Settings(_env_file=None), markets=markets)
    h = await make_hub({LI: adapter}, venues="lighter")
    sink = ListSink()
    accepted = 0
    with pytest.raises(TooManySubscriptions, match=r"Lighter already has 50 book subscriptions\."):
        for i in range(60):  # while the markets load, client books leave room for the pins
            await h.hub.subscribe(sink, StreamKey("book", LI, f"C{i}-PERP"))
            accepted += 1
    assert accepted == 50 - MAX_WATCHLIST_PINS
    gate.set()
    await h.ready(LI)
    await wait_until(lambda: len(adapter.called("subscribe_book")) == accepted + 6)
    assert h.hub.status().venues[1].subscriptions.book == accepted + 6 <= 50


async def test_a_new_watchlist_market_takes_the_newest_client_book_slot(make_hub: Any) -> None:
    markets = [m for m in markets_for(BN) if m.symbol != "SOL-USDC-PERP"]
    adapter = fake(BN, markets + [perp_meta(BN, f"C{i}") for i in range(60)])
    config = HubConfig(**{**FAST.__dict__, "markets_refresh_s": 0.1, "unsubscribe_grace_s": 60})
    h = await make_hub({BN: adapter}, venues="binance", config=config)
    await h.ready()
    pins = 7  # BTC, BTC-USDC, ETH, ETH-USDC, HYPE, LIT, SOL (Binance's PRL is another coin)
    await wait_until(lambda: len(adapter.called("subscribe_book")) == pins)
    sink = ListSink()
    clients = 50 - pins
    for i in range(clients):
        await h.hub.subscribe(sink, StreamKey("book", BN, f"C{i}-PERP"))
    with pytest.raises(TooManySubscriptions):
        await h.hub.subscribe(sink, StreamKey("book", BN, f"C{clients}-PERP"))
    adapter.markets.append(perp_meta(BN, "SOL", "USDC"))  # Binance lists it on a refresh
    await wait_until(lambda: ("SOL-USDC-PERP", 50) in adapter.called("subscribe_book"))
    (error,) = sink.of(WsError)
    assert (error.code, error.message) == (
        "too_many_subscriptions",
        "Binance already has 50 book subscriptions.",
    )
    # The newest client stream gave up its slot.
    assert sink.pushed[-1][0] == StreamKey("book", BN, f"C{clients - 1}-PERP")
    assert h.hub.status().venues[2].subscriptions.book == 50


class PacedLighter(FakeMarketAdapter.for_venue(LI)):  # type: ignore[misc]
    """A Lighter-like fake whose subscribe / unsubscribe calls are paced by the hub."""

    control_messages_per_min = 20

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.control_times: list[float] = []

    def _stamp(self) -> None:
        self.control_times.append(asyncio.get_running_loop().time())

    async def subscribe_book(self, *args: Any) -> None:
        self._stamp()
        await super().subscribe_book(*args)

    async def subscribe_candles(self, *args: Any) -> None:
        self._stamp()
        await super().subscribe_candles(*args)

    async def unsubscribe(self, *args: Any, **kwargs: Any) -> None:
        self._stamp()
        await super().unsubscribe(*args, **kwargs)


async def test_rotating_keys_at_the_client_limit_stays_inside_the_venue_budget(
    make_hub: Any,
) -> None:
    # One browser tab rotating streams as fast as it may (20 messages a second) used to cost
    # Lighter a subscribe plus an unsubscribe each time: about 1200 messages a minute against
    # its documented 200. Now the venue sees at most its budget; the rest is refused.
    markets = [perp_meta(LI, f"C{i}") for i in range(80)]
    adapter = PacedLighter(Settings(_env_file=None), markets=markets)
    h = await make_hub({LI: adapter}, venues="lighter")
    await h.ready()
    sink = ListSink()
    refused: list[str] = []
    previous = None
    for i in range(80):
        key = StreamKey("candles", LI, f"C{i}-PERP", Timeframe.M1)
        try:
            await h.hub.subscribe(sink, key)
        except TooManySubscriptions as exc:
            refused.append(str(exc))
        if previous is not None:
            await h.hub.unsubscribe(sink, previous)
        previous = key
        await asyncio.sleep(0.05)  # two client messages per round: 20 a second
    await asyncio.sleep(FAST.unsubscribe_grace_s * 3)
    assert len(adapter.control_times) <= PacedLighter.control_messages_per_min
    assert refused and refused[0].startswith(
        "Lighter subscriptions are changing too fast; try again in "
    )


async def test_an_idle_stream_is_not_evicted_while_the_budget_is_spent(make_hub: Any) -> None:
    class Paced(FakeMarketAdapter.for_venue(BN)):  # type: ignore[misc]
        control_messages_per_min = 51

    markets = [perp_meta(BN, f"C{i}") for i in range(60)]
    adapter = Paced(Settings(_env_file=None), markets=markets)
    config = HubConfig(**{**FAST.__dict__, "unsubscribe_grace_s": 60.0})
    h = await make_hub({BN: adapter}, venues="binance", config=config)
    await h.ready()
    sink = ListSink()
    for i in range(50):
        await h.hub.subscribe(sink, StreamKey("trades", BN, f"C{i}-PERP"))
    await h.hub.unsubscribe(sink, StreamKey("trades", BN, "C0-PERP"))  # idle, in its grace
    # Making room would cost an unsubscribe AND a subscribe; only one call is left.
    with pytest.raises(TooManySubscriptions, match="changing too fast"):
        await h.hub.subscribe(sink, StreamKey("trades", BN, "C55-PERP"))
    await asyncio.sleep(0.05)
    assert adapter.called("unsubscribe") == []  # nothing was evicted for it
    assert h.hub.status().venues[2].subscriptions.trades == 50


async def test_queued_venue_calls_are_paced_and_skipped_when_no_longer_needed(
    make_hub: Any,
) -> None:
    gate = asyncio.Event()

    class SlowPaced(PacedLighter):
        control_messages_per_min = 2

        async def get_markets(self) -> list[MarketMeta]:
            await gate.wait()
            return await super().get_markets()

    adapter = SlowPaced(Settings(_env_file=None), markets=markets_for(LI))
    config = HubConfig(**{**FAST.__dict__, "control_window_s": 0.3})
    h = await make_hub({LI: adapter}, venues="lighter", config=config)
    sink = ListSink()
    # Accepted while the markets load (the budget has room for two calls).
    await h.hub.subscribe(sink, StreamKey("candles", LI, "DOGE-PERP", Timeframe.M1))
    await h.hub.subscribe(sink, StreamKey("trades", LI, "DOGE-PERP"))
    with pytest.raises(TooManySubscriptions, match="changing too fast"):
        await h.hub.subscribe(sink, StreamKey("book", LI, "DOGE-PERP"))
    gate.set()  # 6 pins + 2 streams = 8 calls at 2 per 0.3 s
    await h.ready(LI)
    await h.hub.unsubscribe(sink, StreamKey("trades", LI, "DOGE-PERP"))  # gone before its turn
    await wait_until(lambda: len(adapter.called("subscribe_book")) == 6, timeout_s=5.0)
    await wait_until(lambda: len(adapter.called("subscribe_candles")) == 1, timeout_s=5.0)
    await asyncio.sleep(0.5)
    assert adapter.called("subscribe_trades") == [] and adapter.called("unsubscribe") == []
    times = adapter.control_times
    assert len(times) == 7
    # Never more than 2 calls in any 0.3 s (minus a little timer slack).
    assert all(later - earlier >= 0.25 for earlier, later in zip(times, times[2:], strict=False))


async def test_adapter_call_locks_are_forgotten_with_their_streams(make_hub: Any) -> None:
    h = await make_hub(venues="binance")
    await h.ready()
    adapter = h.adapters[BN]
    sink = ListSink()
    symbols = ["BTC-PERP", "ETH-PERP", "SOL-PERP", "DOGE-PERP", "SOL/USDC"]
    keys = [StreamKey("candles", BN, s, tf) for s in symbols for tf in Timeframe]
    for key in keys:
        await h.hub.subscribe(sink, key)
    for key in keys:
        await h.hub.unsubscribe(sink, key)
    await wait_until(lambda: len(adapter.called("unsubscribe")) == len(keys))
    await wait_until(lambda: not h.hub._op_locks)  # no lock outlives its stream


# ================================================================ grid accessors (Phase 3)


async def test_market_meta_for_the_grid_api(make_hub: Any) -> None:
    off = await make_hub(enabled=False)
    with pytest.raises(MarketDataDisabled):
        off.hub.market_meta(LI, "SOL-PERP")
    h = await make_hub()
    await h.ready()
    assert h.hub.market_meta(LI, "sol-perp") == perp_meta(LI, "SOL")  # normalised symbol
    with pytest.raises(UnknownMarket, match=r"Unknown market XYZ-PERP on lighter\."):
        h.hub.market_meta(LI, "XYZ-PERP")
    with pytest.raises(VenueNotAvailable) as no_data:
        h.hub.market_meta(VenueId.OKX, "SOL-PERP")
    assert no_data.value.reason == "it arrives in Phase 6"


async def test_market_meta_while_the_markets_load(make_hub: Any) -> None:
    gate = asyncio.Event()

    class SlowLighter(FakeMarketAdapter.for_venue(LI)):  # type: ignore[misc]
        async def get_markets(self) -> list[MarketMeta]:
            await gate.wait()
            return await super().get_markets()

    h = await make_hub(
        {LI: SlowLighter(Settings(_env_file=None), markets=markets_for(LI))}, venues="lighter"
    )
    await wait_until(lambda: bool(h.adapters[LI].called("connect")))
    with pytest.raises(VenueNotAvailable) as loading:
        h.hub.market_meta(LI, "SOL-PERP")
    assert str(loading.value) == (
        "Lighter market data is not available right now: its markets are still loading."
    )
    gate.set()
    await h.ready(LI)
    assert h.hub.market_meta(LI, "SOL-PERP").symbol == "SOL-PERP"


async def test_live_book_only_while_it_is_current(make_hub: Any) -> None:
    h = await make_hub(venues="lighter")
    await h.ready()
    key = StreamKey("book", LI, "SOL-PERP")  # pinned by the watchlist
    assert h.hub.live_book(LI, "SOL-PERP") is None  # no book yet
    book = make_book(LI, "SOL-PERP", bids=[("110.299", "5.2")], asks=[("110.300", "4")])
    h.hub.on_book(key, book)
    assert h.hub.live_book(LI, "sol-perp") == book
    assert h.hub.live_book(LI, "DOGE-PERP") is None  # nobody subscribed it
    assert h.hub.live_book(LI, "not a symbol") is None
    assert h.hub.live_book(VenueId.OKX, "SOL-PERP") is None
    h.adapters[LI].link.connected = False  # the venue went down: never a frozen book
    assert h.hub.live_book(LI, "SOL-PERP") is None


async def test_live_ticker(make_hub: Any) -> None:
    adapter = fake(LI)
    adapter.tickers = [Ticker(venue=LI, symbol="SOL-PERP", mid=Decimal("110.3"), ts=FAKE_NOW)]
    h = await make_hub({LI: adapter}, venues="lighter")
    await h.ready()
    await wait_until(lambda: h.hub.live_ticker(LI, "SOL-PERP") is not None)
    ticker = h.hub.live_ticker(LI, "SOL-PERP")
    assert ticker is not None and ticker.mid == Decimal("110.3")
    assert h.hub.live_ticker(LI, "BTC-PERP") is None  # no ticker row
    assert h.hub.live_ticker(HL, "SOL-PERP") is None  # switched off here
    assert h.hub.live_ticker(LI, "??") is None
    h.clock.advance(seconds=301)  # the ticker's own venue time is now too old
    assert h.hub.live_ticker(LI, "SOL-PERP") is None


async def test_the_rest_budget_names_its_unit(make_hub: Any) -> None:
    class RequestCounting(FakeMarketAdapter.for_venue(LI)):  # type: ignore[misc]
        rest_budget_unit = "requests"

    lighter = RequestCounting(Settings(_env_file=None), markets=markets_for(LI))
    h = await make_hub({LI: lighter, HL: fake(HL)}, venues="hyperliquid,lighter")
    await h.ready()
    await wait_until(lambda: all(v.rest_budget is not None for v in h.hub.status().venues[:2]))
    units = {v.id: v.rest_budget.unit for v in h.hub.status().venues if v.rest_budget}
    assert units == {HL: "weight", LI: "requests"}
