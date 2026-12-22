"""Binance pure parsers against recorded public responses (tests/fixtures/binance/README.md).

Pins what the adapter makes of real Binance data: which markets exist and their exact tick /
lot / minimum values, the USDC-perp allowlist and the exclusions (D-027, D-055, D-061), the
funding sign and unit (a fraction per the symbol's own interval, confirmed), ticker joins,
the aggTrade taker side and the candle closed flag. No network.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from market_fakes import fixture_text

from app.domain.enums import MarketType, Side, Timeframe, VenueId
from app.domain.funding import require_confirmed_funding
from app.domain.models import MarketMeta
from app.venues.binance import parse as P
from app.venues.binance.constants import (
    LINK_FUTURES_MARKET,
    LINK_FUTURES_PUBLIC,
    LINK_SPOT,
    LINK_URLS,
    STREAM_ROUTES,
    Product,
    depth_stream,
    futures_klines_weight,
    kline_stream,
    trade_stream,
)
from app.venues.common.jsonparse import loads
from app.venues.common.symbol_map import SymbolMap
from app.venues.errors import VenueDataError

B = VenueId.BINANCE
RECEIVED = datetime(2026, 10, 10, 14, 13, 13, tzinfo=UTC)


def fx(name: str) -> Any:
    return loads(fixture_text("binance", name))


def futures_markets() -> P.ParsedMarkets:
    return P.parse_futures_markets(fx("futures_exchangeInfo.json"))


def spot_markets() -> P.ParsedMarkets:
    return P.parse_spot_markets(fx("spot_exchangeInfo.json"))


def symbol_map() -> SymbolMap:
    return SymbolMap.build(B, futures_markets().refs + spot_markets().refs)


def metas() -> dict[str, MarketMeta]:
    return {m.symbol: m for m in futures_markets().metas + spot_markets().metas}


def perp(base: str, quote: str, tick: str, lot: str, min_size: str, notional: str) -> MarketMeta:
    settle = "USDC" if quote == "USDC" else None
    return MarketMeta(
        venue=B,
        symbol=f"{base}-{settle}-PERP" if settle else f"{base}-PERP",
        market_type=MarketType.PERP,
        base=base,
        quote=quote,
        tick_size=Decimal(tick),
        lot_size=Decimal(lot),
        min_size=Decimal(min_size),
        min_notional=Decimal(notional),
    )


# --------------------------------------------------------------------------- markets


# Every watchlist market Binance lists (observed 2026-10-10): the six USDT perps, and USDC
# perps for BTC, ETH and SOL only. Values exactly as exchangeInfo spells them.
WATCHLIST_PERPS = [
    perp("BTC", "USDT", "0.10", "0.001", "0.001", "50"),
    perp("ETH", "USDT", "0.01", "0.001", "0.001", "20"),
    perp("SOL", "USDT", "0.0100", "0.01", "0.01", "5"),
    perp("HYPE", "USDT", "0.00100", "0.01", "0.01", "5"),
    perp("LIT", "USDT", "0.000100", "0.1", "0.1", "5"),
    perp("PRL", "USDT", "0.0001000", "1", "1", "5"),
    perp("BTC", "USDC", "0.1", "0.001", "0.001", "50"),
    perp("ETH", "USDC", "0.01", "0.001", "0.001", "20"),
    perp("SOL", "USDC", "0.0100", "0.01", "0.01", "5"),
]


@pytest.mark.parametrize("expected", WATCHLIST_PERPS, ids=lambda m: m.symbol)
def test_watchlist_perps_have_the_exact_venue_values(expected: MarketMeta) -> None:
    got = metas()[expected.symbol]
    assert got == expected
    # The venue's own spelling survives (trailing zeros included): no float on the way.
    assert str(got.tick_size) == str(expected.tick_size)
    assert got.max_leverage is None  # not public on Binance
    assert got.maker_fee is None and got.taker_fee is None  # account-specific (D-060)
    assert got.max_price_sig_figs is None


def test_allowlisted_bases_without_a_usdc_perp_are_simply_absent() -> None:
    listed = metas()
    for base in ("HYPE", "LIT", "PRL"):
        assert f"{base}-USDC-PERP" not in listed


def test_spot_pairs_quoted_in_usdt_or_usdc_are_listed_with_their_filters() -> None:
    sol = metas()["SOL/USDC"]
    assert sol == MarketMeta(
        venue=B,
        symbol="SOL/USDC",
        market_type=MarketType.SPOT,
        base="SOL",
        quote="USDC",
        tick_size=Decimal("0.01000000"),
        lot_size=Decimal("0.00100000"),
        min_size=Decimal("0.00100000"),
        min_notional=Decimal("5.00000000"),  # from the NOTIONAL filter
    )
    assert {"BTC/USDT", "BTC/USDC", "SOL/USDT", "HYPE/USDC", "HYPE/USDT"} <= set(metas())


@pytest.mark.parametrize(
    "venue_symbol",
    [
        "ETHBTC",  # quote BTC
        "BTCUSD1",  # quote USD1
        "BTCU",  # quote U
        "XRPUSDC",  # a USDC perp outside the allowlist (D-055)
        "BNBUSDC",
        "DOGEUSDC",
        "XAUUSDT",  # TRADIFI_PERPETUAL
        "OMGUSDT",  # SETTLING
        "GAIBUSDT",  # PENDING_TRADING
        "BTCUSDT_261225",  # dated contract
        "币安人生USDT",  # non-ASCII symbol
    ],
)
def test_futures_exclusions(venue_symbol: str) -> None:
    parsed = futures_markets()
    assert venue_symbol not in {ref.venue_symbol for ref in parsed.refs}
    assert any(item.startswith(venue_symbol + " ") for item in parsed.excluded)
    assert parsed.invalid == ()  # exclusions are not parse errors


def test_spot_exclusions_other_quotes_and_non_ascii() -> None:
    parsed = spot_markets()
    names = {ref.venue_symbol for ref in parsed.refs}
    for name in ("ETHBTC", "LTCBTC", "BNBETH", "LINKETH", "币安人生USDT", "币安人生USDC"):
        assert name not in names
    assert parsed.invalid == ()


def test_server_weight_limits_come_from_rate_limits() -> None:
    assert futures_markets().server_weight_limit == 2400
    assert spot_markets().server_weight_limit == 6000


def test_symbol_map_solusdc_is_both_a_perp_and_a_spot_pair() -> None:
    symbols = symbol_map()
    assert symbols.collisions == () and symbols.invalid == ()
    assert symbols.ref("SOL-USDC-PERP").venue_symbol == "SOLUSDC"
    assert symbols.ref("SOL/USDC").venue_symbol == "SOLUSDC"
    assert symbols.from_venue("SOLUSDC", MarketType.PERP) == "SOL-USDC-PERP"
    assert symbols.from_venue("SOLUSDC", MarketType.SPOT) == "SOL/USDC"
    assert symbols.from_venue("SOLUSDT", MarketType.PERP) == "SOL-PERP"  # USDT = BASE-PERP
    assert symbols.by_key("SOLUSDC", MarketType.PERP).symbol == "SOL-USDC-PERP"
    assert symbols.ref("1000PEPE-PERP").venue_symbol == "1000PEPEUSDT"  # name kept, no rescale


def test_off_grid_minimums_and_unparseable_markets_are_left_out() -> None:
    parsed = P.parse_futures_markets(fx("synthetic/futures_exchangeInfo_edge.json"))
    assert [m.symbol for m in parsed.metas] == ["SOL-PERP"]
    assert parsed.off_grid == ("OFFPUSDT", "OFFQUSDT")  # minPrice / minQty off the grid
    assert [item.split(" ")[0] for item in parsed.invalid] == ["NONOTUSDT", "BADTUSDT"]
    assert any(item.startswith("ABCDEFGHIJKLMNOPQRSTUUSDT ") for item in parsed.excluded)


def test_spot_min_notional_fallback_and_not_tradable_pairs() -> None:
    parsed = P.parse_spot_markets(fx("synthetic/spot_exchangeInfo_edge.json"))
    by_symbol = {m.symbol: m for m in parsed.metas}
    assert by_symbol["OLD/USDC"].min_notional == Decimal("10.00000000")  # MIN_NOTIONAL
    assert "HALT/USDC" not in by_symbol
    assert any(item.startswith("HALTUSDC ") for item in parsed.excluded)


def test_on_grid_is_exact() -> None:
    assert P.on_grid(Decimal("556.80"), Decimal("0.10"))
    assert P.on_grid(Decimal("0"), Decimal("0.01"))
    assert not P.on_grid(Decimal("0.4250"), Decimal("0.0100"))
    assert not P.on_grid(Decimal("1"), Decimal("0"))


# --------------------------------------------------------------------------- routes


def test_streams_are_routed_to_the_right_link() -> None:
    # A stream on the wrong route is SILENTLY empty (docs/venues/binance.md, Gotcha 1).
    assert LINK_URLS[LINK_FUTURES_PUBLIC] == "wss://fstream.binance.com/public/stream"
    assert LINK_URLS[LINK_FUTURES_MARKET] == "wss://fstream.binance.com/market/stream"
    assert LINK_URLS[LINK_SPOT] == "wss://stream.binance.com:9443/stream"
    assert STREAM_ROUTES[(Product.FUTURES, "book")] == LINK_FUTURES_PUBLIC
    assert STREAM_ROUTES[(Product.FUTURES, "trades")] == LINK_FUTURES_MARKET
    assert STREAM_ROUTES[(Product.FUTURES, "candles")] == LINK_FUTURES_MARKET
    for channel in ("book", "trades", "candles"):
        assert STREAM_ROUTES[(Product.SPOT, channel)] == LINK_SPOT
    assert depth_stream("SOLUSDC") == "solusdc@depth@100ms"
    assert trade_stream("SOLUSDT") == "solusdt@aggTrade"
    assert kline_stream("BTCUSDT", Timeframe.H12) == "btcusdt@kline_12h"


@pytest.mark.parametrize(
    ("limit", "weight"), [(1, 1), (99, 1), (100, 2), (499, 2), (500, 5), (1000, 5), (1001, 10)]
)
def test_futures_klines_weight_table(limit: int, weight: int) -> None:
    assert futures_klines_weight(limit) == weight


# --------------------------------------------------------------------------- funding


def test_funding_intervals_4h_and_8h() -> None:
    intervals, errors = P.parse_funding_intervals(fx("futures_fundingInfo.json"))
    assert errors == 0
    assert intervals["SOLUSDC"] == 8
    assert intervals["LITUSDT"] == 4
    assert intervals["BTCUSDT"] == 8
    assert "BCHUSD_PERP" in intervals  # a COIN-M symbol that is in no exchangeInfo we read


@pytest.mark.parametrize(
    ("name", "symbol", "hours", "rate"),
    [
        ("futures_premiumIndex_SOLUSDC.json", "SOL-USDC-PERP", 8, "0.00010000"),
        ("futures_premiumIndex_LITUSDT.json", "LIT-PERP", 4, "0.00005000"),
    ],
)
def test_funding_rate_is_a_signed_fraction_per_interval_and_confirmed(
    name: str, symbol: str, hours: int, rate: str
) -> None:
    funding = P.parse_premium_index(fx(name), symbol, hours)
    assert funding.rate == Decimal(rate)  # lastFundingRate as is: already a fraction
    assert str(funding.rate) == rate
    assert funding.interval_hours == hours
    assert funding.unit_confirmed is True  # Binance's unit is documented (D-059)
    assert require_confirmed_funding(funding) == Decimal(rate)
    assert funding.next_funding_time == datetime(2026, 10, 10, 16, 0, tzinfo=UTC)
    assert funding.ts == datetime(2026, 10, 10, 14, 13, 13, tzinfo=UTC)


def test_negative_funding_keeps_its_sign() -> None:
    rows = P.rows_by_symbol(fx("futures_premiumIndex.json"), "premiumIndex")
    funding = P.parse_premium_index(rows["BTCUSDT"], "BTC-PERP", 8)
    assert funding.rate == Decimal("-0.00001402")  # negative = shorts pay longs


# --------------------------------------------------------------------------- tickers


def futures_batch(book_name: str = "futures_bookTicker.json", **kwargs: Any) -> P.TickerBatch:
    intervals = kwargs.pop("intervals", None)
    if intervals is None:
        intervals, _ = P.parse_funding_intervals(fx("futures_fundingInfo.json"))
    symbols = symbol_map()
    return P.build_futures_tickers(
        fx("futures_ticker_24hr.json"),
        fx(book_name),
        fx("futures_premiumIndex.json"),
        refs=[symbols.ref(s) for s in symbols.symbols],
        intervals=intervals,
        received_at=RECEIVED,
    )


def test_futures_tickers_join_the_three_bulk_sources() -> None:
    batch = futures_batch()
    assert batch.errors == 0 and batch.crossed == ()
    by_symbol = {t.symbol: t for t in batch.tickers}
    assert set(by_symbol) == {m.symbol for m in futures_markets().metas}  # perps only
    sol = by_symbol["SOL-USDC-PERP"]
    assert (sol.bid, sol.ask) == (Decimal("109.6900"), Decimal("109.7000"))
    assert sol.last == Decimal("109.7000")
    assert sol.mark == Decimal("109.70000000")
    assert sol.volume_24h_quote == Decimal("161389475.9660")
    assert sol.mid is None  # Binance publishes none; the hub computes it
    assert sol.funding is not None and sol.funding.rate == Decimal("0.00010000")
    assert sol.funding.interval_hours == 8 and sol.funding.unit_confirmed is True
    assert sol.ts == datetime(2026, 10, 10, 14, 13, 12, 1000, tzinfo=UTC)  # newest venue time
    lit = by_symbol["LIT-PERP"]
    assert lit.funding is not None and lit.funding.interval_hours == 4


def test_a_symbol_missing_from_funding_info_gets_no_funding() -> None:
    intervals, _ = P.parse_funding_intervals(fx("futures_fundingInfo.json"))
    intervals.pop("SOLUSDC")  # never assume 8 h
    by_symbol = {t.symbol: t for t in futures_batch(intervals=intervals).tickers}
    assert by_symbol["SOL-USDC-PERP"].funding is None
    assert by_symbol["SOL-USDC-PERP"].mark is not None  # the rest of the row stays


def test_crossed_zero_and_unreadable_book_tickers() -> None:
    batch = futures_batch("synthetic/futures_bookTicker_edge.json")
    by_symbol = {t.symbol: t for t in batch.tickers}
    sol = by_symbol["SOL-USDC-PERP"]  # locked pair: bid and ask dropped, row kept
    assert sol.bid is None and sol.ask is None and sol.last is not None
    assert batch.crossed == ("SOL-USDC-PERP",)
    btc = by_symbol["BTC-PERP"]  # "0.00" bid = no bid
    assert btc.bid is None and btc.ask == Decimal("82757.00")
    assert "ETH-PERP" not in by_symbol and batch.errors == 1  # a negative price: row skipped


def test_spot_tickers_use_the_receive_time() -> None:
    symbols = symbol_map()
    batch = P.build_spot_tickers(
        fx("spot_ticker_24hr_mini.json"),
        fx("spot_bookTicker.json"),
        refs=[symbols.ref(s) for s in symbols.symbols],
        received_at=RECEIVED,
    )
    by_symbol = {t.symbol: t for t in batch.tickers}
    assert set(by_symbol) == {m.symbol for m in spot_markets().metas}
    sol = by_symbol["SOL/USDC"]
    assert sol.ts == RECEIVED and sol.funding is None and sol.mark is None
    assert sol.bid is not None and sol.ask is not None and sol.bid < sol.ask
    assert sol.volume_24h_quote is not None


# --------------------------------------------------------------------------- books


def test_depth_snapshot_and_events_parse_to_exact_decimals() -> None:
    snapshot = P.parse_depth_snapshot(fx("futures_depth_SOLUSDC.json"))
    assert snapshot.last_update_id == 11782594216418
    assert len(snapshot.bids) == len(snapshot.asks) == 1000
    assert snapshot.bids[0] == (Decimal("109.6700"), Decimal("249.33"))
    assert str(snapshot.bids[0][0]) == "109.6700"
    assert snapshot.event_time == datetime(2026, 10, 10, 14, 13, 16, 949000, tzinfo=UTC)
    spot = P.parse_depth_snapshot(fx("spot_depth_SOLUSDC.json"))
    assert spot.event_time is None and spot.last_update_id == 6916329945

    frames = fixture_text("binance", "ws_futures_depth_SOLUSDC.jsonl").splitlines()
    event = P.parse_depth_event(loads(frames[1])["data"], RECEIVED, futures=True)
    assert (event.first_id, event.final_id, event.prev_final_id) == (
        11782594022492,
        11782594027218,
        11782594016889,
    )
    assert event.event_time == datetime(2026, 10, 10, 14, 13, 14, 607000, tzinfo=UTC)
    spot_frames = fixture_text("binance", "ws_spot_depth_SOLUSDC.jsonl").splitlines()
    spot_event = P.parse_depth_event(loads(spot_frames[1])["data"], RECEIVED, futures=False)
    assert spot_event.prev_final_id is None
    assert spot_event.bids == ((Decimal("109.73000000"), Decimal("71.25200000")),)


def test_a_depth_event_with_a_float_or_missing_field_is_refused() -> None:
    frames = fixture_text("binance", "ws_futures_depth_SOLUSDC.jsonl").splitlines()
    data = json.loads(frames[1])["data"]
    data["pu"] = None
    with pytest.raises(VenueDataError):
        P.parse_depth_event(data, RECEIVED, futures=True)
    raw = '{"e":"depthUpdate","E":1,"U":1,"u":2,"pu":0,"b":[[109.67,"1"]],"a":[]}'
    parsed = loads(raw)  # a JSON number becomes a Decimal from its text, never a float
    event = P.parse_depth_event(parsed, RECEIVED, futures=True)
    assert event.bids == ((Decimal("109.67"), Decimal("1")),)


# --------------------------------------------------------------------------- trades


def ws_data(name: str, stream_suffix: str) -> list[dict[str, Any]]:
    out = []
    for line in fixture_text("binance", name).splitlines():
        msg = loads(line)
        if isinstance(msg, dict) and str(msg.get("stream", "")).endswith(stream_suffix):
            out.append(msg["data"])
    return out


def test_agg_trade_taker_side_is_sell_when_the_buyer_is_the_maker() -> None:
    trades = [
        P.parse_agg_trade(d, "SOL-PERP") for d in ws_data("ws_futures_market.jsonl", "@aggTrade")
    ]
    assert len(trades) == 17
    agg_id, first = trades[0]
    assert agg_id == 1104682425
    assert (first.side, first.price, first.size) == (Side.BUY, Decimal("109.7800"), Decimal("0.67"))
    assert first.ts == datetime(2026, 10, 10, 14, 13, 41, 46000, tzinfo=UTC)  # T, not E
    for data, (_, trade) in zip(
        ws_data("ws_futures_market.jsonl", "@aggTrade"), trades, strict=True
    ):
        assert trade.side == (Side.SELL if data["m"] else Side.BUY)
        assert trade.trade_id == str(data["a"])
        assert str(trade.price) == data["p"] and str(trade.size) == data["q"]
    assert {t.side for _, t in trades} == {Side.BUY, Side.SELL}


def test_spot_agg_trade() -> None:
    _, trade = P.parse_agg_trade(ws_data("ws_spot_market.jsonl", "@aggTrade")[0], "SOL/USDT")
    assert trade.side == Side.SELL  # recorded with m=true
    assert trade.price == Decimal("109.82000000") and trade.size == Decimal("0.31000000")
    assert trade.ts == datetime(2026, 10, 10, 14, 13, 39, 959000, tzinfo=UTC)


# --------------------------------------------------------------------------- candles


def test_ws_kline_closed_flag_is_the_venues_own() -> None:
    bars = [
        P.parse_ws_kline(d, "BTC-PERP", Timeframe.M1)
        for d in ws_data("ws_futures_market.jsonl", "@kline_1m")
    ]
    closed = [bar for bar in bars if bar.closed]
    assert len(closed) == 1  # recorded across one minute boundary
    assert closed[0].open_time == datetime(2026, 10, 10, 14, 13, tzinfo=UTC)
    later = [bar for bar in bars if bar.open_time > closed[0].open_time]
    assert later and not any(bar.closed for bar in later)
    with pytest.raises(VenueDataError):  # an event for another interval is refused
        P.parse_ws_kline(
            ws_data("ws_futures_market.jsonl", "@kline_1m")[0], "BTC-PERP", Timeframe.M15
        )


def test_spot_kline_of_an_empty_new_bar() -> None:
    bars = [
        P.parse_ws_kline(d, "SOL/USDC", Timeframe.M1)
        for d in ws_data("ws_spot_market.jsonl", "@kline_1m")
    ]
    assert [bar.closed for bar in bars] == [False, True, False]
    assert bars[-1].volume == Decimal("0.00000000")  # no trade yet in the new bar


def test_rest_klines_closed_from_the_venue_clock() -> None:
    venue_now = P.parse_server_time(fx("futures_time.json"))
    assert venue_now == datetime(2026, 10, 10, 14, 13, 12, 645000, tzinfo=UTC)
    candles, errors = P.parse_rest_klines(
        fx("futures_klines_BTCUSDT_1m.json"), "BTC-PERP", Timeframe.M1, venue_now
    )
    assert errors == 0 and len(candles) == 100
    assert [c.open_time for c in candles] == sorted({c.open_time for c in candles})
    assert candles[-1].open_time == datetime(2026, 10, 10, 14, 13, tzinfo=UTC)
    assert candles[-1].closed is False  # 14:13 + 1 min > 14:13:12.645
    assert all(c.closed for c in candles[:-1])
    # One minute later in venue time the same response would be all closed.
    later, _ = P.parse_rest_klines(
        fx("futures_klines_BTCUSDT_1m.json"),
        "BTC-PERP",
        Timeframe.M1,
        venue_now + timedelta(minutes=1),
    )
    assert all(c.closed for c in later)
    first = candles[0]
    assert str(first.open) == fx("futures_klines_BTCUSDT_1m.json")[0][1]  # exact text


def test_rest_klines_without_a_venue_clock_only_the_newest_is_open() -> None:
    candles, _ = P.parse_rest_klines(
        fx("spot_klines_SOLUSDC_1m.json"), "SOL/USDC", Timeframe.M1, None
    )
    assert [c.closed for c in candles[-2:]] == [True, False]
    assert sum(not c.closed for c in candles) == 1


def test_a_bad_kline_row_is_skipped_and_counted() -> None:
    rows = fx("futures_klines_BTCUSDT_1m.json")[:3]
    rows[1] = [rows[1][0], "oops", *rows[1][2:]]
    candles, errors = P.parse_rest_klines(rows, "BTC-PERP", Timeframe.M1, None)
    assert errors == 1 and len(candles) == 2
