"""Lighter's pure parsers against recorded mainnet responses (tests/fixtures/lighter/).

Every expected value below was read from the recorded files (README.md there says when and
how they were recorded); the synthetic/ files are hand-made edge cases.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from market_fakes import fixture_text

from app.domain.enums import MarketType, Side, Timeframe, VenueId
from app.domain.funding import FundingUnitUnverified, require_confirmed_funding
from app.domain.models import MarketMeta
from app.venues.common.jsonparse import loads
from app.venues.common.symbol_map import SymbolMap
from app.venues.errors import VenueDataError
from app.venues.lighter.parse import (
    LighterMarket,
    candle_rows,
    channel_market_id,
    parse_candle,
    parse_levels,
    parse_markets,
    parse_stats,
    parse_status,
    parse_trade,
    trade_order_key,
)

LI = VenueId.LIGHTER
WATCHLIST = ("BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "LIT-PERP", "PRL-PERP")


def lines(name: str) -> list[object]:
    return [loads(line) for line in fixture_text("lighter", name).splitlines() if line]


def recorded_markets() -> dict[str, LighterMarket]:
    parsed = parse_markets(loads(fixture_text("lighter", "orderBookDetails.json")))
    return {market.symbol: market for market in parsed.markets}


def edge_markets():  # type: ignore[no-untyped-def]
    return parse_markets(loads(fixture_text("lighter", "synthetic/orderBookDetails_edge.json")))


# --------------------------------------------------------------------------- markets


def _meta(symbol: str, base: str, tick: str, lot: str, min_size: str, lev: str) -> MarketMeta:
    return MarketMeta(
        venue=LI,
        symbol=symbol,
        market_type=MarketType.PERP,
        base=base,
        quote="USDC",
        tick_size=Decimal(tick),
        lot_size=Decimal(lot),
        min_size=Decimal(min_size),
        min_notional=Decimal("10.000000"),
        max_leverage=Decimal(lev),
        maker_fee=Decimal("0"),
        taker_fee=Decimal("0"),
    )


# The exact metadata of every watchlist market Lighter lists (recorded 2026-10-10).
EXPECTED_WATCHLIST = {
    "BTC-PERP": (1, _meta("BTC-PERP", "BTC", "0.1", "0.00001", "0.00007", "50")),
    "ETH-PERP": (0, _meta("ETH-PERP", "ETH", "0.01", "0.0001", "0.0020", "50")),
    "SOL-PERP": (2, _meta("SOL-PERP", "SOL", "0.001", "0.001", "0.055", "25")),
    "HYPE-PERP": (24, _meta("HYPE-PERP", "HYPE", "0.0001", "0.01", "0.07", "20")),
    "LIT-PERP": (120, _meta("LIT-PERP", "LIT", "0.0001", "0.01", "1.00", "5")),
    # min_initial_margin_fraction 3333: 10000/3333 = 3.0003..., rounded DOWN to 0.01 -> 3
    "PRL-PERP": (4097, _meta("PRL-PERP", "PRL", "0.0001", "0.01", "5.00", "3")),
}


@pytest.mark.parametrize("symbol", WATCHLIST)
def test_watchlist_market_meta_is_exact(symbol: str) -> None:
    market = recorded_markets()[symbol]
    market_id, expected = EXPECTED_WATCHLIST[symbol]
    assert market.meta == expected
    assert market.market_id == market_id
    assert market.venue_symbol == symbol.removesuffix("-PERP")
    assert market.quote_step == Decimal("0.000001")  # supported_quote_decimals 6


def test_numbers_keep_their_exact_text() -> None:
    btc = recorded_markets()["BTC-PERP"].meta
    # "0.00007" and "10.000000" are strings in the response: kept digit for digit.
    assert str(btc.min_size) == "0.00007"
    assert str(btc.min_notional) == "10.000000"
    assert btc.tick_size == Decimal("0.1") and btc.lot_size == Decimal("0.00001")


def test_fees_are_percent_divided_by_100() -> None:
    btc = recorded_markets()["BTC-PERP"].meta
    assert btc.maker_fee == 0 and btc.taker_fee == 0  # recorded "0.0000"
    assert btc.maker_fee is not None  # zero is a published value, not "unknown"
    fee = {m.symbol: m.meta for m in edge_markets().markets}["FEEX-PERP"]
    assert fee.maker_fee == Decimal("0.000028")  # "0.0028" percent
    assert fee.taker_fee == Decimal("0.00028")  # "0.0280" percent


def test_max_leverage_rules() -> None:
    markets = recorded_markets()
    assert markets["DOGE-PERP"].meta.max_leverage == Decimal("15.01")  # 10000/666, rounded down
    edge = {m.symbol: m.meta for m in edge_markets().markets}
    assert edge["NOLEV-PERP"].max_leverage is None  # min_initial_margin_fraction 0
    assert edge["LEV3-PERP"].max_leverage == Decimal("3")
    assert markets["LIT/USDC"].meta.max_leverage is None  # spot: no leverage


def test_exclusions_and_spot() -> None:
    parsed = parse_markets(loads(fixture_text("lighter", "orderBookDetails.json")))
    symbols = {market.symbol for market in parsed.markets}
    excluded = dict(parsed.excluded)
    # force reduce-only and inactive markets are left out, never shown as tradable
    assert excluded["VARIATIONAL"] == "force reduce-only"
    assert excluded["GME"] == "force reduce-only"
    assert excluded["MKR"] == "status inactive"
    assert excluded["YZY"] == "status inactive"
    assert excluded["AZTEC/USDC"] == "status inactive"
    assert "VARIATIONAL-PERP" not in symbols and "AZTEC/USDC" not in symbols
    assert parsed.invalid == []
    lit = recorded_markets()["LIT/USDC"]
    assert lit.market_id == 2049 and lit.market_type == MarketType.SPOT
    assert lit.meta.quote == "USDC"
    assert lit.meta.min_notional == Decimal("0.001000")
    assert (lit.meta.tick_size, lit.meta.lot_size) == (Decimal("0.0001"), Decimal("0.01"))
    # Lighter's lower-case on-chain names are upper-cased in our name; the map keeps theirs.
    qqq = recorded_markets()["RHQQQ/USDC"]
    assert qqq.venue_symbol == "rhQQQ/USDC"
    assert "1000PEPE-PERP" in symbols  # the 1000 prefix is part of the name


def test_edge_markets_are_excluded_or_invalid() -> None:
    parsed = edge_markets()
    excluded = dict(parsed.excluded)
    assert excluded == {
        "HIDDEN": "hidden",
        "FROZEN": "frozen",
        "WBTC/ETH": "quote ETH (only USDC and USDT spot is listed, D-061)",
    }
    invalid = {name for name, _reason in parsed.invalid}
    # Never repaired (D-027): a name that is not a plain asset code is skipped and counted.
    assert invalid == {"DECIM", "BAD-NAME", "ÉTH", "SPOTTY", "NOSLASH"}
    symbols = {market.symbol for market in parsed.markets}
    assert "FOO/USDT" in symbols  # USDT spot is listed (D-061)
    # Two venue markets claiming one name: the symbol map drops BOTH (never picks one).
    built = SymbolMap.build(LI, [market.ref for market in parsed.markets])
    assert "DUPE-PERP" not in built
    assert len(built.collisions) == 2


def test_symbol_map_round_trips() -> None:
    markets = recorded_markets()
    built = SymbolMap.build(LI, [market.ref for market in markets.values()])
    assert built.ref("PRL-PERP").venue_key == 4097  # mainnet PRL (4097 is SOL on testnet)
    assert built.by_key(4097).symbol == "PRL-PERP"
    assert built.from_venue("PRL", MarketType.PERP) == "PRL-PERP"
    assert built.from_venue("LIT/USDC", MarketType.SPOT) == "LIT/USDC"
    assert built.ref("LIT/USDC").venue_key == 2049
    # SOL-USDC-PERP would be an alias of SOL-PERP on Lighter (D-055): never representable.
    assert "SOL-USDC-PERP" not in built
    assert built.collisions == ()


def test_status_is_in_seconds() -> None:
    assert parse_status(loads(fixture_text("lighter", "status.json"))) == datetime(
        2026, 10, 10, 14, 14, 15, tzinfo=UTC
    )


def test_market_list_must_be_an_object() -> None:
    with pytest.raises(VenueDataError):
        parse_markets(loads("[]"))


# --------------------------------------------------------------------------- tickers & funding


def _stats(frame: object, market_id: int) -> dict[str, object]:
    return frame["market_stats"][str(market_id)]  # type: ignore[index]


def test_recorded_tickers_and_funding_sign_and_scale() -> None:
    frame = lines("ws_market_stats.jsonl")[0]
    markets = recorded_markets()
    ts = datetime(2026, 10, 10, 14, 14, 16, 602000, tzinfo=UTC)  # the envelope timestamp
    prl = parse_stats(_stats(frame, 4097), markets["PRL-PERP"], ts).ticker
    assert prl.funding is not None
    assert prl.funding.rate == Decimal("0.000012")  # "0.0012" percent per hour
    assert prl.funding.interval_hours == 1
    assert prl.funding.unit_confirmed is False  # display-only (D-040, D-059)
    # funding_timestamp 1791640800001 is the LAST payment; the next is an hour later.
    assert prl.funding.next_funding_time == datetime(2026, 10, 10, 15, 0, 0, 1000, tzinfo=UTC)
    with pytest.raises(FundingUnitUnverified):
        require_confirmed_funding(prl.funding)  # strategies can never read it

    sol = parse_stats(_stats(frame, 2), markets["SOL-PERP"], ts).ticker
    assert sol.funding is not None and sol.funding.rate == Decimal("-0.000011")  # "-0.0011"

    btc = parse_stats(_stats(frame, 1), markets["BTC-PERP"], ts)
    assert btc.crossed is False
    assert (btc.ticker.bid, btc.ticker.ask) == (Decimal("82749.7"), Decimal("82750.3"))
    assert btc.ticker.mark is not None and btc.ticker.last is not None
    assert btc.ticker.volume_24h_quote == Decimal("523871550.164742")
    assert btc.ticker.ts == ts


def test_spot_ticker_has_no_funding_or_mark() -> None:
    frame = lines("ws_spot_market_stats.jsonl")[0]
    lit = recorded_markets()["LIT/USDC"]
    row = frame["spot_market_stats"]["2049"]  # type: ignore[index]
    ticker = parse_stats(row, lit, datetime(2026, 10, 10, 14, 14, 16, tzinfo=UTC)).ticker
    assert ticker.funding is None and ticker.mark is None
    assert ticker.bid is not None and ticker.ask is not None and ticker.bid < ticker.ask


def test_synthetic_stats_edge_cases() -> None:
    frame = lines("synthetic/market_stats_edge.jsonl")[0]
    markets = {m.symbol: m for m in edge_markets().markets}
    ts = datetime(2026, 10, 10, 14, 14, 16, tzinfo=UTC)
    locked = parse_stats(_stats(frame, 9001), markets["FEEX-PERP"], ts)
    assert locked.crossed is True  # bid == ask: dropped, the rest of the row kept
    assert locked.ticker.bid is None and locked.ticker.ask is None
    assert locked.ticker.funding is not None and locked.ticker.funding.rate == Decimal("0.000012")
    noisy = parse_stats(_stats(frame, 9002), markets["NOLEV-PERP"], ts).ticker
    # A JSON number with float noise, rounded half-even to supported_quote_decimals (6).
    assert noisy.volume_24h_quote == Decimal("88.128000")
    assert noisy.funding is not None and noisy.funding.rate == Decimal("-0.000039")
    empty = parse_stats(_stats(frame, 9009), markets["LEV3-PERP"], ts).ticker
    # "" means no order on that side; a last price of "0.000" means no trade yet.
    assert (empty.bid, empty.ask, empty.mid, empty.last) == (None, None, None, None)
    assert empty.funding is not None and empty.funding.rate == 0


# --------------------------------------------------------------------------- books


def test_book_levels_parse_exactly() -> None:
    frame = lines("ws_order_book_btc.jsonl")[0]
    btc = recorded_markets()["BTC-PERP"]
    asks = parse_levels(frame["order_book"]["asks"], btc, field="asks")  # type: ignore[index]
    assert len(asks) == 1404
    assert all(isinstance(price, Decimal) and isinstance(size, Decimal) for price, size in asks)
    assert channel_market_id(frame["channel"]) == 1  # type: ignore[index]


def test_levels_must_be_numbers() -> None:
    btc = recorded_markets()["BTC-PERP"]
    with pytest.raises(VenueDataError):
        parse_levels([{"price": "NaN", "size": "1"}], btc, field="bids")
    with pytest.raises(VenueDataError):
        parse_levels([{"price": 1.5, "size": "1"}], btc, field="bids")  # a float never passes


# --------------------------------------------------------------------------- trades


def test_trade_side_is_the_takers() -> None:
    frame = lines("ws_trade_btc.jsonl")[0]
    btc = recorded_markets()["BTC-PERP"]
    rows = frame["trades"]  # type: ignore[index]
    for row in rows:
        trade = parse_trade(row, btc)
        # is_maker_ask true: the resting order sold, so the taker BOUGHT.
        assert trade.side == (Side.BUY if row["is_maker_ask"] else Side.SELL)
        assert trade.trade_id == row["trade_id_str"]
    first = parse_trade(rows[0], btc)
    assert first.price == Decimal(rows[0]["price"]) and first.size == Decimal(rows[0]["size"])
    assert first.ts == datetime.fromtimestamp(rows[0]["timestamp"] / 1000, UTC)


def test_liquidations_parse_too() -> None:
    frame = lines("ws_trade_btc.jsonl")[0]
    btc = recorded_markets()["BTC-PERP"]
    liquidations = [parse_trade(row, btc) for row in frame["liquidation_trades"]]  # type: ignore[index]
    assert len(liquidations) == 38
    ordered = sorted(liquidations, key=trade_order_key)
    assert ordered[0].ts <= ordered[-1].ts


def test_trade_needs_a_boolean_side() -> None:
    btc = recorded_markets()["BTC-PERP"]
    row = dict(lines("ws_trade_btc.jsonl")[0]["trades"][0])  # type: ignore[index]
    row["is_maker_ask"] = 1
    with pytest.raises(VenueDataError):
        parse_trade(row, btc)


# --------------------------------------------------------------------------- candles


def test_candle_float_noise_is_rounded_to_the_market() -> None:
    btc = recorded_markets()["BTC-PERP"]
    rows = candle_rows(loads(fixture_text("lighter", "candles_btc_1m.json")))
    assert len(rows) == 500
    first = parse_candle(rows[0], btc, Timeframe.M1, closed=True)
    # Recorded {"t":1791611700000,"o":82743.4,"h":82747.3,"l":82738.8,"c":82745.5,
    #           "v":0.6491799999999989,...}: the volume rounds to the 0.00001 lot.
    assert first.open_time == datetime(2026, 10, 10, 5, 55, tzinfo=UTC)
    assert (first.open, first.high, first.low, first.close) == (
        Decimal("82743.4"),
        Decimal("82747.3"),
        Decimal("82738.8"),
        Decimal("82745.5"),
    )
    assert first.volume == Decimal("0.64918")
    second = parse_candle(rows[1], btc, Timeframe.M1, closed=True)
    assert second.low == Decimal("82739.0")  # the JSON integer 82739, put on the 0.1 tick


def test_missing_volume_means_zero() -> None:
    btc = recorded_markets()["BTC-PERP"]
    row = {"t": 1791611700000, "o": 82743.4, "h": 82743.4, "l": 82743.4, "c": 82743.4}
    assert (
        parse_candle(loads(str(row).replace("'", '"')), btc, Timeframe.M1, closed=True).volume == 0
    )


def test_candle_without_a_price_is_refused() -> None:
    btc = recorded_markets()["BTC-PERP"]
    with pytest.raises(VenueDataError):
        parse_candle(loads('{"t":1791611700000,"o":1,"h":1,"l":1}'), btc, Timeframe.M1, closed=True)
