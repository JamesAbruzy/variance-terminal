"""Generate the grid golden vectors in shared/grid-vectors/ (Phase 3 contract §8).

Each vector is one JSON file: a grid config, a market (rules, book, ticker, the venue's order
cap, the account's maker fee) and the preview the ENGINE's maths gives for them
(``app.grid.maths.preview_grid``).
The engine tests (tests/test_grid_vectors.py) and the web tests
(web/src/lib/grid/vectors.test.ts) both run every file and must reproduce ``expected`` to the
last digit; that is how the browser's decimal.js mirror is proven to match the engine.

Nobody edits the files by hand. To change a vector, change a case here (or fix the maths)
and regenerate, from engine/:

    .venv/Scripts/python -I scripts/gen_grid_vectors.py          (Linux/macOS: .venv/bin/python)
    .venv/Scripts/python -I scripts/gen_grid_vectors.py --check  (writes nothing; exit 1 = stale)

Writing also deletes NNN-*.json files that no case produces any more. Every case has a
``check`` that fails the generator when the case no longer pins what its description says
(for example a "nothing rests" case where something rests after a maths change).
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.grid.config import GridConfig
from app.grid.maths import MarketContext, preview_grid

ENGINE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE_DIR.parent
VECTORS_DIR = REPO_ROOT / "shared" / "grid-vectors"
VECTOR_FORMAT = 1
MIN_CASES = 46  # the contract's required cases (§8.4); more may be added, none dropped
_FILE_RE = re.compile(r"^\d{3}-[a-z0-9]+(-[a-z0-9]+)*\.json$")

Json = dict[str, Any]


class CaseError(Exception):
    """A case does not pin what its description says (or is malformed)."""


def expect(condition: bool, message: str) -> None:
    """Like assert, but never stripped by ``python -O``."""
    if not condition:
        raise CaseError(message)


# =========================================================================== markets (§8.4)


def _meta(
    venue: str,
    symbol: str,
    market_type: str,
    base: str,
    quote: str,
    tick: str,
    lot: str,
    min_size: str,
    min_notional: str,
    max_leverage: str | None,
    sig_figs: int | None = None,
) -> Json:
    """A market's rules: exactly the 11 keys of §7.1 (MarketMeta without the fees)."""
    return {
        "venue": venue,
        "symbol": symbol,
        "market_type": market_type,
        "base": base,
        "quote": quote,
        "tick_size": tick,
        "lot_size": lot,
        "min_size": min_size,
        "min_notional": min_notional,
        "max_leverage": max_leverage,
        "max_price_sig_figs": sig_figs,
    }


SOL_LIGHTER = _meta(
    "lighter", "SOL-PERP", "perp", "SOL", "USDC", "0.001", "0.001", "0.050", "10", "50"
)
LIT_LIGHTER_SPOT = _meta(
    "lighter", "LIT/USDC", "spot", "LIT", "USDC", "0.0001", "0.1", "1", "5", None
)
PRL_LIGHTER = _meta("lighter", "PRL-PERP", "perp", "PRL", "USDC", "0.0001", "0.1", "1", "5", "5")
BTC_HYPERLIQUID = _meta(
    "hyperliquid", "BTC-PERP", "perp", "BTC", "USDC", "0.1", "0.00001", "0.00001", "10", "40", 5
)
# A sub-dollar Hyperliquid perp (szDecimals 0: tick 0.000001, whole-coin lots).
PUMP_HYPERLIQUID = _meta(
    "hyperliquid", "PUMP-PERP", "perp", "PUMP", "USDC", "0.000001", "1", "1", "10", "10", 5
)
# Binance publishes no maximum leverage without keys, so its perps get leverage_unchecked.
BTC_BINANCE = _meta(
    "binance", "BTC-PERP", "perp", "BTC", "USDT", "0.10", "0.001", "0.001", "100", None
)
SOL_BINANCE_SPOT = _meta(
    "binance", "SOL/USDT", "spot", "SOL", "USDT", "0.01", "0.001", "0.001", "5", None
)
# A coarse-tick Binance perp (tick 0.5): half ticks are where divide-then-round goes wrong.
YFI_BINANCE = _meta(
    "binance", "YFI-PERP", "perp", "YFI", "USDT", "0.5", "0.001", "0.001", "5", None
)
# A tick-0.01 perp for the SNAP case (a made-up base: the case is about the tick, not the coin).
SNAP_BINANCE = _meta(
    "binance", "SNAP-PERP", "perp", "SNAP", "USDT", "0.01", "0.001", "0.001", "20", None
)

# §7.12's book: bid 110.299, ask 110.300, so the reference price is 110.2995.
SOL_BOOK: Json = {
    "bids": [["110.299", "5.200"], ["110.298", "3.100"], ["110.297", "40.000"]],
    "asks": [["110.300", "4.000"], ["110.301", "8.000"]],
}


# The maker fee the engine assumes for the default account (app.venues.limits.maker_fee with
# LIGHTER_ACCOUNT_TIER=standard): 0 on Lighter, unknown (null) on every other venue.
STANDARD_MAKER_FEE: dict[str, str | None] = {"lighter": "0"}
LIGHTER_PREMIUM_MAKER_FEE = "0.00004"  # 0.4 bps, Premium without staking


class _Default:
    """Marker: "the default account's maker fee for this market's venue"."""


DEFAULT = _Default()


def market(
    meta: Json,
    book: Json | None = None,
    ticker: Json | None = None,
    venue_order_cap: int | None = None,
    maker_fee: str | _Default | None = DEFAULT,
) -> Json:
    fee = STANDARD_MAKER_FEE.get(meta["venue"]) if isinstance(maker_fee, _Default) else maker_fee
    return {
        "meta": copy.deepcopy(meta),
        "book": copy.deepcopy(book),
        "ticker": copy.deepcopy(ticker),
        "venue_order_cap": venue_order_cap,
        "maker_fee": fee,
    }


def sol_market(**changes: Any) -> Json:
    """Lighter SOL-PERP with §7.12's book and Lighter Standard's cap of 30."""
    values: dict[str, Any] = {"book": SOL_BOOK, "ticker": None, "venue_order_cap": 30}
    values.update(changes)
    return market(SOL_LIGHTER, **values)


# =========================================================================== configs (§6)

# §6.1: the reference grid (golden vector 001).
BASE_CONFIG: Json = {
    "schema_version": 1,
    "venue": "lighter",
    "account": "main",
    "symbol": "SOL-PERP",
    "market_type": "perp",
    "leverage": 1,
    "grid_type": "static",
    "range": {"min_price": "104.15", "max_price": "117.776"},
    "bins": None,
    "dynamic": None,
    "ladder": {"rungs": 12, "spacing": "auto", "spacing_bps": None, "placement": 0},
    "take_profit_bps": "10",
    "total_usd": "500",
    "capital": {"shape": "spot", "weighting": 0, "concentration": 0},
    "signals": {
        "when_not_bullish": "pause_buys",
        "timeframe": "1h",
        "agreement": "majority",
        "follow_regime": False,
        "indicators": [],
    },
    "adaptation": {
        "enabled": False,
        "spacing_from_volatility": 0,
        "spacing_from_regime": 0,
        "capital_from_regime": 0,
        "weighting_from_momentum": 0,
        "take_profit_from_regime": 0,
    },
    "risk": {
        "stop_loss_bps": None,
        "max_position_usd": None,
        "max_open_orders": 8,
        "activation_band_bps": "500",
        "post_only_cushion_bps": "1",
        "park_far_exits_bps": None,
    },
}

DEFAULT_DYNAMIC: Json = {
    "mode": "trailing",
    "trailing_trigger_bps": "50",
    "exit_grace_seconds": 300,
    "schedule_minutes": 240,
    "schedule_min_move_bps": "100",
    "cooldown_seconds": 600,
    "max_rebalances_per_day": 12,
}

MANUAL = "manual"  # marker: switch the ladder to manual spacing (see config())
BIN_LADDER: Json = {"rungs": None, "spacing": "auto", "spacing_bps": None, "placement": 0}


def _merge(base: Json, changes: Mapping[str, Any]) -> Json:
    """``base`` with ``changes`` applied: a dict value merges into a dict, anything else
    (None, a list, a string) replaces."""
    merged = copy.deepcopy(base)
    for key, value in changes.items():
        if key not in merged:
            raise CaseError(f"unknown config key {key!r}")
        if isinstance(value, Mapping) and isinstance(merged[key], dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def config(**changes: Any) -> Json:
    """The reference config (§6.1) with ``changes``."""
    return _merge(BASE_CONFIG, changes)


def market_config(meta: Json, **changes: Any) -> Json:
    """A config for ``meta``'s market: venue, symbol and type follow the market."""
    values: dict[str, Any] = {
        "venue": meta["venue"],
        "symbol": meta["symbol"],
        "market_type": meta["market_type"],
    }
    values.update(changes)
    return config(**values)


def price_range(low: str, high: str) -> Json:
    return {"min_price": low, "max_price": high}


def manual_ladder(spacing_bps: str) -> Json:
    return {"rungs": None, "spacing": "manual", "spacing_bps": spacing_bps, "placement": 0}


def bins(anchor: str, step_bps: int, lo: int, hi: int) -> Json:
    return {"anchor_price": anchor, "bin_step_bps": step_bps, "lo": lo, "hi": hi}


def bin_config(meta: Json, bin_values: Json, **changes: Any) -> Json:
    return market_config(
        meta, grid_type="bin", range=None, bins=bin_values, ladder=BIN_LADDER, **changes
    )


# =========================================================================== checks on results


def codes(result: Json) -> list[str]:
    return [issue["code"] for issue in result["issues"]]


def errors(result: Json) -> list[str]:
    return [issue["code"] for issue in result["issues"] if issue["severity"] == "error"]


def statuses(result: Json) -> list[str]:
    return [rung["status"] for rung in result["rungs"]]


def resting_indexes(result: Json) -> list[int]:
    return [rung["index"] for rung in result["rungs"] if rung["status"] == "resting"]


def prices(result: Json, key: str = "price") -> list[Decimal]:
    return [Decimal(rung[key]) for rung in result["rungs"]]


def has_code(code: str) -> Callable[[Json], None]:
    def check(result: Json) -> None:
        expect(code in codes(result), f"expected issue {code}, got {codes(result)}")

    return check


def stopped_with(code: str) -> Callable[[Json], None]:
    def check(result: Json) -> None:
        expect(result["ladder"]["rungs"] == 0 and result["rungs"] == [], "not a stopped ladder")
        expect(codes(result)[-1] == code, f"the stop issue should be {code}: {codes(result)}")
        expect(result["in_range"] is None, "a stopped ladder has in_range null")

    return check


def no_errors(result: Json) -> None:
    expect(errors(result) == [], f"unexpected errors {errors(result)}")


def all_of(*checks: Callable[[Json], None]) -> Callable[[Json], None]:
    def check(result: Json) -> None:
        for one in checks:
            one(result)

    return check


def on_multiple(step: str, key: str = "price") -> Callable[[Json], None]:
    def check(result: Json) -> None:
        unit = Decimal(step)
        for value in prices(result, key):
            expect(value % unit == 0, f"{key} {value} is not a multiple of {step}")

    return check


# --- case-specific checks ---


def check_001(result: Json) -> None:
    # §7.12, the numbers the architect's two prototypes agreed on.
    expect([str(p) for p in prices(result)][:3] == ["104.15", "105.32", "106.504"], "001 prices")
    expect(resting_indexes(result) == [1, 2, 3, 4, 5], "001 resting rungs")
    stats = result["stats"]
    expect(stats["avg_cost_if_filled"] == "110.669", "001 avg cost")
    expect(stats["resting_now_usd"] == "208.05" and stats["waiting_usd"] == "291.95", "001 split")
    expect(result["ladder"]["gap_bps"] == "112.4" and result["issues"] == [], "001 gap, issues")
    expect(result["advanced_set_count"] == 1, "001 N set")


def check_002(result: Json) -> None:
    expect(result["ladder"]["rungs"] == 114, "114 rungs")
    expect(result["in_range"] is False, "price below the range")
    expect(result["stats"]["can_rest_now"] == 0, "nothing rests")
    expect(set(statuses(result)) == {"waiting"}, "every rung waits")
    expect(codes(result) == ["price_outside_range"], f"only the banner: {codes(result)}")


def check_003(result: Json) -> None:
    crossing = [
        rung
        for rung in result["rungs"]
        if Decimal(rung["price"]) < 10000 < Decimal(rung["tp_price"])
    ]
    expect(len(crossing) >= 1, "a take-profit must cross 10000")
    for rung in crossing:
        expect(Decimal(rung["tp_price"]) % 1 == 0, "above 10000 the step is 1")
    for rung in result["rungs"]:
        for key in ("price", "tp_price"):
            value = Decimal(rung[key])
            step = Decimal(1) if value >= 10000 else Decimal("0.1")
            expect(value % step == 0, f"{key} {value} not on the 5-significant-figure step")
    expect(any(Decimal(r["price"]) >= 10000 for r in result["rungs"]), "rungs above 10000")
    no_errors(result)


def check_004(result: Json) -> None:
    for rung in result["rungs"]:
        for key in ("price", "tp_price"):
            digits = rung[key].replace("0.", "").lstrip("0")
            expect(len(digits) <= 5, f"{rung[key]} has more than 5 significant figures")
    no_errors(result)


def check_013(result: Json) -> None:
    expect(result["ladder"]["rungs"] == 2, "two rungs")
    no_errors(result)


def check_014(result: Json) -> None:
    expect(result["ladder"]["rungs"] == 500, "500 rungs")
    no_errors(result)


def check_015(result: Json) -> None:
    expect(result["ladder"]["gap_bps"] == "25.5", "the nominal gap is the manual spacing")
    expect(result["ladder"]["rungs"] > 2, "several rungs")
    no_errors(result)


def check_018(result: Json) -> None:
    expect(result["ladder"]["rungs"] == 41, "bins -20..20")
    expect(result["rungs"][20]["price"] == "110.3", "bin 0 is the anchor exactly")
    expect(result["in_range"] is True, "price inside the bins")
    no_errors(result)


def check_019(result: Json) -> None:
    expect(result["ladder"]["rungs"] == 51 and result["in_range"] is False, "above the bins")
    expect(codes(result) == ["price_outside_range"], f"{codes(result)}")
    expect(result["issues"][0]["field"] == "bins", "bin grids point at bins")


def check_026(result: Json) -> None:
    budgets = [rung["budget_usd"] for rung in result["rungs"]]
    expect(budgets == ["17.64"] * 4 + ["17.63"] * 3, f"ties go to the lower rungs: {budgets}")
    expect(sum(Decimal(b) for b in budgets) == Decimal("123.45"), "cents add up")


def check_027(result: Json) -> None:
    expect(result["ref_price"] == "110.3005", "ref from the ticker's mid")
    expect(codes(result) == ["no_book"], f"{codes(result)}")
    expect(result["stats"]["exit_price"] is None, "no exit walk without a book")


def check_028(result: Json) -> None:
    expect(result["ref_price"] is None and result["in_range"] is None, "no price")
    expect(codes(result) == ["no_price", "no_book"], f"{codes(result)}")
    expect(result["stats"]["can_rest_now"] == 0, "nothing rests without a price")


def check_029(result: Json) -> None:
    expect(result["ref_price"] == "110.31", "ref from the ticker's last (mid is null)")
    expect(result["stats"]["book_levels"] == 2, "the exit walk still uses the bids")
    expect(result["stats"]["can_rest_now"] > 0, "bids rest below ref x (1 - cushion)")


def check_030(result: Json) -> None:
    stats = result["stats"]
    expect(stats["book_fully_absorbs"] is False, "partial")
    expect(Decimal(stats["book_can_absorb_pct"]) < 100, "below 100 %")
    expect("book_too_thin" in codes(result), f"{codes(result)}")
    # A partial walk prices only what the bids take (bounds for a full exit), and says so.
    expect(stats["exit_price"] == "110.277" and stats["book_levels"] == 2, "the part taken")
    message = next(i["message"] for i in result["issues"] if i["code"] == "book_too_thin")
    expect("cover only that part" in message, message)


def check_031(result: Json) -> None:
    expect(Decimal(result["stats"]["exit_slippage_bps"]) > 30, "above 30 bps")
    expect(result["stats"]["book_fully_absorbs"] is True, "the book takes it all")
    expect(codes(result) == ["exit_slippage_high"], f"{codes(result)}")


def check_032(result: Json) -> None:
    expect(result["in_range"] is False, "above the range")
    expect(Decimal(result["ref_price"]) > Decimal(result["ladder"]["range_max"]), "above")
    expect(codes(result) == ["price_outside_range"], f"{codes(result)}")
    expect(result["stats"]["can_rest_now"] == 0, "nothing rests")


def check_033(result: Json) -> None:
    expect(result["ref_price"] == "104" and result["in_range"] is True, "ref = min, in range")
    stats = result["stats"]
    expect(stats["committed_now_usd"] is None and stats["avg_to_current_price"] is None, "B empty")
    expect(stats["can_rest_now"] == 0, "no rung strictly below the price")


def check_034(result: Json) -> None:
    expect(result["ladder"]["rest_cap"] == 3 and result["stats"]["can_rest_now"] == 3, "cap 3")
    expect(resting_indexes(result) == [3, 4, 5], "the three nearest the price")


def check_035(result: Json) -> None:
    expect(result["ladder"]["rest_cap"] == 30, "Lighter Standard's cap")
    expect(result["stats"]["can_rest_now"] == 30, "the cap binds")
    expect("venue_order_cap" in codes(result), f"{codes(result)}")


def check_036(result: Json) -> None:
    expect("max_position_below_total" in codes(result), f"{codes(result)}")
    stats = result["stats"]
    expect(stats["can_rest_now"] == 2, "the walk stops before passing max position")
    expect(Decimal(stats["resting_now_usd"]) <= 100, "never above max position")


def check_037(result: Json) -> None:
    expect(resting_indexes(result) == [0, 1, 2, 3, 4, 5], "no band: rung 0 rests too")


def check_038(result: Json) -> None:
    expect(result["rungs"][5]["status"] == "waiting", "rung 5 is within 50 bps of the ask")
    expect(resting_indexes(result) == [1, 2, 3, 4], "the lower rungs still rest")


def check_039(result: Json) -> None:
    issue = result["issues"][0]
    expect(issue["code"] == "leverage_too_high", f"{codes(result)}")
    expect(issue["message"] == "Lighter allows at most 5x on PRL-PERP.", issue["message"])


def check_040(result: Json) -> None:
    # Binance publishes neither the maximum leverage nor the account's fee without keys.
    expect(codes(result) == ["leverage_unchecked", "fees_unknown"], f"{codes(result)}")
    stats = result["stats"]
    expect(stats["round_trip_fee_bps"] is None and stats["net_take_profit_bps"] is None, "fees")
    no_errors(result)


def check_041(result: Json) -> None:
    expect(codes(result) == ["market_mismatch"], f"{codes(result)}")


def check_042(result: Json) -> None:
    for rung in result["rungs"]:
        expect(
            Decimal(rung["tp_price"]) == Decimal(rung["price"]) + Decimal("0.5"),
            "the take-profit is the next tick up",
        )


def check_043(result: Json) -> None:
    expect(result["advanced_set_count"] == 21, f"N set = {result['advanced_set_count']}")


def check_044(result: Json) -> None:
    expect(
        result["issues"][-1]["message"] == "The lowest rung, 0.0005, is below one price step "
        "(0.001) of SOL-PERP: raise the minimum price.",
        result["issues"][-1]["message"],
    )


def check_045(result: Json) -> None:
    expect(result["rungs"][2]["price"] == "6.25", "SNAP keeps 6.25 (exp/ln give 6.2499...98)")
    expect(result["rungs"][1]["price"] == "2.5", "rung 1 is 2.5")


def check_046(result: Json) -> None:
    expect(result["stats"]["book_levels"] == 50, "50 levels used")


def check_047(result: Json) -> None:
    expect(result["ladder"]["gap_bps"] == "37.25", "the manual gap")
    check_003(result)  # the same significant-figure rules across 10000


def check_053(result: Json) -> None:
    # 100 x 1.0625^k: rung 5 is exactly 135.408115386962890625, an exact binary fraction.
    expect(result["ladder"]["rungs"] == 12, "1.0625^11 < 2 < 1.0625^12")
    expect(result["rungs"][5]["price"] == "135.408", "rung 5 rounds down to the tick")
    expect(result["rungs"][1]["price"] == "106.25", "rung 1")
    no_errors(result)


def check_054(result: Json) -> None:
    expect(result["ladder"]["rungs"] == 11, "bins -5..5")
    expect(result["rungs"][5]["price"] == "100", "bin 0 is the anchor exactly")
    expect(result["rungs"][10]["price"] == "135.408", "bin 5 is 100 x (17/16)^5, on the tick")
    expect(result["ladder"]["range_max"] == "135.408115386962890625", "the exact raw bin price")
    no_errors(result)


def check_055(result: Json) -> None:
    expect(errors(result) == ["take_profit_below_fees"], f"{codes(result)}")
    stats = result["stats"]
    # 0.4 + 0.4 x 1.00008 = 0.800032 bps a cycle: just above a 0.8 bps take-profit.
    expect(stats["round_trip_fee_bps"] == "0.81", stats["round_trip_fee_bps"])
    expect(stats["net_take_profit_bps"] == "-0.01", stats["net_take_profit_bps"])


def check_056(result: Json) -> None:
    stats = result["stats"]
    # 0.4 + 0.4 x 1.001 = 0.8004 bps: 0.81 rounded up; 10 - 0.8004 = 9.1996: 9.19 rounded down.
    expect(stats["round_trip_fee_bps"] == "0.81", stats["round_trip_fee_bps"])
    expect(stats["net_take_profit_bps"] == "9.19", stats["net_take_profit_bps"])
    expect(result["issues"] == [], f"{codes(result)}")


def check_057(result: Json) -> None:
    stats = result["stats"]
    # A 1 bps rebate: -1 + -1 x 1.001 = -2.001 bps, rounded up to -2; 12.001 rounded down to 12.
    expect(stats["round_trip_fee_bps"] == "-2", stats["round_trip_fee_bps"])
    expect(stats["net_take_profit_bps"] == "12", stats["net_take_profit_bps"])
    no_errors(result)


def check_058(result: Json) -> None:
    first = result["issues"][0]
    expect(first["code"] == "rung_below_min_notional" and first["rung"] == 0, f"{codes(result)}")
    expect(result["rungs"][0]["notional_usd"] == "9.9984", "rung 0 is worth $9.9984")
    expect(
        first["message"] == "Rung 1 at 104.15 would be a $9.99 order, below the minimum order "
        "value of $10 on SOL-PERP.",
        first["message"],
    )
    expect(result["stats"]["per_rung_usd_min"] == "9.89", "rounded down, never up to the minimum")


# =========================================================================== the cases


@dataclass(frozen=True)
class Case:
    number: int
    slug: str
    description: str
    config: Json
    market: Json
    check: Callable[[Json], None] = field(default=no_errors)

    @property
    def name(self) -> str:
        return f"{self.number:03d}-{self.slug}"


def _deep_book(levels: int, best_bid: str, best_ask: str, step: str, size: str) -> Json:
    bid, ask, tick = Decimal(best_bid), Decimal(best_ask), Decimal(step)
    return {
        "bids": [[str(bid - tick * i), size] for i in range(levels)],
        "asks": [[str(ask + tick * i), size] for i in range(levels)],
    }


PRL_BOOK: Json = {"bids": [["1.4046", "800.0"]], "asks": [["1.4154", "600.0"]]}
BTC_BINANCE_BOOK: Json = {
    "bids": [["83083.00", "1.500"], ["83082.90", "2.100"]],
    "asks": [["83083.10", "2.000"]],
}
YFI_BOOK: Json = {"bids": [["4210.5", "3.200"], ["4210.0", "5.000"]], "asks": [["4211.0", "2.000"]]}

CASES: tuple[Case, ...] = (
    Case(
        1,
        "sol-lighter-static-spot-reference",
        "The worked example of the contract (§6.1, §7.12): Lighter SOL-PERP, 12 rungs, $500, "
        "10 bps, Spot shape, 5 of 12 bids resting, 1 advanced setting.",
        config(),
        sol_market(),
        check_001,
    ),
    Case(
        2,
        "lit-lighter-spot-bidask-below-range",
        "Lighter LIT/USDC spot, 114 rungs, $2900, 35 bps take-profit, Bid-Ask concentrated 20 "
        "%, price 3.6810 below the range 3.9782-6.9836: price_outside_range, nothing rests.",
        market_config(
            LIT_LIGHTER_SPOT,
            range=price_range("3.9782", "6.9836"),
            ladder={"rungs": 114},
            take_profit_bps="35",
            total_usd="2900",
            capital={"shape": "bid_ask", "concentration": 20},
            risk={"max_position_usd": "2900", "max_open_orders": 30},
        ),
        market(
            LIT_LIGHTER_SPOT,
            {
                "bids": [["3.6808", "1200.0"], ["3.6805", "900.0"]],
                "asks": [["3.6812", "800.0"]],
            },
            venue_order_cap=30,
        ),
        check_002,
    ),
    Case(
        3,
        "hyperliquid-sigfigs-across-10000",
        "Hyperliquid BTC-PERP with 5 significant figures, range 9500-10500: the price step is "
        "0.1 below 10000 and 1 above it, and a take-profit above 10000 rounds up on the "
        "coarser step.",
        market_config(
            BTC_HYPERLIQUID,
            leverage=3,
            range=price_range("9500", "10500"),
            ladder={"rungs": 21},
            take_profit_bps="25",
            total_usd="4200",
        ),
        market(
            BTC_HYPERLIQUID,
            {"bids": [["10010", "2.50000"], ["10009", "1.20000"]], "asks": [["10011", "1.90000"]]},
        ),
        check_003,
    ),
    Case(
        4,
        "hyperliquid-subdollar-sigfigs",
        "A sub-dollar Hyperliquid perp near 0.0123 (tick 0.000001, whole-coin lots, 5 "
        "significant figures): every rung and take-profit has at most 5 significant figures.",
        market_config(
            PUMP_HYPERLIQUID,
            leverage=2,
            range=price_range("0.0110", "0.0135"),
            ladder={"rungs": 10},
            take_profit_bps="20",
        ),
        market(
            PUMP_HYPERLIQUID,
            {
                "bids": [["0.012301", "50000"], ["0.012300", "120000"]],
                "asks": [["0.012305", "40000"]],
            },
        ),
        check_004,
    ),
    Case(
        5,
        "tick-half-exact-division",
        "A Binance perp with a 0.5 tick: every rung and take-profit lands on a half tick, and "
        "exact integer division never rounds a bid up or an ask down.",
        market_config(
            YFI_BINANCE,
            leverage=2,
            range=price_range("4000", "4400"),
            ladder={"rungs": 15},
            total_usd="1500",
        ),
        market(YFI_BINANCE, YFI_BOOK),
        all_of(on_multiple("0.5"), on_multiple("0.5", "tp_price")),
    ),
    Case(
        6,
        "placement-packed-low",
        "Rung placement -100 (packed low): K = 8, the middle rung sits 10 % of the way up the "
        "range.",
        config(ladder={"placement": -100}),
        sol_market(),
    ),
    Case(
        7,
        "placement-packed-high",
        "Rung placement +100 (packed high): K = -8/9, the middle rung sits 90 % of the way up.",
        config(ladder={"placement": 100}),
        sol_market(),
    ),
    Case(
        8,
        "placement-37-curve",
        "Rung placement 37 with a Curve shape (concentration 40): warped positions feed the shape.",
        config(ladder={"placement": 37}, capital={"shape": "curve", "concentration": 40}),
        sol_market(),
    ),
    Case(
        9,
        "curve-concentration-0",
        "Curve with concentration 0 (a = 1): the middle gets about twice the edges' capital.",
        config(capital={"shape": "curve", "concentration": 0}, total_usd="1000"),
        sol_market(),
    ),
    Case(
        10,
        "curve-concentration-100",
        "Curve with concentration 100 (a = 25): the middle gets about 26 times the edges' capital.",
        config(capital={"shape": "curve", "concentration": 100}, total_usd="2000"),
        sol_market(),
    ),
    Case(
        11,
        "bidask-weighting-top",
        "Bid-Ask with concentration 50 and weighting +100: heavy edges, tilted toward the top.",
        config(
            capital={"shape": "bid_ask", "concentration": 50, "weighting": 100},
            total_usd="1000",
        ),
        sol_market(),
    ),
    Case(
        12,
        "spot-weighting-bottom",
        "Spot shape with weighting -100: tilt 1.8 at the bottom, 0.2 at the top.",
        config(capital={"weighting": -100}, total_usd="1000"),
        sol_market(),
    ),
    Case(
        13,
        "two-rungs",
        "The smallest ladder: N = 2.",
        config(ladder={"rungs": 2}),
        sol_market(),
        check_013,
    ),
    Case(
        14,
        "five-hundred-rungs",
        "The largest ladder: N = 500 from 80 to 160, $50,000.",
        config(range=price_range("80", "160"), ladder={"rungs": 500}, total_usd="50000"),
        sol_market(),
        check_014,
    ),
    Case(
        15,
        "manual-spacing",
        "Manual spacing of 25.5 bps: the rung count follows from the range.",
        config(ladder=manual_ladder("25.5"), total_usd="1000"),
        sol_market(),
        check_015,
    ),
    Case(
        16,
        "manual-spacing-too-few",
        "Manual spacing of 200 bps over 104-105: only one rung fits, so the ladder stops with "
        "too_few_rungs.",
        config(range=price_range("104", "105"), ladder=manual_ladder("200")),
        sol_market(),
        stopped_with("too_few_rungs"),
    ),
    Case(
        17,
        "manual-spacing-too-many",
        "Manual spacing of 1 bps over 100-200: more than 500 rungs fit, so the ladder stops "
        "with too_many_rungs.",
        config(range=price_range("100", "200"), ladder=manual_ladder("1")),
        sol_market(),
        stopped_with("too_many_rungs"),
    ),
    Case(
        18,
        "bin-basic",
        "A bin ladder anchored on the tick at 110.3, bin step 10 bps, bins -20 to 20: bin 0 is "
        "the anchor exactly.",
        bin_config(SOL_LIGHTER, bins("110.3", 10, -20, 20), total_usd="1000"),
        sol_market(),
        check_018,
    ),
    Case(
        19,
        "bin-below-anchor-price-above",
        "Bins -80 to -30 below the anchor with the price above them: price_outside_range on "
        "the bins.",
        bin_config(SOL_LIGHTER, bins("110.3", 10, -80, -30), total_usd="1000"),
        sol_market(),
        check_019,
    ),
    Case(
        20,
        "bin-too-far",
        "Bins 30 to 40 at a 1000 bps step reach more than 20 times the anchor: stop with "
        "bins_too_far.",
        bin_config(SOL_LIGHTER, bins("100", 1000, 30, 40)),
        sol_market(),
        stopped_with("bins_too_far"),
    ),
    Case(
        21,
        "bin-too-wide",
        "Bins -16 to 16 at a 1000 bps step stay near the anchor but span more than 20 times "
        "their lowest price: stop with range_too_wide.",
        bin_config(SOL_LIGHTER, bins("100", 1000, -16, 16)),
        sol_market(),
        stopped_with("range_too_wide"),
    ),
    Case(
        22,
        "dynamic-trailing-same-as-static",
        "A dynamic (trailing) grid previews exactly like the same static grid (vector 001).",
        config(grid_type="dynamic", dynamic=DEFAULT_DYNAMIC),
        sol_market(),
    ),
    Case(
        23,
        "collision-coarse-tick",
        "25 rungs over 4000-4010 on a 0.5 tick: neighbouring rungs round to the same price "
        "(rung_prices_collide).",
        market_config(
            YFI_BINANCE, range=price_range("4000", "4010"), ladder={"rungs": 25}, total_usd="2500"
        ),
        market(YFI_BINANCE, {"bids": [["4005.0", "3.000"]], "asks": [["4005.5", "2.000"]]}),
        has_code("rung_prices_collide"),
    ),
    Case(
        24,
        "below-min-notional",
        "Binance BTC-PERP's minimum order value of 100: $95 budgets buy one lot worth about "
        "$83, so every rung is rung_below_min_notional.",
        market_config(
            BTC_BINANCE,
            leverage=2,
            range=price_range("80000", "86000"),
            total_usd="1140",
        ),
        market(BTC_BINANCE, BTC_BINANCE_BOOK),
        lambda result: expect(
            codes(result).count("rung_below_min_notional") == 12
            and "rung_below_min_size" not in codes(result),
            f"{codes(result)}",
        ),
    ),
    Case(
        25,
        "below-min-size-coarse-lot",
        "Binance BTC's 0.001 lot with $41.67 budgets: not one lot fits, size 0, every rung is "
        "rung_below_min_size.",
        market_config(BTC_BINANCE, leverage=2, range=price_range("80000", "86000")),
        market(BTC_BINANCE, BTC_BINANCE_BOOK),
        lambda result: expect(
            codes(result).count("rung_below_min_size") == 12
            and all(rung["size"] == "0" for rung in result["rungs"]),
            f"{codes(result)}",
        ),
    ),
    Case(
        26,
        "remainder-cents-ties",
        "$123.45 over 7 equal rungs: 4 leftover cents with tied remainders go to the lowest 4 "
        "rungs.",
        config(ladder={"rungs": 7}, total_usd="123.45"),
        sol_market(),
        check_026,
    ),
    Case(
        27,
        "no-book-ticker-mid",
        "No book: the reference price is the ticker's mid, and no_book is raised.",
        config(),
        sol_market(book=None, ticker={"mid": "110.3005", "last": "110.31", "mark": "110.29"}),
        check_027,
    ),
    Case(
        28,
        "no-price",
        "No book and no ticker: no reference price (no_price), nothing rests.",
        config(),
        sol_market(book=None, ticker=None),
        check_028,
    ),
    Case(
        29,
        "bids-only-book",
        "A book with bids but no asks: the reference price comes from the ticker (its last, "
        "mid being null) and the ask cap from the reference price.",
        config(),
        sol_market(
            book={"bids": [["110.299", "5.200"], ["110.298", "3.100"]], "asks": []},
            ticker={"mid": None, "last": "110.31", "mark": "110.29"},
        ),
        check_029,
    ),
    Case(
        30,
        "thin-book-partial",
        "Bids for only part of the position: book_too_thin, and book_can_absorb_pct below 100.",
        config(),
        sol_market(
            book={
                "bids": [["110.299", "1.000"], ["110.250", "0.800"]],
                "asks": [["110.300", "4.000"]],
            }
        ),
        check_030,
    ),
    Case(
        31,
        "slippage-above-assumed",
        "Bids that fall away fast: selling the full position costs more than the 30 bps the "
        "engine assumes (exit_slippage_high).",
        config(),
        sol_market(
            book={
                "bids": [["110.299", "0.500"], ["109.500", "1.000"], ["108.000", "10.000"]],
                "asks": [["110.300", "4.000"]],
            }
        ),
        check_031,
    ),
    Case(
        32,
        "price-above-range",
        "The price (110.2995) above a 100-108 range: price_outside_range, nothing rests.",
        config(range=price_range("100", "108")),
        sol_market(),
        check_032,
    ),
    Case(
        33,
        "price-equals-min",
        "The reference price equal to the minimum price: in range, but no rung is strictly "
        "below it.",
        config(range=price_range("104", "116")),
        sol_market(book={"bids": [["103.999", "5.000"]], "asks": [["104.001", "5.000"]]}),
        check_033,
    ),
    Case(
        34,
        "max-open-orders-cap",
        "Max open orders 3 with six eligible bids: the walk stops at 3, nearest the price first.",
        config(risk={"max_open_orders": 3, "activation_band_bps": None}),
        sol_market(),
        check_034,
    ),
    Case(
        35,
        "venue-order-cap-standard",
        "Max open orders empty and Lighter Standard's 30 open orders per market: the "
        "venue_order_cap warning, rest_cap 30, and the cap binds.",
        config(
            range=price_range("100", "120"),
            ladder={"rungs": 80},
            total_usd="2000",
            risk={"max_open_orders": None, "activation_band_bps": None},
        ),
        sol_market(),
        check_035,
    ),
    Case(
        36,
        "max-position-stops-walk",
        "Max position $100 below the $500 total: max_position_below_total, and the walk stops "
        "before the resting bids would pass $100.",
        config(risk={"max_position_usd": "100"}),
        sol_market(),
        check_036,
    ),
    Case(
        37,
        "no-activation-band",
        "No activation band: every eligible bid below the price rests, rung 0 included.",
        config(risk={"activation_band_bps": None}),
        sol_market(),
        check_037,
    ),
    Case(
        38,
        "large-cushion",
        "A 50 bps post-only cushion: the bid nearest the ask stays waiting.",
        config(risk={"post_only_cushion_bps": "50"}),
        sol_market(),
        check_038,
    ),
    Case(
        39,
        "leverage-too-high",
        "Lighter PRL-PERP allows 5x: leverage 10 is leverage_too_high.",
        market_config(
            PRL_LIGHTER,
            leverage=10,
            range=price_range("1.30", "1.50"),
            ladder={"rungs": 10},
            take_profit_bps="50",
        ),
        market(PRL_LIGHTER, PRL_BOOK, venue_order_cap=30),
        check_039,
    ),
    Case(
        40,
        "leverage-unchecked-binance",
        "Binance publishes no maximum leverage without keys: leverage_unchecked (a warning).",
        market_config(
            BTC_BINANCE,
            leverage=5,
            range=price_range("80000", "86000"),
            ladder={"rungs": 6},
            total_usd="1200",
        ),
        market(BTC_BINANCE, BTC_BINANCE_BOOK),
        check_040,
    ),
    Case(
        41,
        "market-mismatch",
        "An ETH-PERP grid previewed against SOL-PERP's market data: stop with market_mismatch.",
        config(symbol="ETH-PERP"),
        sol_market(),
        all_of(stopped_with("market_mismatch"), check_041),
    ),
    Case(
        42,
        "take-profit-coarse-tick",
        "A 0.5 bps take-profit on a 0.5 tick: each take-profit is the next tick up.",
        market_config(
            YFI_BINANCE,
            range=price_range("4000", "4400"),
            ladder={"rungs": 9},
            take_profit_bps="0.5",
            total_usd="900",
        ),
        market(YFI_BINANCE, YFI_BOOK),
        check_042,
    ),
    Case(
        43,
        "advanced-many-set",
        "Many advanced settings changed, four indicators and adaptation on: 21 set.",
        config(
            ladder={"placement": 20},
            capital={"shape": "curve", "weighting": 30, "concentration": 40},
            signals={
                "when_not_bullish": "ignore",
                "timeframe": "4h",
                "agreement": "all",
                "follow_regime": True,
                "indicators": [
                    {"kind": "ema", "timeframe": "1h", "fast": 21, "slow": 50},
                    {"kind": "rsi", "timeframe": None, "period": 14, "bullish_above": 55},
                    {"kind": "atr", "timeframe": "4h", "period": 14},
                    {"kind": "regime", "timeframe": None, "lookback": 100},
                ],
            },
            adaptation={
                "enabled": True,
                "spacing_from_volatility": 40,
                "spacing_from_regime": 20,
                "capital_from_regime": 60,
                "weighting_from_momentum": 10,
                "take_profit_from_regime": 30,
            },
            total_usd="1000",
            risk={
                "stop_loss_bps": "200",
                "max_position_usd": "1200",
                "max_open_orders": 8,
                "activation_band_bps": "800",
                "post_only_cushion_bps": "2",
                "park_far_exits_bps": "300",
            },
        ),
        sol_market(),
        check_043,
    ),
    Case(
        44,
        "price-below-tick",
        "A minimum price of 0.0005 on a 0.001 tick: the lowest rung rounds to 0, stop with "
        "price_below_tick.",
        config(range=price_range("0.0005", "0.009"), ladder={"rungs": 5}),
        sol_market(),
        all_of(stopped_with("price_below_tick"), check_044),
    ),
    Case(
        45,
        "exact-tick-rung-needs-snap",
        "1 to 15.625 with 4 rungs on a 0.01 tick: rung 2 is exactly 6.25 (exp and ln alone "
        "give 6.2499...98, which would round down to 6.24; SNAP keeps 6.25).",
        market_config(
            SNAP_BINANCE,
            range=price_range("1", "15.625"),
            ladder={"rungs": 4},
            total_usd="400",
        ),
        market(SNAP_BINANCE, {"bids": [["6.30", "100.000"]], "asks": [["6.31", "100.000"]]}),
        check_045,
    ),
    Case(
        46,
        "binance-spot-top-50",
        "Binance SOL/USDT spot with a 50-level book: the exit walk reports book_levels 50.",
        market_config(
            SOL_BINANCE_SPOT,
            range=price_range("100", "120"),
            ladder={"rungs": 20},
            total_usd="2000",
        ),
        market(SOL_BINANCE_SPOT, _deep_book(50, "110.30", "110.31", "0.01", "0.500")),
        check_046,
    ),
    # --- extra cases (beyond the contract's 46): more combinations for the browser's mirror
    Case(
        47,
        "manual-spacing-sigfigs-bidask-schedule",
        "A scheduled dynamic grid on Hyperliquid BTC-PERP with manual 37.25 bps spacing across "
        "10000, Bid-Ask concentrated 70 % and tilted toward the bottom.",
        market_config(
            BTC_HYPERLIQUID,
            leverage=5,
            grid_type="dynamic",
            dynamic={**DEFAULT_DYNAMIC, "mode": "schedule", "schedule_minutes": 60},
            range=price_range("9700", "10350.5"),
            ladder=manual_ladder("37.25"),
            take_profit_bps="12.5",
            total_usd="3000",
            capital={"shape": "bid_ask", "concentration": 70, "weighting": -40},
        ),
        market(
            BTC_HYPERLIQUID,
            {"bids": [["10010", "2.50000"], ["10009", "1.20000"]], "asks": [["10011", "1.90000"]]},
        ),
        check_047,
    ),
    Case(
        48,
        "bin-curve-prl-tilt",
        "A bin ladder on Lighter PRL-PERP (anchor 1.4, 25 bps bins -30 to 10) with a Curve "
        "shape and weighting +60, against PRL's wide spread.",
        bin_config(
            PRL_LIGHTER,
            bins("1.4", 25, -30, 10),
            leverage=3,
            take_profit_bps="40",
            total_usd="2500",
            capital={"shape": "curve", "concentration": 35, "weighting": 60},
        ),
        market(PRL_LIGHTER, PRL_BOOK, venue_order_cap=30),
        no_errors,
    ),
    Case(
        49,
        "spot-dynamic-placement-minus-37",
        "A rebalance-on-exit dynamic grid on LIT/USDC spot inside its range, placement -37, "
        "Curve with weighting -15.",
        market_config(
            LIT_LIGHTER_SPOT,
            grid_type="dynamic",
            dynamic={**DEFAULT_DYNAMIC, "mode": "rebalance_on_exit"},
            range=price_range("3.2", "4.4"),
            ladder={"rungs": 33, "placement": -37},
            take_profit_bps="30",
            total_usd="1500",
            capital={"shape": "curve", "concentration": 15, "weighting": -15},
            risk={"max_open_orders": 12},
        ),
        market(
            LIT_LIGHTER_SPOT,
            {"bids": [["3.6808", "1200.0"], ["3.6805", "900.0"]], "asks": [["3.6812", "800.0"]]},
            venue_order_cap=30,
        ),
        no_errors,
    ),
    Case(
        50,
        "no-book-ticker-mark-only",
        "No book and a ticker with only a mark price: the reference price is the mark.",
        config(),
        sol_market(book=None, ticker={"mid": None, "last": None, "mark": "110.2"}),
        lambda result: expect(result["ref_price"] == "110.2", "ref from the mark"),
    ),
    Case(
        51,
        "large-total-500-rungs-hyperliquid",
        "Hyperliquid BTC-PERP with $10,000,000 over 500 rungs, Bid-Ask, a thin book: large "
        "numbers, book_too_thin and a large exit slippage.",
        market_config(
            BTC_HYPERLIQUID,
            leverage=2,
            range=price_range("60000", "100000"),
            ladder={"rungs": 500, "placement": 15},
            take_profit_bps="7.5",
            total_usd="10000000",
            capital={"shape": "bid_ask", "concentration": 100, "weighting": 25},
            risk={"max_position_usd": "250000.5", "max_open_orders": 40},
        ),
        market(
            BTC_HYPERLIQUID,
            {
                "bids": [["83087", "3.10000"], ["83086", "0.52000"], ["83050", "12.00000"]],
                "asks": [["83088", "2.00000"]],
            },
        ),
        has_code("book_too_thin"),
    ),
    Case(
        52,
        "bin-sigfigs-hyperliquid-subdollar",
        "Bins on a sub-dollar Hyperliquid perp (anchor 0.0123, 50 bps, bins -12 to 12): bin "
        "prices on the 5-significant-figure grid.",
        bin_config(
            PUMP_HYPERLIQUID,
            bins("0.0123", 50, -12, 12),
            take_profit_bps="35",
            total_usd="2500",
        ),
        market(
            PUMP_HYPERLIQUID,
            {
                "bids": [["0.012301", "50000"], ["0.012300", "120000"]],
                "asks": [["0.012305", "40000"]],
            },
        ),
        check_004,
    ),
    # --- review fixes (2026-10-11): exact binary fractions, fees, the min-notional message
    Case(
        53,
        "manual-spacing-binary-fraction-ratio",
        "Manual spacing of 625 bps (ratio 17/16) from 100: rung 5 is exactly "
        "135.408115386962890625, an exact binary fraction that the engine once refused as "
        "'built from a float'.",
        config(range=price_range("100", "200"), ladder=manual_ladder("625")),
        sol_market(),
        check_053,
    ),
    Case(
        54,
        "bin-binary-fraction-step",
        "Bins -5 to 5 anchored at 100 with a 625 bps step: SNAP recovers bin 5's exact "
        "21-digit price 135.408115386962890625, which rounds down to the tick like any other.",
        bin_config(SOL_LIGHTER, bins("100", 625, -5, 5), total_usd="1000"),
        sol_market(),
        check_054,
    ),
    Case(
        55,
        "take-profit-below-fees-premium",
        "Lighter Premium's 0.4 bps maker fee with a 0.8 bps take-profit: the sell's fee is on a "
        "higher price, so a cycle costs 0.800032 bps and loses money: take_profit_below_fees.",
        config(take_profit_bps="0.8"),
        sol_market(venue_order_cap=1000, maker_fee=LIGHTER_PREMIUM_MAKER_FEE),
        check_055,
    ),
    Case(
        56,
        "fees-premium-net-take-profit",
        "Lighter Premium's 0.4 bps maker fee with a 10 bps take-profit: 0.81 bps of fees a "
        "cycle (rounded up) and 9.19 bps kept (rounded down).",
        config(),
        sol_market(venue_order_cap=1000, maker_fee=LIGHTER_PREMIUM_MAKER_FEE),
        check_056,
    ),
    Case(
        57,
        "fees-maker-rebate",
        "A made-up 1 bps maker rebate (a negative fee): the fee stat is negative, rounded up, "
        "and the take-profit after fees is larger than the take-profit itself.",
        config(),
        sol_market(maker_fee="-0.0001"),
        check_057,
    ),
    Case(
        58,
        "min-notional-message-rounds-down",
        "$120 over 12 rungs on SOL-PERP: rung 1 is a $9.9984 order, so the message says "
        "'$9.99' (rounded down), never '$10.00' next to the $10 minimum.",
        config(total_usd="120"),
        sol_market(),
        check_058,
    ),
)


# =========================================================================== building


def _case_vector(case: Case) -> Json:
    try:
        grid = GridConfig.model_validate(case.config)
        context = MarketContext.from_json(case.market)
    except ValueError as exc:  # pydantic's ValidationError is a ValueError
        raise CaseError(f"{case.name}: invalid input: {exc}") from exc
    expected = preview_grid(grid, context).model_dump(mode="json")
    try:
        case.check(expected)
    except CaseError as exc:
        raise CaseError(f"{case.name} no longer pins what it says: {exc}") from None
    return {
        "format": VECTOR_FORMAT,
        "name": case.name,
        "description": case.description,
        "input": {"config": grid.model_dump(mode="json"), "market": case.market},
        "expected": expected,
    }


def _json_text(obj: Json) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=True) + "\n"


def _readme(cases: tuple[Case, ...]) -> str:
    lines = [
        "# Grid golden vectors",
        "",
        "Generated by `engine/scripts/gen_grid_vectors.py` from the engine's grid maths",
        "(`engine/app/grid/maths.py`). **Do not edit by hand**: change a case or the maths, then",
        "regenerate from `engine/` with `.venv/Scripts/python -I scripts/gen_grid_vectors.py`",
        "(Linux/macOS: `.venv/bin/python`).",
        "",
        "The engine tests (`engine/tests/test_grid_vectors.py`) and the web tests",
        "(`web/src/lib/grid/vectors.test.ts`) both run every file and must reproduce `expected`",
        "exactly (Phase 3 contract §8; DECISIONS D-079, D-089).",
        "",
        "| File | What it pins |",
        "|---|---|",
    ]
    lines.extend(f"| `{case.name}.json` | {case.description} |" for case in cases)
    return "\n".join(lines) + "\n"


def _check_cases(cases: tuple[Case, ...]) -> None:
    names = [case.name for case in cases]
    numbers = [case.number for case in cases]
    expect(len(set(names)) == len(names), "case names must be unique")
    expect(len(set(numbers)) == len(numbers), "case numbers must be unique")
    expect(len(cases) >= MIN_CASES, f"at least {MIN_CASES} cases (§8.4)")
    for name in names:
        expect(_FILE_RE.fullmatch(f"{name}.json") is not None, f"bad file name {name}")


def build_vectors() -> dict[str, str]:
    """Every file of shared/grid-vectors/ as it should be now: file name -> text."""
    _check_cases(CASES)
    files: dict[str, str] = {}
    for case in CASES:
        files[f"{case.name}.json"] = _json_text(_case_vector(case))
    # 022 must preview exactly like 001: the dynamic settings never change the preview.
    first = json.loads(files[f"{CASES[0].name}.json"])["expected"]
    dynamic = json.loads(files["022-dynamic-trailing-same-as-static.json"])["expected"]
    expect(first == dynamic, "022 must preview exactly like 001")
    files["README.md"] = _readme(CASES)
    return files


def existing_vectors(directory: Path = VECTORS_DIR) -> dict[str, str]:
    """The generated files currently on disk (NNN-*.json and README.md)."""
    if not directory.is_dir():
        return {}
    found: dict[str, str] = {}
    for path in sorted(directory.iterdir()):
        if path.name == "README.md" or _FILE_RE.fullmatch(path.name):
            found[path.name] = path.read_bytes().decode("utf-8")
    return found


def differences(wanted: Mapping[str, str], found: Mapping[str, str]) -> list[str]:
    """What differs between the files the generator builds and the files on disk."""
    problems = [f"missing: {name}" for name in sorted(set(wanted) - set(found))]
    problems += [f"stale (no case makes it): {name}" for name in sorted(set(found) - set(wanted))]
    problems += [
        f"out of date: {name}"
        for name in sorted(set(wanted) & set(found))
        if wanted[name] != found[name]
    ]
    return problems


def write_vectors(wanted: Mapping[str, str], directory: Path = VECTORS_DIR) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in existing_vectors(directory):
        if name not in wanted:
            (directory / name).unlink()
    for name, text in wanted.items():
        # Bytes, so Windows never writes CRLF line endings.
        (directory / name).write_bytes(text.encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="write nothing; exit 1 if the files are not current"
    )
    args = parser.parse_args(argv)
    wanted = build_vectors()
    if args.check:
        problems = differences(wanted, existing_vectors())
        for problem in problems:
            print(problem)
        if problems:
            print(f"shared/grid-vectors/ is not current: run {Path(__file__).name} to regenerate.")
            return 1
        print(f"OK: {len(wanted) - 1} vectors are current.")
        return 0
    write_vectors(wanted)
    print(f"Wrote {len(wanted) - 1} vectors and README.md to {VECTORS_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
