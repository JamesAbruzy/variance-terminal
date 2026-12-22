"""Cross-venue asset identity (app/domain/assets.py): a shared ticker is not a shared coin.

The PRL case is pinned with the recorded fixtures, parsed by the real adapters' parsers:
Lighter's PRL perp and Binance's PRLUSDT were about 12.5x apart on 2026-10-10. The owner's
PRL is Lighter's (D-075): Lighter's PRL is the asset "PRL", Binance's is "PRL@binance".
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from market_fakes import fixture_text, perp_meta

from app.domain.assets import (
    DISTINCT_ASSETS,
    MAX_SAME_ASSET_DIVERGENCE,
    AssetMismatch,
    agreeing_prices,
    asset_id,
    price_divergence,
    prices_agree,
    require_same_asset,
    venue_scoped_asset_id,
)
from app.domain.enums import VenueId
from app.domain.models import MarketMeta, Ticker
from app.engine.market_data.watchlist import watchlist_markets, watchlist_symbols
from app.venues.binance.parse import build_futures_tickers, parse_futures_markets
from app.venues.common.jsonparse import loads
from app.venues.lighter.parse import parse_markets, parse_stats

HL, LI, BN = VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE
RECORDED = datetime(2026, 10, 10, 14, 14, 16, 602000, tzinfo=UTC)


# --------------------------------------------------------------------------- the recorded clash


def lighter_recorded() -> tuple[dict[str, MarketMeta], dict[str, Ticker]]:
    """Lighter's markets and its first market_stats frame (every market), real parsers."""
    markets = {
        m.symbol: m
        for m in parse_markets(loads(fixture_text("lighter", "orderBookDetails.json"))).markets
    }
    frame = loads(fixture_text("lighter", "ws_market_stats.jsonl").splitlines()[0])
    rows = frame["market_stats"]
    tickers = {
        symbol: parse_stats(rows[str(m.market_id)], m, RECORDED).ticker
        for symbol, m in markets.items()
        if str(m.market_id) in rows
    }
    return {s: m.meta for s, m in markets.items()}, tickers


def binance_recorded() -> tuple[dict[str, MarketMeta], dict[str, Ticker]]:
    parsed = parse_futures_markets(loads(fixture_text("binance", "futures_exchangeInfo.json")))
    batch = build_futures_tickers(
        loads(fixture_text("binance", "futures_ticker_24hr.json")),
        loads(fixture_text("binance", "futures_bookTicker.json")),
        loads(fixture_text("binance", "futures_premiumIndex.json")),
        refs=parsed.refs,
        intervals={},
        received_at=RECORDED,
    )
    return {m.symbol: m for m in parsed.metas}, {t.symbol: t for t in batch.tickers}


def test_lighter_prl_and_binance_prl_are_different_coins() -> None:
    li_metas, li_tickers = lighter_recorded()
    bn_metas, bn_tickers = binance_recorded()
    li_prl, bn_prl = li_metas["PRL-PERP"], bn_metas["PRL-PERP"]
    li_mark, bn_mark = li_tickers["PRL-PERP"].mark, bn_tickers["PRL-PERP"].mark
    assert (li_prl.base, bn_prl.base) == ("PRL", "PRL")  # one canonical name ...
    assert li_mark == Decimal("1.4037") and bn_mark == Decimal("0.11245000")
    assert li_mark / bn_mark > 12  # ... two unrelated coins (recorded 2026-10-10)
    # Layer 1: the known clash has its own id (Binance's PRL; the owner's PRL is Lighter's,
    # D-075), so the pair is refused before any price.
    assert asset_id(LI, "PRL") == "PRL" and asset_id(BN, "PRL") == "PRL@binance"
    with pytest.raises(AssetMismatch, match="different assets"):
        require_same_asset(li_prl, bn_prl, price_a=li_mark, price_b=bn_mark)
    # Layer 2: even without the table entry, the price check alone refuses the pair.
    assert not prices_agree(li_mark, bn_mark)  # type: ignore[arg-type]


def test_the_same_coin_on_two_venues_passes_the_gate() -> None:
    li_metas, li_tickers = lighter_recorded()
    bn_metas, bn_tickers = binance_recorded()
    for symbol in ("BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "LIT-PERP"):
        li_mark, bn_mark = li_tickers[symbol].mark, bn_tickers[symbol].mark
        shared = require_same_asset(
            li_metas[symbol], bn_metas[symbol], price_a=li_mark, price_b=bn_mark
        )
        assert shared == symbol.removesuffix("-PERP")
    # The USDC-margined perp is the same coin as the USDT one (D-055: another contract).
    assert (
        require_same_asset(
            bn_metas["SOL-PERP"],
            bn_metas["SOL-USDC-PERP"],
            price_a=bn_tickers["SOL-PERP"].mark,
            price_b=bn_tickers["SOL-USDC-PERP"].mark,
        )
        == "SOL"
    )


# --------------------------------------------------------------------------- ids


def test_the_owners_prl_is_lighters() -> None:
    # D-075: only Binance's PRL is a listed clash; BB stays apart on both venues (D-076).
    assert (LI, "PRL") not in DISTINCT_ASSETS
    assert DISTINCT_ASSETS[(BN, "PRL")] == "PRL@binance"
    assert DISTINCT_ASSETS[(LI, "BB")] == "BB@lighter"
    assert DISTINCT_ASSETS[(BN, "BB")] == "BB@binance"
    assert len(DISTINCT_ASSETS) == 3
    assert asset_id(LI, "prl") == "PRL"


def test_a_future_binance_prl_usdc_perp_is_still_binances_coin() -> None:
    # Binance lists no PRL USDC perp today. If it ever does, the adapter names it
    # PRL-USDC-PERP (D-055's grammar is per base), and identity is keyed by (venue, base): it
    # is PRL@binance, so it never pairs with Lighter's PRL, even at an agreeing price.
    future = perp_meta(BN, "PRL", "USDC")
    assert (future.symbol, future.quote) == ("PRL-USDC-PERP", "USDC")
    assert asset_id(future.venue, future.base) == "PRL@binance"
    with pytest.raises(AssetMismatch, match="different assets"):
        require_same_asset(
            perp_meta(LI, "PRL"), future, price_a=Decimal("1.40"), price_b=Decimal("1.40")
        )
    # ... and it never joins the watchlist, although PRL-USDC-PERP is a watchlist symbol.
    assert "PRL-USDC-PERP" in watchlist_symbols()
    listed = {BN: {future.symbol: future, "SOL-PERP": perp_meta(BN, "SOL")}}
    assert [m.symbol for m in watchlist_markets([BN], listed)] == ["SOL-PERP"]
    lighter = {LI: {"PRL-PERP": perp_meta(LI, "PRL")}}
    assert [m.symbol for m in watchlist_markets([LI], lighter)] == ["PRL-PERP"]


def test_asset_ids() -> None:
    assert asset_id(HL, "btc") == "BTC"
    assert asset_id(LI, "BTC") == asset_id(BN, "BTC") == "BTC"
    assert asset_id(HL, "PRL") == "PRL"  # not a listed clash (Hyperliquid has no PRL perp)
    assert asset_id(LI, "BB") == "BB@lighter" and asset_id(BN, "BB") == "BB@binance"
    # Multiplier contracts keep their own base, so they never pair with the plain coin.
    assert asset_id(BN, "1000PEPE") != asset_id(HL, "KPEPE") != asset_id(LI, "PEPE")
    assert venue_scoped_asset_id(BN, "btc") == "BTC@binance"
    with pytest.raises(TypeError):
        DISTINCT_ASSETS[(LI, "XYZ")] = "XYZ@lighter"  # type: ignore[index]
    with pytest.raises(ValueError):
        asset_id(LI, "ÉTH")


# --------------------------------------------------------------------------- price checks


def test_price_divergence_is_symmetric_and_relative_to_the_lower_price() -> None:
    assert price_divergence(Decimal("100"), Decimal("110")) == Decimal("0.1")
    assert price_divergence(Decimal("110"), Decimal("100")) == Decimal("0.1")
    assert prices_agree(Decimal("100"), Decimal("110"))  # exactly 10 %: still one coin
    assert not prices_agree(Decimal("100"), Decimal("110.01"))
    assert Decimal("0.10") == MAX_SAME_ASSET_DIVERGENCE
    for bad in (Decimal("0"), Decimal("-1"), Decimal("NaN")):
        with pytest.raises(ValueError):
            price_divergence(bad, Decimal("1"))


def test_agreeing_prices_needs_a_strict_majority() -> None:
    d = Decimal
    assert agreeing_prices({"hl": d("100"), "li": d("101"), "bn": d("1000")}) == {"hl", "li"}
    # Two that disagree: nobody can tell which is right, so neither is grouped.
    assert agreeing_prices({"li": d("1.4037"), "bn": d("0.11245")}) == set()
    assert agreeing_prices({"a": d("100"), "b": d("100.5")}) == {"a", "b"}
    assert agreeing_prices({"only": d("5")}) == {"only"}
    # Two against two: no majority at all.
    prices = {"a": d("1"), "b": d("1.01"), "c": d("5"), "d": d("5.01")}
    assert agreeing_prices(prices) == set()
    # A price that is not positive agrees with nothing, but still counts as a voter.
    assert agreeing_prices({"a": d("1"), "b": d("0"), "c": d("1")}) == {"a", "c"}
    assert agreeing_prices({}) == set()


def test_require_same_asset_fails_closed() -> None:
    a, b = perp_meta(HL, "SOL"), perp_meta(LI, "SOL")
    assert require_same_asset(a, b, price_a=Decimal("100"), price_b=Decimal("100.2")) == "SOL"
    with pytest.raises(AssetMismatch, match="no live price"):
        require_same_asset(a, b, price_a=None, price_b=Decimal("100"))
    with pytest.raises(AssetMismatch, match="no live price"):
        require_same_asset(a, b, price_a=Decimal("0"), price_b=Decimal("100"))
    with pytest.raises(AssetMismatch, match="more than 10 %"):
        require_same_asset(a, b, price_a=Decimal("100"), price_b=Decimal("125"))
    with pytest.raises(AssetMismatch, match="different assets"):
        require_same_asset(a, perp_meta(LI, "ETH"), price_a=Decimal("1"), price_b=Decimal("1"))
    assert issubclass(AssetMismatch, ValueError)
