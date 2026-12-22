"""The grid maths (app/grid/maths.py, Phase 3 contract §7), with hand-computed expectations.

The golden vectors (test_grid_vectors.py) pin the exact 50-digit results; these tests pin
what the numbers MEAN: §7.12's worked example, the placement curve, the shapes, the cent
allocation, the tick rounding, every issue with its exact text, the resting rule and the
exit walk. The property tests at the end run seeded random grids and check the invariants
that keep money safe, including that every rung passes the real order gate.
"""

from __future__ import annotations

import random
from decimal import ROUND_DOWN, Decimal
from itertools import pairwise
from typing import Any

import pytest
from grid_helpers import (
    BN_BTC_META,
    BN_HALF_META,
    HL_BTC_META,
    LIT_SPOT_META,
    PREMIUM_FEE,
    PRL_META,
    SOL_BOOK,
    SOL_META,
    STANDARD_FEE,
    bin_config,
    book,
    grid_config,
    manual,
    meta,
    sol_market,
    ticker,
)

import app.grid.maths as maths
from app.core.money import is_multiple_of, price_step_at, validate_order
from app.domain.enums import RoundingMode, Side
from app.domain.models import MarketMeta, OrderRequest
from app.domain.types import looks_float_derived
from app.grid.config import GridConfig
from app.grid.maths import (
    BookSnapshot,
    Issue,
    MarketContext,
    PreviewResult,
    TickerPrices,
    blocking_issues,
    build_ladder,
    placement_bias,
    preview_from_ladder,
    preview_grid,
    reference_price,
)
from app.grid.numeric import canon, grid_context, snap

D = Decimal


def preview(config: GridConfig | None = None, market: MarketContext | None = None) -> PreviewResult:
    return preview_grid(config or grid_config(), market or sol_market())


def codes(result: PreviewResult) -> list[str]:
    return [issue.code for issue in result.issues]


def issue(result: PreviewResult, code: str) -> Issue:
    return next(i for i in result.issues if i.code == code)


# =========================================================================== §7.12


REFERENCE_RUNGS = [
    # price, tp, budget, size, notional, status
    ("104.15", "104.255", "41.67", "0.4", "41.66", "waiting"),  # below the band's floor
    ("105.32", "105.426", "41.67", "0.395", "41.6014", "resting"),
    ("106.504", "106.611", "41.67", "0.391", "41.643064", "resting"),
    ("107.701", "107.809", "41.67", "0.386", "41.572586", "resting"),
    ("108.912", "109.021", "41.67", "0.382", "41.604384", "resting"),
    ("110.136", "110.247", "41.67", "0.378", "41.631408", "resting"),
    ("111.374", "111.486", "41.67", "0.374", "41.653876", "waiting"),  # above the price
    ("112.626", "112.739", "41.67", "0.369", "41.558994", "waiting"),
    ("113.892", "114.006", "41.66", "0.365", "41.57058", "waiting"),
    ("115.172", "115.288", "41.66", "0.361", "41.577092", "waiting"),
    ("116.466", "116.583", "41.66", "0.357", "41.578362", "waiting"),
    ("117.776", "117.894", "41.66", "0.353", "41.574928", "waiting"),
]


def test_the_worked_example_rungs() -> None:
    result = preview()
    got = [
        (r.price, r.tp_price, r.budget_usd, r.size, r.notional_usd, r.status) for r in result.rungs
    ]
    assert got == REFERENCE_RUNGS
    assert [r.index for r in result.rungs] == list(range(12))
    assert not any(r.below_min_size or r.below_min_notional for r in result.rungs)


def test_the_worked_example_stats() -> None:
    result = preview()
    assert result.ref_price == "110.2995"
    assert result.in_range is True
    assert result.ladder.model_dump() == {
        "rungs": 12,
        "range_min": "104.15",
        "range_max": "117.776",
        "gap_bps": "112.4",
        "gap_min_bps": "112.34",
        "gap_max_bps": "112.48",
        "rest_cap": 8,
    }
    assert result.stats.model_dump() == {
        "avg_cost_if_filled": "110.669",
        "avg_to_current_price": "107.081",
        "committed_now_usd": "249.71",
        "can_rest_now": 5,
        "resting_now_usd": "208.05",
        "waiting_usd": "291.95",
        "per_rung_usd_min": "41.55",  # 41.558994 rounded DOWN
        "per_rung_usd_max": "41.66",
        "per_rung_size_min": "0.353",
        "per_rung_size_max": "0.4",
        "position_if_filled": "4.511",
        "cost_if_filled_usd": "499.23",
        "unallocated_usd": "0.77",
        "avg_entry": "110.669",
        "exit_price": "110.299",
        "exit_slippage_bps": "0.05",
        "engine_assumed_slippage_bps": "30",
        "book_can_absorb_pct": "100",
        "book_fully_absorbs": True,
        "book_levels": 3,
        # Lighter Standard: no maker fee, so a cycle keeps the whole 10 bps.
        "round_trip_fee_bps": "0",
        "net_take_profit_bps": "10",
    }
    assert result.issues == ()
    assert result.advanced_set_count == 1
    with grid_context():
        assert result.debug.positions == tuple(canon(D(i) / D(11)) for i in range(12))
    assert result.debug.positions[1] == "0.090909090909090909090909090909090909090909090909091"
    assert result.debug.weights == ("1",) * 12


def test_the_preview_is_build_then_preview() -> None:
    config, market = grid_config(), sol_market()
    ladder = build_ladder(config, market.meta, market.venue_order_cap, market.maker_fee)
    assert preview_from_ladder(ladder, market.book, market.ticker) == preview(config, market)
    # One ladder, many books: only the market-dependent parts change.
    other = preview_from_ladder(ladder, None, ticker(mid="104"))
    assert other.rungs[0].price == "104.15" and other.in_range is False


# =========================================================================== §7.2 geometry


def test_placement_bias() -> None:
    assert placement_bias(0) == 0
    assert placement_bias(-100) == 8
    with grid_context():
        assert placement_bias(100) == D(-8) / D(9)
    assert placement_bias(37) == placement_bias(37)  # pure


def test_packed_low_positions_for_five_rungs() -> None:
    # K = 8: u = t / (8 (1 - t) + 1) gives 0, 1/28, 0.1, 0.25, 1 (§7.12).
    config = grid_config(ladder={"rungs": 5, "placement": -100})
    ladder = build_ladder(config, SOL_META, 30, STANDARD_FEE)
    positions = [rung.position for rung in ladder.rungs]
    with grid_context():
        assert positions == [D(0), D(1) / D(28), D("0.1"), D("0.25"), D(1)]
    # Packed low: the middle rung sits 10 % of the way up the range (in log terms).
    assert ladder.rungs[0].price == D("104.15") and ladder.rungs[-1].price == D("117.776")


def test_packed_high_mirrors_packed_low() -> None:
    low = build_ladder(
        grid_config(ladder={"rungs": 5, "placement": -100}), SOL_META, None, STANDARD_FEE
    )
    high = build_ladder(
        grid_config(ladder={"rungs": 5, "placement": 100}), SOL_META, None, STANDARD_FEE
    )
    with grid_context():
        for a, b in zip(low.rungs, reversed(high.rungs), strict=True):
            assert abs(a.position + b.position - 1) < D("1E-45")


def test_the_ends_are_exact_and_the_gap_is_geometric() -> None:
    ladder = build_ladder(grid_config(ladder={"rungs": 3}), SOL_META, None, STANDARD_FEE)
    raw_middle = ladder.rungs[1].price
    # sqrt(104.15 x 117.776) = 110.7535..., rounded down to the tick.
    assert raw_middle == D("110.753")
    assert ladder.range_lo == D("104.15") and ladder.range_hi == D("117.776")


def test_snap_keeps_an_exact_rung_on_its_tick() -> None:
    # 1 to 15.625 in 4 rungs: rung 2 is exactly 6.25. exp and ln alone give 6.2499...98,
    # which would round DOWN to 6.24 at a 0.01 tick (§7.12, D-080).
    with grid_context():
        big_l = (D("15.625") / D(1)).ln()
        y = D(1) * (big_l * (D(2) / D(3))).exp()
    assert y < D("6.25") and snap(y) == D("6.25")
    tick_meta = meta(tick_size="0.01", max_leverage=None)
    config = grid_config(range={"min_price": "1", "max_price": "15.625"}, ladder={"rungs": 4})
    ladder = build_ladder(config, tick_meta, None, None)
    assert [rung.price for rung in ladder.rungs] == [D(1), D("2.50"), D("6.25"), D("15.62")]


def test_manual_spacing_derives_the_rung_count() -> None:
    config = grid_config(range={"min_price": "100", "max_price": "105"}, ladder=manual("100"))
    ladder = build_ladder(config, SOL_META, None, STANDARD_FEE)
    # 100 x 1.01^k for k = 0..4 (105.10 for k = 5 is above the top).
    assert [r.price for r in ladder.rungs] == [
        D("100"),
        D("101"),
        D("102.01"),
        D("103.030"),
        D("104.060"),
    ]
    assert ladder.gap == D("100")
    with grid_context():
        assert [r.position for r in ladder.rungs] == [D(i) / D(4) for i in range(5)]


def test_bin_zero_is_the_anchor_and_bins_never_move() -> None:
    ladder = build_ladder(bin_config("110.3", 10, -2, 2), SOL_META, None, STANDARD_FEE)
    assert ladder.rungs[2].price == D("110.3")
    shifted = build_ladder(bin_config("110.3", 10, -1, 3), SOL_META, None, STANDARD_FEE)
    # Shifting the bins keeps every shared bin's price.
    assert [r.price for r in ladder.rungs[1:]] == [r.price for r in shifted.rungs[:4]]
    assert ladder.gap == D(10)
    # A bin ladder's range is its outer bins' prices before tick rounding (R_lo = raw_0).
    assert ladder.range_lo is not None and ladder.range_hi is not None
    assert ladder.rungs[0].price <= ladder.range_lo < ladder.rungs[0].price + D("0.001")
    assert ladder.rungs[-1].price <= ladder.range_hi < ladder.rungs[-1].price + D("0.001")


# =========================================================================== §5.4 rounding


def test_significant_figures_across_10000() -> None:
    # Hyperliquid BTC (tick 0.1, 5 significant figures): the step is 0.1 below 10000 and 1
    # above it; a take-profit that crosses 10000 rounds up on the coarser step.
    config = grid_config(
        venue="hyperliquid",
        symbol="BTC-PERP",
        range={"min_price": "9995", "max_price": "10080"},
        ladder={"rungs": 3},
        total_usd="300",
    )
    ladder = build_ladder(config, HL_BTC_META, None, None)
    first = ladder.rungs[0]
    assert first.price == D("9995") and first.tp_price == D("10005")  # 10004.995 rounds UP
    for rung in ladder.rungs:
        step = price_step_at(rung.price, HL_BTC_META.tick_size, 5)
        assert is_multiple_of(rung.price, step)
        assert is_multiple_of(rung.tp_price, price_step_at(rung.tp_price, D("0.1"), 5))
    assert maths._round_price(D("9999.97"), HL_BTC_META, RoundingMode.DOWN) == D("9999.9")
    assert maths._round_price(D("10000.4"), HL_BTC_META, RoundingMode.UP) == D("10001")


def test_half_tick_prices_never_round_the_wrong_way() -> None:
    config = grid_config(
        venue="binance",
        symbol="YFI-PERP",
        range={"min_price": "4000", "max_price": "4400"},
        ladder={"rungs": 9},
        take_profit_bps="0.5",
        total_usd="900",
    )
    ladder = build_ladder(config, BN_HALF_META, None, None)
    for rung in ladder.rungs:
        assert rung.price % D("0.5") == 0
        # 0.5 bps of about 4000 is 0.2: the take-profit is exactly the next tick up.
        assert rung.tp_price == rung.price + D("0.5")


# =========================================================================== §7.4 shapes


@pytest.mark.parametrize(
    ("shape", "concentration", "weights"),
    [
        ("spot", 0, ["1", "1", "1"]),
        ("spot", 100, ["1", "1", "1"]),  # concentration has no effect on spot
        ("curve", 0, ["0.5", "1", "0.5"]),  # a = 1
        ("curve", 100, ["1/26", "1", "1/26"]),  # a = 25
        ("bid_ask", 0, ["1", "0.5", "1"]),
        ("bid_ask", 100, ["1", "1/26", "1"]),
    ],
)
def test_shape_weights_at_the_edges_and_the_middle(
    shape: str, concentration: int, weights: list[str]
) -> None:
    config = grid_config(
        ladder={"rungs": 3}, capital={"shape": shape, "concentration": concentration}
    )
    ladder = build_ladder(config, SOL_META, None, STANDARD_FEE)
    with grid_context():
        expected = [D(1) / D(26) if w == "1/26" else D(w) for w in weights]
    assert [rung.weight for rung in ladder.rungs] == expected
    assert [rung.position for rung in ladder.rungs] == [D(0), D("0.5"), D(1)]


@pytest.mark.parametrize(
    ("weighting", "tilts"), [(100, ["0.2", "1", "1.8"]), (-100, ["1.8", "1", "0.2"])]
)
def test_tilt_at_both_ends(weighting: int, tilts: list[str]) -> None:
    ladder = build_ladder(
        grid_config(ladder={"rungs": 3}, capital={"weighting": weighting}),
        SOL_META,
        None,
        STANDARD_FEE,
    )
    assert [rung.weight for rung in ladder.rungs] == [D(t) for t in tilts]


# =========================================================================== §7.5 capital


def test_cents_add_up_and_ties_go_to_the_lower_rungs() -> None:
    # 12345 cents / 7 = 1763.57...: 4 leftover cents, all remainders tied.
    ladder = build_ladder(
        grid_config(ladder={"rungs": 7}, total_usd="123.45"), SOL_META, None, STANDARD_FEE
    )
    budgets = [rung.budget for rung in ladder.rungs]
    assert budgets == [D("17.64")] * 4 + [D("17.63")] * 3
    assert sum(budgets) == D("123.45")


def test_leftover_cents_go_to_the_largest_remainders() -> None:
    # Weights 0.2, 1, 1.8 (sum 3) on 1000 cents: shares 66.67, 333.33, 600 -> one leftover
    # cent, to rung 0 (remainder .67 beats .33 and .00).
    ladder = build_ladder(
        grid_config(ladder={"rungs": 3}, capital={"weighting": 100}, total_usd="10"),
        SOL_META,
        None,
        STANDARD_FEE,
    )
    assert [rung.budget for rung in ladder.rungs] == [D("0.67"), D("3.33"), D("6")]


def test_the_cent_guard_refuses_an_impossible_leftover(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sum = maths._sum
    calls = {"n": 0}

    def broken_sum(values: Any) -> Decimal:
        calls["n"] += 1
        total = real_sum(values)
        return total - D(1000) if calls["n"] == 2 else total  # the floors' sum, way off

    monkeypatch.setattr(maths, "_sum", broken_sum)
    with pytest.raises(ArithmeticError, match="cent allocation"):
        build_ladder(grid_config(), SOL_META, None, STANDARD_FEE)


def test_sizes_are_whole_lots_never_above_the_budget() -> None:
    ladder = build_ladder(grid_config(), SOL_META, None, STANDARD_FEE)
    for rung in ladder.rungs:
        assert rung.size % SOL_META.lot_size == 0
        assert rung.notional <= rung.budget
        assert rung.budget - rung.notional < rung.price * SOL_META.lot_size  # no lot left over


def test_a_coarse_lot_gives_size_zero() -> None:
    config = grid_config(
        venue="binance", symbol="BTC-PERP", range={"min_price": "80000", "max_price": "86000"}
    )
    ladder = build_ladder(config, BN_BTC_META, None, None)
    assert all(rung.size == 0 and rung.below_min_size for rung in ladder.rungs)


# =========================================================================== §7.6 issues


def stopped_shape(result: PreviewResult, total: str = "500") -> None:
    assert result.in_range is None
    assert result.rungs == ()
    assert result.ladder.rungs == 0
    assert result.ladder.range_min is None and result.ladder.gap_bps is None
    stats = result.stats.model_dump()
    assert stats.pop("can_rest_now") == 0
    assert stats.pop("resting_now_usd") == "0"
    assert stats.pop("waiting_usd") == total
    assert stats.pop("engine_assumed_slippage_bps") == "30"
    assert all(value is None for value in stats.values())
    assert result.debug.positions == () and result.debug.weights == ()


def test_market_mismatch_stops_everything() -> None:
    result = preview(grid_config(symbol="ETH-PERP", leverage=99))
    assert [i.model_dump() for i in result.issues] == [
        {
            "code": "market_mismatch",
            "severity": "error",
            "field": "symbol",
            "rung": None,
            "message": "This grid is for ETH-PERP on Lighter, but the market data is for "
            "SOL-PERP on Lighter.",
        }
    ]
    stopped_shape(result)
    assert result.ref_price == "110.2995"  # still the market's price
    assert result.ladder.rest_cap == 8 and result.advanced_set_count == 1
    other_venue = preview(grid_config(venue="hyperliquid"))
    assert "on Hyperliquid, but the market data is for SOL-PERP on Lighter." in (
        other_venue.issues[0].message
    )


def test_leverage_issues() -> None:
    too_high = preview(grid_config(leverage=10), sol_market(meta=meta(max_leverage="5")))
    assert issue(too_high, "leverage_too_high").model_dump() == {
        "code": "leverage_too_high",
        "severity": "error",
        "field": "leverage",
        "rung": None,
        "message": "Lighter allows at most 5x on SOL-PERP.",
    }
    # A fractional maximum counts down: 12.5x allows 12x.
    assert (
        codes(preview(grid_config(leverage=12), sol_market(meta=meta(max_leverage="12.5")))) == []
    )
    assert issue(
        preview(grid_config(leverage=13), sol_market(meta=meta(max_leverage="12.5"))),
        "leverage_too_high",
    ).message == ("Lighter allows at most 12x on SOL-PERP.")
    unchecked = preview(grid_config(leverage=3), sol_market(meta=meta(max_leverage=None)))
    assert issue(unchecked, "leverage_unchecked").model_dump() == {
        "code": "leverage_unchecked",
        "severity": "warning",
        "field": "leverage",
        "rung": None,
        "message": "Lighter does not publish the maximum leverage for SOL-PERP; it is checked "
        "when trading starts.",
    }
    spot = grid_config(
        symbol="LIT/USDC", market_type="spot", range={"min_price": "3.5", "max_price": "3.9"}
    )
    assert codes(
        preview(spot, MarketContext(LIT_SPOT_META, None, ticker("3.7"), 30, STANDARD_FEE))
    ) == ["no_book"]  # spot: no leverage issue at all


def test_manual_spacing_stops() -> None:
    many = preview(grid_config(range={"min_price": "100", "max_price": "200"}, ladder=manual("1")))
    assert [i.model_dump() for i in many.issues] == [
        {
            "code": "too_many_rungs",
            "severity": "error",
            "field": "ladder.spacing_bps",
            "rung": None,
            "message": "More than 500 rungs fit between the minimum and maximum price at 1 bps: "
            "raise the spacing or narrow the range.",
        }
    ]
    stopped_shape(many)
    few = preview(
        grid_config(range={"min_price": "104", "max_price": "105"}, ladder=manual("200.50"))
    )
    assert few.issues[0].message == (
        "Only one rung fits between the minimum and maximum price at 200.5 bps: widen the "
        "range or lower the spacing."
    )
    assert (few.issues[0].code, few.issues[0].field) == ("too_few_rungs", "ladder.spacing_bps")
    stopped_shape(few)
    # Exactly 500 rungs is fine; the stop is for MORE than 500.
    ok = build_ladder(
        grid_config(
            range={"min_price": "100", "max_price": "164.7"},
            ladder=manual("10"),
            total_usd="100000",
        ),
        SOL_META,
        None,
        STANDARD_FEE,
    )
    assert not ok.stopped and len(ok.rungs) == 500


def test_bin_stops() -> None:
    far = preview(bin_config("100", 1000, 30, 40))
    assert [i.model_dump() for i in far.issues] == [
        {
            "code": "bins_too_far",
            "severity": "error",
            "field": "bins",
            "rung": None,
            "message": "Every bin must stay within 20 times the anchor price 100: shift the "
            "bins back or re-anchor the ladder.",
        }
    ]
    stopped_shape(far)
    below = preview(bin_config("100.50", 1000, -40, -30))
    assert (
        below.issues[0].code == "bins_too_far" and "anchor price 100.5:" in below.issues[0].message
    )
    wide = preview(bin_config("100", 1000, -16, 16))
    assert [(i.code, i.field) for i in wide.issues] == [("range_too_wide", "bins")]
    assert wide.issues[0].message == (
        "The bins span more than 20 times their lowest price: remove bins or use a smaller bin "
        "step."
    )


def test_price_below_tick_stops() -> None:
    result = preview(
        grid_config(range={"min_price": "0.0005", "max_price": "0.009"}, ladder={"rungs": 5})
    )
    assert [i.model_dump() for i in result.issues] == [
        {
            "code": "price_below_tick",
            "severity": "error",
            "field": "range.min_price",
            "rung": None,
            "message": "The lowest rung, 0.0005, is below one price step (0.001) of SOL-PERP: "
            "raise the minimum price.",
        }
    ]
    stopped_shape(result)
    as_bins = preview(bin_config("0.0005", 10, 0, 3))
    assert [(i.code, i.field) for i in as_bins.issues] == [("price_below_tick", "bins")]


def test_rung_issues_in_rung_order() -> None:
    # Coarse 0.5 tick, rungs closer than a tick, and small budgets: collisions plus minimums.
    # Raw rungs 4000, 4000.2, 4000.4, 4000.6, 4000.8, 4001 round down to 4000, 4000, 4000,
    # 4000.5, 4000.5, 4001; $5 budgets buy one 0.001 lot, below the 0.002 minimum.
    config = grid_config(
        venue="binance",
        symbol="YFI-PERP",
        range={"min_price": "4000", "max_price": "4001"},
        ladder={"rungs": 6},
        total_usd="30",
    )
    tiny = meta(
        venue="binance",
        symbol="YFI-PERP",
        base="YFI",
        quote="USDT",
        tick_size="0.5",
        lot_size="0.001",
        min_size="0.002",
        min_notional="5",
        max_leverage="20",
    )
    result = preview(config, MarketContext(tiny, None, ticker("4001"), None, None))
    rung_issues = [(i.code, i.rung, i.field) for i in result.issues if i.rung is not None]
    assert [r.price for r in result.rungs] == ["4000", "4000", "4000", "4000.5", "4000.5", "4001"]
    assert rung_issues == [
        ("rung_below_min_size", 0, "capital"),
        ("rung_prices_collide", 1, "ladder"),
        ("rung_below_min_size", 1, "capital"),
        ("rung_prices_collide", 2, "ladder"),
        ("rung_below_min_size", 2, "capital"),
        ("rung_below_min_size", 3, "capital"),
        ("rung_prices_collide", 4, "ladder"),
        ("rung_below_min_size", 4, "capital"),
        ("rung_below_min_size", 5, "capital"),
    ]
    assert result.issues[3].message == (
        "Rungs 2 and 3 both round to 4000: they are closer than one price step of YFI-PERP."
    )
    assert issue(result, "rung_prices_collide").message == (
        "Rungs 1 and 2 both round to 4000: they are closer than one price step of YFI-PERP."
    )
    assert issue(result, "rung_below_min_size").message == (
        "Rung 1 at 4000 gets 0.001 YFI, below the minimum order size of 0.002 YFI on YFI-PERP."
    )
    assert [r.size for r in result.rungs][:2] == ["0.001", "0.001"]


def test_below_min_size_and_below_min_notional_messages() -> None:
    btc = grid_config(
        venue="binance", symbol="BTC-PERP", range={"min_price": "80000", "max_price": "86000"}
    )
    sizes = preview(btc, MarketContext(BN_BTC_META, None, None, None, None))
    first = issue(sizes, "rung_below_min_size")
    assert (first.rung, first.field, first.message) == (
        0,
        "capital",
        "Rung 1 at 80000 gets 0 BTC, below the minimum order size of 0.001 BTC on BTC-PERP.",
    )
    assert "rung_below_min_notional" not in codes(sizes)  # never both for one rung
    btc_1140 = GridConfig.model_validate({**btc.model_dump(mode="json"), "total_usd": "1140"})
    values = preview(btc_1140, MarketContext(BN_BTC_META, None, None, None, None))
    first = issue(values, "rung_below_min_notional")
    assert (first.rung, first.field, first.message) == (
        0,
        "capital",
        "Rung 1 at 80000 would be a $80.00 order, below the minimum order value of $100 on "
        "BTC-PERP.",
    )
    assert codes(values).count("rung_below_min_notional") == 12
    assert blocking_issues(values) == [i for i in values.issues if i.severity == "error"]


def test_max_position_and_venue_cap_warnings() -> None:
    result = preview(grid_config(risk={"max_position_usd": "100", "max_open_orders": None}))
    assert [i.model_dump() for i in result.issues] == [
        {
            "code": "max_position_below_total",
            "severity": "warning",
            "field": "risk.max_position_usd",
            "rung": None,
            "message": "Max position ($100.00) is below the total size ($500.00): the grid stops "
            "buying once it holds $100.00.",
        },
        {
            "code": "venue_order_cap",
            "severity": "warning",
            "field": "risk.max_open_orders",
            "rung": None,
            "message": "Lighter allows at most 30 open orders per market on your account tier: "
            "at most 30 rungs and take-profits can rest at once.",
        },
    ]
    assert result.ladder.rest_cap == 30
    assert codes(preview(grid_config(risk={"max_position_usd": "500"}))) == []  # equal: fine
    assert codes(preview(grid_config(risk={"max_open_orders": 30}))) == []  # at the cap: fine
    assert "venue_order_cap" in codes(preview(grid_config(risk={"max_open_orders": 31})))
    no_cap = preview(grid_config(risk={"max_open_orders": None}), sol_market(cap=None))
    assert codes(no_cap) == [] and no_cap.ladder.rest_cap is None


def test_issue_order_across_the_tables() -> None:
    config = grid_config(
        leverage=2,
        range={"min_price": "100", "max_price": "105"},
        risk={"max_position_usd": "50", "max_open_orders": None},
    )
    market = sol_market(meta=meta(max_leverage=None), book=book([("110.2", "0.1")], []))
    assert codes(preview(config, market)) == [
        "leverage_unchecked",
        "max_position_below_total",
        "venue_order_cap",
        "no_price",
        "book_too_thin",
    ]
    thin_far = sol_market(
        book=book([("120.1", "0.2"), ("118", "1")], [("120.2", "1")]),
    )
    assert codes(
        preview(grid_config(range={"min_price": "100", "max_price": "110"}), thin_far)
    ) == [
        "price_outside_range",
        "book_too_thin",
        "exit_slippage_high",
    ]


def test_a_rung_just_below_the_minimum_says_so_in_cents() -> None:
    # $120 over 12 rungs: rung 0 buys 0.096 SOL at 104.15 = $9.9984. Half-even would print
    # "$10.00" next to the $10 minimum; rounded DOWN it is "$9.99", and so is the stat.
    result = preview(grid_config(total_usd="120"))
    first = issue(result, "rung_below_min_notional")
    assert result.rungs[0].notional_usd == "9.9984"
    assert first.message == (
        "Rung 1 at 104.15 would be a $9.99 order, below the minimum order value of $10 on SOL-PERP."
    )
    assert result.stats.per_rung_usd_min == "9.89"  # the smallest order, rounded down
    assert D(result.stats.per_rung_usd_min or "0") < D(10)


# =========================================================================== fees (rows 12, 13)


def test_a_take_profit_below_the_round_trip_fee_is_an_error() -> None:
    # Lighter Premium: 0.4 bps on the buy, 0.4 x 1.00008 on the sell (it is 0.8 bps higher):
    # 0.800032 bps a cycle, so a 0.8 bps take-profit loses money on every cycle.
    result = preview(grid_config(take_profit_bps="0.8"), sol_market(fee=PREMIUM_FEE))
    assert [i.model_dump() for i in result.issues] == [
        {
            "code": "take_profit_below_fees",
            "severity": "error",
            "field": "take_profit_bps",
            "rung": None,
            "message": "A 0.8 bps take-profit does not cover the maker fee on SOL-PERP: 0.4 bps "
            "on the buy and again on the sell, about 0.81 bps a cycle, so every completed cycle "
            "would lose money. Raise the take-profit above 0.81 bps.",
        }
    ]
    assert blocking_issues(result) == list(result.issues)  # Save is refused
    assert (result.stats.round_trip_fee_bps, result.stats.net_take_profit_bps) == ("0.81", "-0.01")
    # One step up clears it: 0.81 - 0.8000324 = 0.0099676 bps kept (shown rounded down).
    enough = preview(grid_config(take_profit_bps="0.81"), sol_market(fee=PREMIUM_FEE))
    assert codes(enough) == [] and enough.stats.net_take_profit_bps == "0"
    # Exactly at the fee is a loss too (nothing left to pay for anything).
    with grid_context():
        at_fee = maths._build_ladder(grid_config(take_profit_bps="2"), SOL_META, 30, D("0.0001"))
    assert at_fee.net_take_profit is not None and at_fee.net_take_profit < 0


def test_the_fee_stats_lean_against_the_operator() -> None:
    premium = preview(grid_config(), sol_market(fee=PREMIUM_FEE))
    # 0.4 + 0.4 x 1.001 = 0.8004: fees rounded UP, 10 - 0.8004 = 9.1996 kept rounded DOWN.
    assert (premium.stats.round_trip_fee_bps, premium.stats.net_take_profit_bps) == ("0.81", "9.19")
    standard = preview()
    assert (standard.stats.round_trip_fee_bps, standard.stats.net_take_profit_bps) == ("0", "10")
    # A 1 bps maker rebate: -1 - 1.001 = -2.001 bps, rounded up to -2; 12.001 kept, down to 12.
    rebate = preview(grid_config(), sol_market(fee=D("-0.0001")))
    assert (rebate.stats.round_trip_fee_bps, rebate.stats.net_take_profit_bps) == ("-2", "12")
    assert codes(rebate) == []


def test_an_unknown_fee_is_a_warning_never_zero() -> None:
    result = preview(grid_config(), sol_market(fee=None))
    assert [i.model_dump() for i in result.issues] == [
        {
            "code": "fees_unknown",
            "severity": "warning",
            "field": "take_profit_bps",
            "rung": None,
            "message": "Lighter does not publish your maker fee without API keys, so the preview "
            "cannot check that the 10 bps take-profit covers it on both the buy and the sell: "
            "keep the take-profit above twice your maker fee.",
        }
    ]
    assert result.stats.round_trip_fee_bps is None and result.stats.net_take_profit_bps is None
    assert blocking_issues(result) == []  # a warning: Save still works


def test_the_fee_issues_come_after_the_venue_cap_and_not_after_a_stop() -> None:
    config = grid_config(risk={"max_open_orders": None})
    assert codes(preview(config, sol_market(book=None, fee=None))) == [
        "venue_order_cap",
        "fees_unknown",
        "no_price",
        "no_book",
    ]
    # A stopped ladder has nothing after its stop: no fee issue, no fee stats.
    stopped = preview(grid_config(symbol="ETH-PERP", take_profit_bps="0.01"), sol_market(fee=None))
    assert codes(stopped) == ["market_mismatch"]
    stopped_shape(stopped)
    below_fee = preview(
        grid_config(range={"min_price": "0.0005", "max_price": "0.009"}, take_profit_bps="0.01"),
        sol_market(fee=PREMIUM_FEE),
    )
    assert codes(below_fee) == ["price_below_tick"]


@pytest.mark.parametrize(
    "fee", [D("0.0051"), D("-0.0011"), D("NaN"), 0.0002, 2, "0.0002"], ids=repr
)
def test_a_maker_fee_out_of_bounds_or_not_a_decimal_is_refused(fee: Any) -> None:
    # A fee in bps or percent by mistake (2, 0.0051 = 51 bps) is refused, never used.
    with pytest.raises(ValueError, match="maker_fee"):
        MarketContext(SOL_META, None, None, 30, fee)
    with pytest.raises(ValueError, match="maker_fee"):
        build_ladder(grid_config(), SOL_META, 30, fee)


# =========================================================================== exact binary fractions


@pytest.mark.parametrize(
    ("low", "high", "spacing", "rung", "price"),
    [
        ("1", "10", "2500", 9, "7.45"),  # 1.25^9 = 7.450580596923828125
        ("100", "200", "625", 5, "135.408"),  # 100 x (17/16)^5 = 135.408115386962890625
        ("100", "300", "1250", 6, "202.728"),  # 100 x 1.125^6 = 202.7286529541015625
        ("100", "130", "156.25", 3, "104.761"),  # 100 x (65/64)^3 = 104.7611236572265625
        ("2000", "3000", "312.5", 4, "2261.964"),  # 2000 x (33/32)^4 = 2261.96479797363...
    ],
)
def test_rungs_that_are_exact_binary_fractions_round_like_any_other(
    low: str, high: str, spacing: str, rung: int, price: str
) -> None:
    # Regression: a ratio of 1 + 2^-k from a round price gives raw rung prices with more than
    # 17 digits that are EXACTLY binary floats (7.450580596923828125). The order gate's
    # "built from a float" fingerprint used to refuse them, and Save and the preview answered
    # 500. The maths computes them itself, so they are rounded like any other price.
    config = grid_config(
        range={"min_price": low, "max_price": high}, ladder=manual(spacing), total_usd="5000"
    )
    with grid_context():
        raw = snap(D(low) * (1 + D(spacing) / 10000) ** rung)
    assert looks_float_derived(raw)  # the case really is one the fingerprint matches
    result = preview(config)
    assert result.rungs[rung].price == price
    assert result.rungs[rung].price == canon(D(str(raw)).quantize(D("0.001"), ROUND_DOWN))
    assert blocking_issues(result) == []


def test_bins_that_are_exact_binary_fractions_round_like_any_other() -> None:
    # A 625 bps bin step is a ratio of 17/16: SNAP recovers bin 5's exact 21-digit value.
    result = preview(bin_config("100", 625, -5, 5, total_usd="1000"))
    assert result.ladder.range_max == "135.408115386962890625"
    assert looks_float_derived(D(result.ladder.range_max or "0"))
    assert [r.price for r in result.rungs][5:] == [
        "100",
        "106.25",
        "112.89",
        "119.946",
        "127.442",
        "135.408",
    ]
    assert blocking_issues(result) == []
    from_one = preview(bin_config("1", 625, 0, 10), sol_market(meta=meta(tick_size="0.0001")))
    assert from_one.rungs[10].price == "1.8335"  # (17/16)^10 = 1.83354...
    # The price-below-tick stop computes its step at a raw price that can be one, too:
    # 2^-13 x (17/16)^5 = 1419857 x 2^-33, far below a 0.001 tick.
    tiny = preview(bin_config("0.0001220703125", 625, 5, 10))
    assert codes(tiny) == ["price_below_tick"]
    with grid_context():
        raw_0 = maths._bin_ladder(D("0.0001220703125"), 625, 5, 10)
    assert not isinstance(raw_0, Issue) and looks_float_derived(raw_0.prices[0])
    assert tiny.issues[0].message == (
        f"The lowest rung, {canon(raw_0.prices[0])}, is below one price step (0.001) of "
        "SOL-PERP: raise the minimum price."
    )


# =========================================================================== §7.1 and §7.10


def test_reference_price_sources() -> None:
    assert reference_price(SOL_BOOK, ticker("1", "2", "3")) == D("110.2995")  # the book's mid
    assert reference_price(None, ticker("1", "2", "3")) == D("1")
    assert reference_price(None, ticker(None, "2", "3")) == D("2")
    assert reference_price(None, ticker(None, None, "3")) == D("3")
    assert reference_price(None, ticker()) is None
    assert reference_price(None, None) is None
    bids_only = book([("110.299", "1")], [])
    asks_only = book([], [("110.3", "1")])
    assert reference_price(bids_only, ticker(last="110.31")) == D("110.31")
    assert reference_price(asks_only, None) is None


def test_market_warnings() -> None:
    no_price = preview(grid_config(), sol_market(book=None, ticker=None))
    assert [(i.code, i.field) for i in no_price.issues] == [
        ("no_price", "market"),
        ("no_book", "market"),
    ]
    assert no_price.issues[0].message == (
        "There is no current price for SOL-PERP yet, so the preview cannot place anything "
        "against the market."
    )
    assert no_price.issues[1].message == (
        "There is no order book for SOL-PERP yet, so exit slippage and book depth are not shown."
    )
    assert no_price.ref_price is None and no_price.in_range is None
    assert no_price.stats.can_rest_now == 0 and no_price.stats.committed_now_usd is None
    outside = preview(grid_config(range={"min_price": "100", "max_price": "108"}))
    assert issue(outside, "price_outside_range").model_dump() == {
        "code": "price_outside_range",
        "severity": "warning",
        "field": "range",
        "rung": None,
        # 110.2995 rounded half-even to the tick's 3 decimals is 110.300, printed 110.3.
        "message": "Price (110.3) is outside your range, so the grid will rest nothing until it "
        "comes back inside.",
    }
    assert outside.stats.can_rest_now == 0 and outside.stats.committed_now_usd is None
    bins_outside = preview(bin_config("110.3", 10, -80, -30, total_usd="1000"))
    assert issue(bins_outside, "price_outside_range").field == "bins"


# =========================================================================== §7.8 resting


def statuses(result: PreviewResult) -> list[int]:
    return [rung.index for rung in result.rungs if rung.status == "resting"]


def test_nothing_rests_outside_the_range() -> None:
    above = preview(grid_config(range={"min_price": "100", "max_price": "108"}))
    assert statuses(above) == [] and above.in_range is False
    assert above.stats.resting_now_usd == "0" and above.stats.waiting_usd == "500"


def test_the_activation_band_cushion_and_caps() -> None:
    assert statuses(preview()) == [1, 2, 3, 4, 5]  # the band's floor 104.784525 drops rung 0
    assert statuses(preview(grid_config(risk={"activation_band_bps": None}))) == [0, 1, 2, 3, 4, 5]
    # A 50 bps cushion: ask cap 110.300 x 0.995 = 109.7485 drops rung 5 (110.136).
    assert statuses(preview(grid_config(risk={"post_only_cushion_bps": "50"}))) == [1, 2, 3, 4]
    assert statuses(preview(grid_config(risk={"max_open_orders": 2}))) == [4, 5]  # nearest first
    capped = preview(grid_config(risk={"max_open_orders": None}), sol_market(cap=3))
    assert statuses(capped) == [3, 4, 5] and capped.ladder.rest_cap == 3
    both = preview(grid_config(risk={"max_open_orders": 4}), sol_market(cap=3))
    assert both.ladder.rest_cap == 3 and statuses(both) == [3, 4, 5]


def test_max_position_stops_the_walk() -> None:
    result = preview(grid_config(risk={"max_position_usd": "100"}))
    # 41.631408 + 41.604384 = 83.24; adding rung 3 (41.57) would pass $100: stop.
    assert statuses(result) == [4, 5]
    assert result.stats.resting_now_usd == "83.24" and result.stats.waiting_usd == "416.76"


def test_flagged_rungs_are_skipped_not_stopping_the_walk() -> None:
    # Bid-Ask with full concentration: the middle rungs (4 to 7) get too little capital to
    # trade. Walking down from rung 5, the walk skips 5 and 4 and still rests 3, 2, 1 and 0.
    config = grid_config(
        capital={"shape": "bid_ask", "concentration": 100},
        risk={"activation_band_bps": None, "max_open_orders": None},
    )
    result = preview(config)
    flagged = {r.index for r in result.rungs if r.below_min_notional or r.below_min_size}
    assert {4, 5} <= flagged and not {0, 1, 2, 3} & flagged
    assert statuses(result) == [0, 1, 2, 3]


def test_bids_only_book_uses_ref_for_the_ask_cap() -> None:
    market = sol_market(
        book=book([("110.299", "5.2"), ("110.298", "3.1")], []), ticker=ticker(last="110.31")
    )
    result = preview(grid_config(), market)
    assert result.ref_price == "110.31"
    assert statuses(result) == [1, 2, 3, 4, 5]
    assert result.stats.exit_price is not None and result.stats.book_levels == 2


# =========================================================================== §7.9 exit walk


def test_exit_walk_full_partial_and_without_a_price() -> None:
    full = preview()
    assert (full.stats.book_fully_absorbs, full.stats.book_can_absorb_pct) == (True, "100")
    thin = preview(
        grid_config(),
        sol_market(book=book([("110.299", "1"), ("110.25", "0.8")], [("110.3", "4")])),
    )
    # 1.8 of 4.511 = 39.902...% rounded DOWN.
    assert thin.stats.book_can_absorb_pct == "39.9" and thin.stats.book_fully_absorbs is False
    # vwap = (110.299 + 0.8 x 110.25) / 1.8 = 110.27722..., exit price rounded down.
    assert thin.stats.exit_price == "110.277"
    # The exit price covers only the 1.8 the bids take: the message says so (a bound).
    assert issue(thin, "book_too_thin").message == (
        "The top 2 bids absorb only 39.9% of the full position: the exit price and slippage "
        "shown cover only that part, and the rest would sell below every visible bid, so a full "
        "exit costs more."
    )
    no_ref = preview(grid_config(), sol_market(book=book([("110.299", "9")], []), ticker=None))
    assert no_ref.ref_price is None and no_ref.stats.exit_price == "110.299"
    assert no_ref.stats.exit_slippage_bps is None and no_ref.stats.book_levels == 1


def test_exit_walk_needs_bids_and_a_position() -> None:
    no_bids = preview(
        grid_config(), sol_market(book=book([], [("110.3", "4")]), ticker=ticker("110.3"))
    )
    assert no_bids.stats.exit_price is None and no_bids.stats.book_levels is None
    assert "no_book" in codes(no_bids)
    zero = grid_config(
        venue="binance", symbol="BTC-PERP", range={"min_price": "80000", "max_price": "86000"}
    )
    btc_book = book([("83083.0", "2")], [("83083.1", "2")])
    nothing = preview(zero, MarketContext(BN_BTC_META, btc_book, None, None, None))
    assert nothing.stats.position_if_filled == "0" and nothing.stats.avg_cost_if_filled is None
    assert nothing.stats.exit_price is None and "book_too_thin" not in codes(nothing)


def test_exit_slippage_rounds_up_and_warns_above_30_bps() -> None:
    falling = book([("110.299", "0.5"), ("109.5", "1"), ("108", "10")], [("110.3", "4")])
    result = preview(grid_config(), sol_market(book=falling))
    assert D(result.stats.exit_slippage_bps or "0") > 30
    assert issue(result, "exit_slippage_high").message == (
        f"Selling the full position into the current book would cost about "
        f"{result.stats.exit_slippage_bps} bps, more than the 30 bps the engine assumes."
    )


def test_the_book_walk_uses_at_most_50_levels() -> None:
    deep = BookSnapshot(
        bids=tuple((D("110.299") - D("0.001") * i, D("0.01")) for i in range(50)),
        asks=((D("110.3"), D("1")),),
    )
    result = preview(grid_config(), sol_market(book=deep))
    assert result.stats.book_levels == 50 and result.stats.book_can_absorb_pct == "11.08"


def test_book_snapshot_validation() -> None:
    with pytest.raises(ValueError, match="sorted"):
        book([("1", "1"), ("2", "1")], [])
    with pytest.raises(ValueError, match="crossed"):
        book([("2", "1")], [("2", "1")])
    with pytest.raises(ValueError, match="greater than 0"):
        book([("1", "0")], [])
    with pytest.raises(ValueError, match="at most 50"):
        book([(str(100 - i), "1") for i in range(51)], [])
    with pytest.raises(ValueError):
        BookSnapshot.from_json({"bids": [[110.3, "1"]], "asks": []})  # a float price
    with pytest.raises(ValueError):
        BookSnapshot.from_json({"bids": [], "asks": [], "extra": []})
    with pytest.raises(ValueError):
        TickerPrices.from_json({"mid": "0", "last": None, "mark": None})
    with pytest.raises(ValueError):
        MarketContext(SOL_META, None, None, 0, STANDARD_FEE)


# =========================================================================== properties

MARKETS: list[tuple[MarketMeta, Decimal]] = [
    (SOL_META, D("110.2995")),
    (PRL_META, D("1.41")),
    (HL_BTC_META, D("9990.5")),
    (BN_BTC_META, D("83083.05")),
    (BN_HALF_META, D("4210.75")),
    (LIT_SPOT_META, D("3.681")),
    (
        meta(
            venue="hyperliquid",
            symbol="PUMP-PERP",
            base="PUMP",
            tick_size="0.000001",
            lot_size="1",
            min_size="1",
            min_notional="10",
            max_leverage="10",
            max_price_sig_figs=5,
        ),
        D("0.012303"),
    ),
]


def random_case(rng: random.Random) -> tuple[GridConfig, MarketContext]:
    market_meta, mid = rng.choice(MARKETS)
    tick = market_meta.tick_size
    with grid_context():
        low = (mid * D(rng.randint(80, 99)) / D(100)).quantize(tick)
        high = (mid * D(rng.randint(101, 125)) / D(100)).quantize(tick)
        half = tick * D(rng.randint(1, 5))
    kind = rng.choice(["static", "dynamic", "manual", "bin"])
    changes: dict[str, Any] = {
        "venue": market_meta.venue.value,
        "symbol": market_meta.symbol,
        "market_type": market_meta.market_type.value,
        "leverage": 1,
        "take_profit_bps": str(D(rng.randint(1, 20000)) / D(100)),
        "total_usd": str(D(rng.randint(100, 5_000_000)) / D(100)),
        "capital": {
            "shape": rng.choice(["spot", "curve", "bid_ask"]),
            "weighting": rng.randint(-100, 100),
            "concentration": rng.randint(0, 100),
        },
        "risk": {
            "max_open_orders": rng.choice([None, rng.randint(1, 40)]),
            "max_position_usd": rng.choice([None, str(rng.randint(1, 50000))]),
            "activation_band_bps": rng.choice([None, str(rng.randint(1, 3000))]),
            "post_only_cushion_bps": str(D(rng.randint(0, 300)) / D(10)),
        },
    }
    if kind in ("static", "dynamic"):
        changes["range"] = {"min_price": str(low), "max_price": str(high)}
        changes["ladder"] = {"rungs": rng.randint(2, 60), "placement": rng.randint(-100, 100)}
        if kind == "dynamic":
            changes["grid_type"] = "dynamic"
            changes["dynamic"] = {
                "mode": "trailing",
                "trailing_trigger_bps": "50",
                "exit_grace_seconds": 300,
                "schedule_minutes": 240,
                "schedule_min_move_bps": "100",
                "cooldown_seconds": 600,
                "max_rebalances_per_day": 12,
            }
        config = grid_config(**changes)
    elif kind == "manual":
        changes["range"] = {"min_price": str(low), "max_price": str(high)}
        changes["ladder"] = manual(str(D(rng.randint(10, 30000)) / D(100)))
        config = grid_config(**changes)
    else:
        config = bin_config(
            str(mid.quantize(tick)),
            rng.randint(1, 200),
            -rng.randint(1, 40),
            rng.randint(1, 40),
            **changes,
        )
    bids = tuple((mid - half - tick * i, D(rng.randint(1, 500))) for i in range(rng.randint(0, 50)))
    asks = tuple((mid + half + tick * i, D(rng.randint(1, 500))) for i in range(rng.randint(0, 50)))
    market_book = None if rng.random() < 0.1 else BookSnapshot(bids=bids, asks=asks)
    market_ticker = ticker(mid=str(mid)) if rng.random() < 0.7 else None
    cap = rng.choice([None, 30, 1000])
    # Unknown, Lighter Standard (0), Lighter Premium (0.4 bps), a CEX-like 2 bps, a rebate.
    fee = rng.choice([None, D(0), PREMIUM_FEE, D("0.0002"), D("-0.0001")])
    return config, MarketContext(market_meta, market_book, market_ticker, cap, fee)


def gate(market_meta: MarketMeta, side: Side, price: Decimal, size: Decimal) -> list[str]:
    request = OrderRequest(
        client_id="1",
        venue=market_meta.venue,
        account="main",
        symbol=market_meta.symbol,
        side=side,
        price=price,
        size=size,
        post_only=True,
    )
    return validate_order(market_meta, request)


@pytest.mark.parametrize("seed", range(4))
def test_random_grids_keep_every_money_invariant(seed: int) -> None:
    rng = random.Random(20261011 + seed)  # deterministic: the same grids every run
    checked = 0
    for _ in range(60):
        config, market = random_case(rng)
        ladder = build_ladder(config, market.meta, market.venue_order_cap, market.maker_fee)
        result = preview_from_ladder(ladder, market.book, market.ticker)
        assert result == preview_grid(config, market)
        if ladder.stopped:
            assert result.rungs == () and result.issues[-1].severity == "error"
            continue
        checked += 1
        rungs = ladder.rungs
        # Budgets are whole cents and add up EXACTLY to the total size.
        assert sum(rung.budget for rung in rungs) == config.total_usd
        assert all(rung.budget == rung.budget.quantize(D("0.01")) for rung in rungs)
        ref = reference_price(market.book, market.ticker)
        resting_value = D(0)
        for rung in rungs:
            # Sizes: whole lots, never worth more than the budget, no lot left unbought.
            assert rung.size % market.meta.lot_size == 0 and rung.size >= 0
            assert rung.notional == rung.size * rung.price and rung.notional <= rung.budget
            assert rung.budget - rung.notional < rung.price * market.meta.lot_size
            # Prices on their step (tick, or Hyperliquid's significant figures).
            sig = market.meta.max_price_sig_figs
            assert is_multiple_of(rung.price, price_step_at(rung.price, market.meta.tick_size, sig))
            assert is_multiple_of(
                rung.tp_price, price_step_at(rung.tp_price, market.meta.tick_size, sig)
            )
            # A take-profit always sells above its own entry.
            assert rung.tp_price > rung.price
            # Every rung the maths does not flag passes the real order gate: buy and exit.
            if not (rung.below_min_size or rung.below_min_notional):
                assert gate(market.meta, Side.BUY, rung.price, rung.size) == []
                assert gate(market.meta, Side.SELL, rung.tp_price, rung.size) == []
            elif rung.size > 0:  # (a size of 0 is not even an order)
                # The gate refuses exactly what the maths flags.
                assert gate(market.meta, Side.BUY, rung.price, rung.size) != []
        for preview_rung in result.rungs:
            if preview_rung.status != "resting":
                continue
            rung = rungs[preview_rung.index]
            # A resting bid is never at or above the price, never crosses the ask, never flagged.
            assert ref is not None and rung.price < ref
            if market.book is not None and market.book.asks:
                assert rung.price < market.book.asks[0][0]
            assert not (rung.below_min_size or rung.below_min_notional)
            resting_value += rung.notional
        # Fees: unknown is a warning, never a silent zero; a grid the maths does not flag
        # makes money on every completed cycle at its own prices, after both maker fees.
        fee = market.maker_fee
        if fee is None:
            assert "fees_unknown" in codes(result)
            assert result.stats.round_trip_fee_bps is None
        elif "take_profit_below_fees" not in codes(result):
            for rung in rungs:
                kept = (rung.tp_price * (1 - fee)) - (rung.price * (1 + fee))
                assert kept > 0, (rung.price, rung.tp_price, fee)
        cap = result.ladder.rest_cap
        assert cap is None or result.stats.can_rest_now <= cap
        if config.risk.max_position_usd is not None:
            assert resting_value <= config.risk.max_position_usd
        assert result.in_range is not False or result.stats.can_rest_now == 0
        # Prices never go down the ladder (equal only when two rungs collide, an error).
        for previous, rung in pairwise(rungs):
            assert rung.price >= previous.price
            if rung.price == previous.price:
                assert "rung_prices_collide" in codes(result)
    assert checked >= 30
