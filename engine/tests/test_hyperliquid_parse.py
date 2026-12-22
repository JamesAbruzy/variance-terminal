"""Hyperliquid pure parsers against recorded mainnet responses (tests/fixtures/hyperliquid).

Pins what the venue really sends (D-066): numbers straight to Decimal, tick / lot / minimum
notional from the metadata, the symbol mapping (``kPEPE`` -> ``KPEPE-PERP``, ``@107`` ->
``HYPE/USDC``), the spot context join on ``coin``, and the funding sign, unit and interval.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from market_fakes import fixture_text

from app.domain.enums import MarketType, Side, Timeframe, VenueId
from app.domain.models import MarketMeta
from app.venues.common.jsonparse import loads, ms_to_dt
from app.venues.common.symbol_map import SymbolMap
from app.venues.errors import UnknownSymbolError, VenueDataError
from app.venues.hyperliquid import parse

HL = VenueId.HYPERLIQUID
RECEIVED = datetime(2026, 10, 10, 14, 10, 15, 953000, tzinfo=UTC)


def load(name: str) -> Any:
    return loads(fixture_text("hyperliquid", name))


def frames(name: str) -> list[Any]:
    return [loads(line) for line in fixture_text("hyperliquid", name).splitlines() if line]


def markets() -> parse.MarketsReport:
    return parse.parse_markets(load("metaAndAssetCtxs.json"), load("spotMetaAndAssetCtxs.json"))


def symbol_map(report: parse.MarketsReport | None = None) -> SymbolMap:
    report = report or markets()
    return SymbolMap.build(HL, [listing.ref for listing in report.listings])


def by_symbol(report: parse.MarketsReport) -> dict[str, parse.Listing]:
    return {listing.meta.symbol: listing for listing in report.listings}


# --------------------------------------------------------------------------- markets


def perp(base: str, tick: str, lot: str, leverage: str) -> MarketMeta:
    return MarketMeta(
        venue=HL,
        symbol=f"{base}-PERP",
        market_type=MarketType.PERP,
        base=base,
        quote="USDC",
        tick_size=Decimal(tick),
        lot_size=Decimal(lot),
        min_size=Decimal(lot),
        min_notional=Decimal("10"),
        max_leverage=Decimal(leverage),
        maker_fee=None,
        taker_fee=None,
        max_price_sig_figs=5,
    )


@pytest.mark.parametrize(
    "expected",
    [
        # szDecimals 5 / 4 / 2 / 2 / 0 -> tick 10^-(6 - sz), lot 10^-sz (recorded 2026-10-10)
        perp("BTC", "0.1", "0.00001", "40"),
        perp("ETH", "0.01", "0.0001", "25"),
        perp("SOL", "0.0001", "0.01", "20"),
        perp("HYPE", "0.0001", "0.01", "10"),
        perp("LIT", "0.000001", "1", "5"),
    ],
    ids=lambda meta: meta.symbol,
)
def test_watchlist_perps_have_the_exact_metadata(expected: MarketMeta) -> None:
    assert by_symbol(markets())[expected.symbol].meta == expected


def test_the_watchlist_as_observed_no_prl_and_never_a_usdc_alias() -> None:
    symbols = set(by_symbol(markets()))
    assert {"BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "LIT-PERP"} <= symbols
    assert "PRL-PERP" not in symbols  # Hyperliquid had no PRL perp on 2026-10-10 (§2)
    assert not any("-USDC-PERP" in symbol for symbol in symbols)  # it would be an alias (D-055)


def test_delisted_perps_are_left_out() -> None:
    universe = load("metaAndAssetCtxs.json")[0]["universe"]
    delisted = {asset["name"] for asset in universe if asset.get("isDelisted")}
    assert len(delisted) == 56 and "MATIC" in delisted
    report = markets()
    perps = [lst for lst in report.listings if lst.meta.market_type == MarketType.PERP]
    assert len(perps) == len(universe) - len(delisted) == 178
    assert not {lst.ref.venue_symbol for lst in perps} & delisted
    assert report.bad_rows == 0 and report.skipped_names == []


def test_k_prefixed_perp_keeps_its_venue_name() -> None:
    listing = by_symbol(markets())["KPEPE-PERP"]
    assert (listing.ref.venue_symbol, listing.ref.venue_key) == ("kPEPE", "kPEPE")
    assert listing.meta.base == "KPEPE"
    symbols = symbol_map()
    assert symbols.ref("KPEPE-PERP").venue_symbol == "kPEPE"  # never "KPEPE" (D-027)
    assert symbols.from_venue("kPEPE", MarketType.PERP) == "KPEPE-PERP"
    with pytest.raises(UnknownSymbolError):
        symbols.from_venue("KPEPE", MarketType.PERP)


def test_spot_pairs_use_on_chain_names_and_pair_ids() -> None:
    report = markets()
    listed = by_symbol(report)
    hype = listed["HYPE/USDC"]
    assert (hype.ref.venue_symbol, hype.ref.venue_key) == ("@107", "@107")  # not canonical
    assert listed["UBTC/USDC"].ref.venue_symbol == "@142"  # the web app shows "BTC/USDC"
    assert listed["PURR/USDC"].ref.venue_symbol == "PURR/USDC"  # the one canonical pair
    assert "BTC/USDC" not in listed
    symbols = symbol_map(report)
    assert symbols.from_venue("@107", MarketType.SPOT) == "HYPE/USDC"
    assert symbols.ref("HYPE/USDC").venue_symbol == "@107"


def test_only_usdc_quoted_spot_pairs_are_listed() -> None:
    meta = load("spotMetaAndAssetCtxs.json")[0]
    names = {token["index"]: token["name"] for token in meta["tokens"]}
    quotes = [names[pair["tokens"][1]] for pair in meta["universe"]]
    assert {"USDH", "USDT0", "USDE"} <= set(quotes)  # the fixture holds the other quotes
    spots = [lst for lst in markets().listings if lst.meta.market_type == MarketType.SPOT]
    assert len(spots) == quotes.count("USDC") == 313
    assert {lst.meta.quote for lst in spots} == {"USDC"}
    assert not any(lst.ref.venue_symbol in ("@207", "@232", "@255") for lst in spots)  # HYPE/other


def test_spot_metadata_comes_from_the_base_token() -> None:
    listed = by_symbol(markets())
    hype = listed["HYPE/USDC"].meta  # HYPE token: szDecimals 2
    assert (hype.tick_size, hype.lot_size, hype.min_size) == (
        Decimal("0.000001"),
        Decimal("0.01"),
        Decimal("0.01"),
    )
    assert (hype.min_notional, hype.max_leverage, hype.max_price_sig_figs) == (Decimal(10), None, 5)
    assert (hype.maker_fee, hype.taker_fee) == (None, None)
    purr = listed["PURR/USDC"].meta  # PURR token: szDecimals 0
    assert (purr.tick_size, purr.lot_size) == (Decimal("0.00000001"), Decimal("1"))


def test_spot_tokens_are_found_by_their_index_field_not_their_position() -> None:
    payload = load("spotMetaAndAssetCtxs.json")
    tokens = payload[0]["tokens"]
    assert any(token["index"] != position for position, token in enumerate(tokens))  # not dense
    shuffled = copy.deepcopy(payload)
    shuffled[0]["tokens"].reverse()
    assert parse.parse_spot_markets(shuffled).listings == parse.parse_spot_markets(payload).listings


def test_a_duplicate_token_index_drops_its_pairs() -> None:
    payload = copy.deepcopy(load("spotMetaAndAssetCtxs.json"))
    hype = next(t for t in payload[0]["tokens"] if t["name"] == "HYPE")
    payload[0]["tokens"].append({**hype, "name": "FAKE"})  # a second token claiming index 150
    report = parse.parse_spot_markets(payload)
    assert "HYPE/USDC" not in by_symbol(report)
    assert report.bad_rows >= 2  # the duplicate index, and every pair that used it


def test_tick_never_exceeds_one() -> None:
    assert parse.step(-3) == Decimal(1)
    meta = {"universe": [{"name": "BIG", "szDecimals": 7, "maxLeverage": 3}]}
    listing = parse.parse_perp_markets(meta).listings[0]
    assert (listing.meta.tick_size, listing.meta.lot_size) == (Decimal(1), Decimal("0.0000001"))


def test_names_that_are_not_asset_codes_are_skipped_not_repaired() -> None:
    meta = {
        "universe": [
            {"name": "xyz:XYZ100", "szDecimals": 2, "maxLeverage": 3},  # a HIP-3 style name
            {"name": "PEPEé", "szDecimals": 2, "maxLeverage": 3},
            {"name": "A" * 21, "szDecimals": 2, "maxLeverage": 3},
            {"name": "OK", "szDecimals": 2, "maxLeverage": 3},
        ]
    }
    report = parse.parse_perp_markets(meta)
    assert [lst.meta.symbol for lst in report.listings] == ["OK-PERP"]
    assert report.skipped_names == ["xyz:XYZ100", "PEPEé", "A" * 21]


def test_rows_that_do_not_parse_are_counted() -> None:
    meta = {
        "universe": [
            {"name": "A", "maxLeverage": 3},  # no szDecimals
            {"name": "B", "szDecimals": True, "maxLeverage": 3},  # a bool is not a number
            {"name": "C", "szDecimals": 2, "maxLeverage": 3, "isDelisted": "yes"},
            "not an object",
            {"name": "D", "szDecimals": 2, "maxLeverage": 3},
        ]
    }
    report = parse.parse_perp_markets(meta)
    assert [lst.meta.symbol for lst in report.listings] == ["D-PERP"]
    assert report.bad_rows == 4


def test_a_broken_envelope_is_a_data_error() -> None:
    with pytest.raises(VenueDataError):
        parse.parse_markets({"universe": "nope"}, load("spotMetaAndAssetCtxs.json"))
    with pytest.raises(VenueDataError):
        parse.perp_contexts([{"universe": []}])


# --------------------------------------------------------------------------- tickers & funding


def perp_tickers() -> dict[str, Any]:
    tickers, bad = parse.tickers_from_contexts(
        parse.perp_contexts(load("metaAndAssetCtxs.json")), symbol_map(), MarketType.PERP, RECEIVED
    )
    assert bad == 0
    return {ticker.symbol: ticker for ticker in tickers}


def test_perp_ticker_fields_and_hourly_funding_as_is() -> None:
    sol = perp_tickers()["SOL-PERP"]
    # Recorded: {"funding":"0.0000125","midPx":"109.705","markPx":"109.7",
    #            "dayNtlVlm":"98068101.461400032"} -- the interest-only baseline, per hour.
    assert (sol.mid, sol.mark, sol.volume_24h_quote) == (
        Decimal("109.705"),
        Decimal("109.7"),
        Decimal("98068101.461400032"),
    )
    assert (sol.bid, sol.ask, sol.last) == (None, None, None)  # contexts carry none
    assert sol.ts == RECEIVED
    funding = sol.funding
    assert funding is not None
    assert funding.rate == Decimal("0.0000125")  # as is: no x100, no /8 (D-040)
    assert funding.interval_hours == 1
    assert funding.unit_confirmed is False  # display-only until confirmed (D-059)
    assert funding.next_funding_time == datetime(2026, 10, 10, 15, 0, tzinfo=UTC)
    assert funding.ts == RECEIVED


def test_negative_funding_keeps_its_sign() -> None:
    btc = perp_tickers()["BTC-PERP"].funding
    assert btc is not None and btc.rate == Decimal("-0.0000086527")  # shorts pay longs


def test_perp_tickers_cover_every_listed_perp_and_nothing_else() -> None:
    tickers = perp_tickers()
    listed = {lst.meta.symbol for lst in markets().listings if lst.meta.market_type == "perp"}
    assert set(tickers) == listed  # delisted perps (midPx null) are not listed, so no rows


def test_perp_contexts_join_by_position_only_when_the_lengths_agree() -> None:
    payload = copy.deepcopy(load("metaAndAssetCtxs.json"))
    payload[1].pop()
    with pytest.raises(VenueDataError, match="cannot join by position"):
        parse.perp_contexts(payload)


def test_spot_contexts_are_joined_on_coin_not_position() -> None:
    payload = load("spotMetaAndAssetCtxs.json")
    universe, ctxs = payload[0]["universe"], payload[1]
    assert len(ctxs) != len(universe)  # 355 contexts for 330 pairs in the trimmed fixture
    assert any(pair["name"] != ctx["coin"] for pair, ctx in zip(universe, ctxs, strict=False))
    by_coin, bad = parse.spot_contexts(payload)
    assert bad == 0
    tickers, bad_rows = parse.tickers_from_contexts(
        by_coin, symbol_map(), MarketType.SPOT, RECEIVED
    )
    assert bad_rows == 0
    hype = next(t for t in tickers if t.symbol == "HYPE/USDC")
    raw = next(ctx for ctx in ctxs if ctx["coin"] == "@107")
    assert (hype.mark, hype.mid, hype.volume_24h_quote) == (
        Decimal(raw["markPx"]),
        Decimal(raw["midPx"]),
        Decimal(raw["dayNtlVlm"]),
    )
    assert hype.funding is None  # spot has no funding
    reversed_payload = [payload[0], list(reversed(ctxs))]
    again, _ = parse.tickers_from_contexts(
        parse.spot_contexts(reversed_payload)[0], symbol_map(), MarketType.SPOT, RECEIVED
    )
    assert sorted(again, key=lambda t: t.symbol) == sorted(tickers, key=lambda t: t.symbol)


def test_a_coin_with_two_spot_contexts_is_dropped() -> None:
    payload = copy.deepcopy(load("spotMetaAndAssetCtxs.json"))
    raw = next(ctx for ctx in payload[1] if ctx["coin"] == "@107")
    payload[1].append({**raw, "markPx": "1.0"})
    by_coin, bad = parse.spot_contexts(payload)
    assert "@107" not in by_coin and bad == 1


def test_prices_of_zero_or_null_mean_no_price() -> None:
    ctx = {"midPx": None, "markPx": "0", "dayNtlVlm": "0.0", "coin": "@107"}
    ticker = parse.spot_ticker("HYPE/USDC", ctx, RECEIVED)
    assert (ticker.mid, ticker.mark, ticker.volume_24h_quote) == (None, None, Decimal("0.0"))


def test_a_ticker_row_that_does_not_parse_is_skipped_and_counted() -> None:
    contexts = {"SOL": {"funding": "1.5", "markPx": "109.7"}, "BTC": {"funding": "0.00001"}}
    tickers, bad = parse.tickers_from_contexts(contexts, symbol_map(), MarketType.PERP, RECEIVED)
    assert [t.symbol for t in tickers] == ["BTC-PERP"]  # |1.5| is no hourly fraction
    assert bad == 1


def test_next_funding_time_is_the_next_full_hour() -> None:
    assert parse.next_funding_time(datetime(2026, 10, 10, 14, 0, tzinfo=UTC)) == datetime(
        2026, 10, 10, 15, 0, tzinfo=UTC
    )
    assert parse.next_funding_time(datetime(2026, 10, 10, 23, 59, 59, tzinfo=UTC)) == datetime(
        2026, 10, 11, 0, 0, tzinfo=UTC
    )


# --------------------------------------------------------------------------- streams


def test_book_levels_are_exact_decimals_bids_first() -> None:
    book = next(f for f in frames("ws_book.jsonl") if f.get("channel") == "l2Book")["data"]
    bids, asks = parse.book_levels(book["levels"])
    assert len(bids) == len(asks) == 20  # at most 20 levels a side
    assert bids[0] == (Decimal("82730.0"), Decimal("3.99587"))
    assert asks[0] == (Decimal("82731.0"), Decimal("7.31115"))
    assert [p for p, _ in bids] == sorted((p for p, _ in bids), reverse=True)
    assert [p for p, _ in asks] == sorted(p for p, _ in asks)


def test_levels_zero_are_bids_as_the_bbo_channel_confirms() -> None:
    recorded = frames("ws_book.jsonl")
    bbo = {f["data"]["time"]: f["data"]["bbo"] for f in recorded if f.get("channel") == "bbo"}
    books = [
        f["data"] for f in recorded if f.get("channel") == "l2Book" and f["data"]["coin"] == "BTC"
    ]
    matched = [b for b in books if b["time"] in bbo]
    assert matched  # snapshots with a bbo frame of the very same time
    for book in matched:
        bid, ask = bbo[book["time"]]
        assert book["levels"][0][0]["px"] == bid["px"]
        assert book["levels"][1][0]["px"] == ask["px"]


def test_book_levels_refuse_bad_shapes_and_numbers() -> None:
    with pytest.raises(VenueDataError):
        parse.book_levels([[]])
    with pytest.raises(VenueDataError):
        parse.book_levels([[{"px": "NaN", "sz": "1"}], []])
    with pytest.raises(VenueDataError):
        parse.book_levels([[{"px": "1", "sz": 1.5}], []])  # a float: never json.loads output


def test_trades_side_is_the_aggressor_and_ids_are_strings() -> None:
    first = next(f for f in frames("ws_trades.jsonl") if f.get("channel") == "trades")["data"]
    raw = first[0]  # {"side":"A","px":"82734.0","sz":"0.25056","time":1791641415278,...}
    trade = parse.parse_trade(raw, "BTC-PERP")
    assert trade.side == Side.SELL  # "A" = the ask side hit: a sell
    assert (trade.price, trade.size) == (Decimal("82734.0"), Decimal("0.25056"))
    assert trade.trade_id == str(raw["tid"])
    assert trade.ts == ms_to_dt(1791641415278)
    buy = next(t for t in first if t["side"] == "B")
    assert parse.parse_trade(buy, "BTC-PERP").side == Side.BUY
    with pytest.raises(VenueDataError):
        parse.parse_trade({**raw, "side": "X"}, "BTC-PERP")


def test_the_first_trades_message_replays_recent_trades_oldest_first() -> None:
    trades = [f["data"] for f in frames("ws_trades.jsonl") if f.get("channel") == "trades"]
    assert len(trades[0]) == 30
    times = [t["time"] for t in trades[0]]
    assert times == sorted(times)
    keys = [parse.trade_key(t) for message in trades for t in message]
    assert len(keys) == len(set(keys))


def test_rest_candles_parse_strings_to_exact_decimals() -> None:
    bars = load("candleSnapshot_BTC_1m.json")
    assert len(bars) == 101
    candle = parse.parse_candle(bars[0], "BTC-PERP", Timeframe.M1, closed=True)
    assert candle.open_time == ms_to_dt(bars[0]["t"])
    assert candle.open == Decimal(bars[0]["o"]) and candle.volume == Decimal(bars[0]["v"])
    assert candle.timeframe == Timeframe.M1 and candle.closed is True


def test_ws_candle_values_may_be_json_numbers_and_stay_exact() -> None:
    # The docs type WebSocket candle values as numbers (recordings show strings): both work.
    text = '{"t":1791641460000,"o":82740.1,"h":82741.25,"l":82739.0,"c":82740.3,"v":0.0012}'
    candle = parse.parse_candle(loads(text), "BTC-PERP", Timeframe.M1, closed=False)
    assert (candle.open, candle.high, candle.volume) == (
        Decimal("82740.1"),
        Decimal("82741.25"),
        Decimal("0.0012"),
    )
    with pytest.raises(VenueDataError):  # but never a float built by plain json.loads
        parse.parse_candle(json.loads(text), "BTC-PERP", Timeframe.M1, closed=False)


def test_candle_volume_float_noise_is_rounded_to_the_lot() -> None:
    # Hyperliquid sums candle volume in floating point (recorded 2026-10-10, HYPE/USDC 1w).
    bars = load("candleSnapshot_HYPE_USDC_1w.json")
    noisy = next(bar for bar in bars if bar["t"] == 1787788800000)
    assert noisy["v"] == "9180293.4299999997"
    candle = parse.parse_candle(
        noisy, "HYPE/USDC", Timeframe.W1, closed=True, lot_size=Decimal("0.01")
    )
    assert str(candle.volume) == "9180293.43"
    clean = next(bar for bar in bars if bar["v"] == "6408680.04")
    lot = Decimal("0.01")
    assert parse.parse_candle(
        clean, "HYPE/USDC", Timeframe.W1, closed=True, lot_size=lot
    ).volume == (Decimal("6408680.04"))
    # Without a lot (the market left the list) the venue's text is kept as it is.
    raw = parse.parse_candle(noisy, "HYPE/USDC", Timeframe.W1, closed=True)
    assert raw.volume == Decimal("9180293.4299999997")
