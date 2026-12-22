"""GridConfig, schema version 1 (app/grid/config.py, Phase 3 contract §6).

Every bound of §6.2 on both sides, the cross-field rules, strict types (no floats, no
``true`` for an integer), unknown keys, the JSON round trip and the "N set" count.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from grid_helpers import (
    BIN_LADDER,
    DEFAULT_DYNAMIC,
    REFERENCE_CONFIG,
    grid_config,
    grid_config_json,
    manual,
    merge,
)
from pydantic import ValidationError

from app.domain.types import looks_float_derived
from app.grid.config import ADVANCED_FIELDS, GridConfig, advanced_set_count

BIN = {
    "grid_type": "bin",
    "range": None,
    "bins": {"anchor_price": "110.3", "bin_step_bps": 10, "lo": -20, "hi": 20},
    "ladder": BIN_LADDER,
}
DYNAMIC = {"grid_type": "dynamic", "dynamic": DEFAULT_DYNAMIC}


def accepts(**changes: Any) -> GridConfig:
    return GridConfig.model_validate(grid_config_json(**changes))


def refuses(**changes: Any) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        GridConfig.model_validate(grid_config_json(**changes))
    return caught.value


def test_the_reference_config_is_valid_and_round_trips_exactly() -> None:
    config = GridConfig.model_validate(REFERENCE_CONFIG)
    assert config.model_dump(mode="json") == REFERENCE_CONFIG
    assert config.range is not None and config.range.max_price == Decimal("117.776")
    # Trailing zeros survive a JSON round trip ("110.30" stays "110.30"): stored strings come
    # back as the operator typed them.
    typed = grid_config_json(range={"min_price": "104.150", "max_price": "110.30"})
    text = json.dumps(GridConfig.model_validate(typed).model_dump(mode="json"))
    assert GridConfig.model_validate(json.loads(text)).model_dump(mode="json") == typed
    assert '"110.30"' in text and '"104.150"' in text


def test_models_are_frozen() -> None:
    config = grid_config()
    with pytest.raises(ValidationError):
        config.leverage = 2  # type: ignore[misc]
    assert isinstance(config.signals.indicators, tuple)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("schema_version", "1"),
        ("schema_version", 1.0),
        ("leverage", 0),
        ("leverage", 101),
        ("leverage", True),
        ("leverage", 5.0),
        ("leverage", "5"),
        ("take_profit_bps", "0"),
        ("take_profit_bps", "0.009"),
        ("take_profit_bps", "5000.01"),
        ("take_profit_bps", "10.505"),
        ("take_profit_bps", 10.5),
        ("total_usd", "0.99"),
        ("total_usd", "10000000.01"),
        ("total_usd", "500.001"),
        ("total_usd", 500.0),
        ("total_usd", "NaN"),
        ("total_usd", "1_000"),
        ("venue", "kraken"),
        ("grid_type", "neutral"),
    ],
)
def test_top_level_bounds_refuse(path: str, value: Any) -> None:
    refuses(**{path: value})


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("leverage", 1),
        ("leverage", 100),
        ("take_profit_bps", "0.01"),
        ("take_profit_bps", "5000"),
        ("take_profit_bps", "10.50"),  # trailing zeros do not count as decimals
        ("total_usd", "1"),
        ("total_usd", "10000000"),
        ("total_usd", "123.45"),
    ],
)
def test_top_level_bounds_accept(path: str, value: Any) -> None:
    accepts(**{path: value})


def test_account_must_be_main() -> None:
    error = refuses(account="grid-sol")
    assert "Only the main account exists until Phase 5." in str(error)


def test_symbol_must_parse_and_match_the_market_type() -> None:
    assert accepts(symbol="sol-perp").symbol == "SOL-PERP"  # canonical spelling
    refuses(symbol="SOL")
    refuses(symbol="XRP-USDC-PERP")  # not an allowlisted USDC perp (D-055)
    refuses(market_type="spot")  # SOL-PERP is a perp
    spot = accepts(symbol="LIT/USDC", market_type="spot")
    assert spot.leverage == 1
    assert "Spot grids use no leverage (1x)." in str(
        refuses(symbol="LIT/USDC", market_type="spot", leverage=2)
    )


@pytest.mark.parametrize(
    ("low", "high", "ok"),
    [
        ("104.15", "117.776", True),
        ("5", "100", True),  # exactly 20 times
        ("5", "100.01", False),  # more than 20 times
        ("110", "110", False),  # min must be below max
        ("111", "110", False),
        ("0.000000000001", "0.00000000002", True),  # 1E-12, the smallest price
        ("0.0000000000009", "0.00000000001", False),
        ("100000000000", "1000000000000", True),  # 1E+12, the largest price
        ("100000000000", "1000000000000.1", False),
        ("1.2345678901234567890", "2", True),  # 20 significant digits
        ("1.23456789012345678901", "2", False),  # 21
        ("104.1500000000000000000000", "117.776", True),  # trailing zeros do not count
        ("0", "1", False),
        ("-1", "1", False),
    ],
)
def test_range_bounds(low: str, high: str, ok: bool) -> None:
    changes = {"range": {"min_price": low, "max_price": high}}
    if ok:
        accepts(**changes)
    else:
        refuses(**changes)


def test_range_messages() -> None:
    assert "The minimum price must be below the maximum price." in str(
        refuses(range={"min_price": "110", "max_price": "100"})
    )
    assert "The maximum price may be at most 20 times the minimum price." in str(
        refuses(range={"min_price": "1", "max_price": "21"})
    )
    refuses(range={"min_price": 104.15, "max_price": "117.776"})  # a float


@pytest.mark.parametrize(
    "price",
    [
        "1.000003814697265625",  # 1 + 2^-18: 19 digits, exactly a binary float
        "7.450580596923828125",  # 1.25^9
        "10.000003814697265625",  # 10 + 2^-18: 20 significant digits, the most allowed
    ],
)
def test_a_typed_price_that_is_an_exact_binary_fraction_is_a_price(price: str) -> None:
    # Regression: the shared DecimalStr refused these as "looks like a float converted to
    # Decimal" although the contract allows 20 significant digits and the browser accepts
    # them. JSON floats are refused before this check, so no float can hide behind it.
    assert looks_float_derived(Decimal(price))  # what the shared check refused
    config = accepts(range={"min_price": price, "max_price": "20"})
    assert config.range is not None and config.range.min_price == Decimal(price)
    assert config.model_dump(mode="json")["range"]["min_price"] == price
    bins = accepts(
        grid_type="bin",
        range=None,
        bins={"anchor_price": price, "bin_step_bps": 10, "lo": 0, "hi": 5},
        ladder={"rungs": None, "spacing": "auto", "spacing_bps": None, "placement": 0},
    )
    assert bins.bins is not None and bins.bins.anchor_price == Decimal(price)


def test_grid_decimals_still_refuse_floats_and_absurd_sizes() -> None:
    # Python floats and float-made Decimals with their long binary tails stay refused: the
    # former before any parsing, the latter by the 20-digit rule (Decimal(104.15) has 49
    # digits) and the 2-decimal rule. Built from floats on purpose.
    refuses(range={"min_price": Decimal(104.15), "max_price": "117.776"})  # noqa: RUF032
    refuses(take_profit_bps=Decimal(0.1))  # noqa: RUF032 - more than 2 decimals
    refuses(total_usd=True)
    refuses(range={"min_price": "1E-61", "max_price": "1"})  # beyond the exponent limit
    refuses(take_profit_bps="1" + "0" * 50)  # more than 50 digits


@pytest.mark.parametrize(
    ("bins", "ok"),
    [
        ({"bin_step_bps": 1}, True),
        ({"bin_step_bps": 1000}, True),
        ({"bin_step_bps": 0}, False),
        ({"bin_step_bps": 1001}, False),
        ({"bin_step_bps": "10"}, False),
        ({"lo": 0, "hi": 1}, True),  # 2 bins
        ({"lo": 0, "hi": 0}, False),  # 1 bin
        ({"lo": -250, "hi": 249}, True),  # 500 bins
        ({"lo": -250, "hi": 250}, False),  # 501 bins
        ({"lo": 5, "hi": 4}, False),
        ({"lo": 99999, "hi": 100000}, True),
        ({"lo": 100000, "hi": 100001}, False),
        ({"lo": -100000, "hi": -99999}, True),
        ({"lo": -100001, "hi": -100000}, False),
        ({"anchor_price": "0.0000000000009"}, False),
        ({"anchor_price": "1.23456789012345678901"}, False),
    ],
)
def test_bins_bounds(bins: dict[str, Any], ok: bool) -> None:
    changes = merge(BIN, {"bins": bins})
    if ok:
        accepts(**changes)
    else:
        refuses(**changes)


@pytest.mark.parametrize(
    ("field", "low", "high", "below", "above"),
    [
        ("trailing_trigger_bps", "0", "5000", "-0.01", "5000.01"),
        ("exit_grace_seconds", 0, 86400, -1, 86401),
        ("schedule_minutes", 5, 10080, 4, 10081),
        ("schedule_min_move_bps", "0", "5000", "-0.01", "5000.01"),
        ("cooldown_seconds", 0, 86400, -1, 86401),
        ("max_rebalances_per_day", 1, 100, 0, 101),
    ],
)
def test_dynamic_bounds(field: str, low: Any, high: Any, below: Any, above: Any) -> None:
    for value in (low, high):
        accepts(**merge(DYNAMIC, {"dynamic": {field: value}}))
    for value in (below, above):
        refuses(**merge(DYNAMIC, {"dynamic": {field: value}}))
    refuses(**merge(DYNAMIC, {"dynamic": {"mode": "random"}}))
    refuses(**merge(DYNAMIC, {"dynamic": {"trailing_trigger_bps": "1.005"}}))


@pytest.mark.parametrize(
    ("ladder", "ok"),
    [
        ({"rungs": 2}, True),
        ({"rungs": 500}, True),
        ({"rungs": 1}, False),
        ({"rungs": 501}, False),
        ({"rungs": 12.0}, False),
        ({"placement": -100}, True),
        ({"placement": 100}, True),
        ({"placement": -101}, False),
        ({"placement": 101}, False),
        ({"spacing": "both"}, False),
        (manual("0.01"), True),
        (manual("5000"), True),
        (manual("0"), False),
        (manual("5000.01"), False),
        (manual("0.005"), False),
        ({**manual("10"), "placement": 5}, False),  # placement is 0 with manual spacing
        ({**manual("10"), "rungs": 12}, False),  # rungs follow from the range
        ({"spacing_bps": "10"}, False),  # auto spacing takes no spacing_bps
        ({"rungs": None}, False),  # auto spacing needs rungs
    ],
)
def test_ladder_rules(ladder: dict[str, Any], ok: bool) -> None:
    if ok:
        accepts(ladder=ladder)
    else:
        refuses(ladder=ladder)


@pytest.mark.parametrize(
    ("capital", "ok"),
    [
        ({"shape": "curve"}, True),
        ({"shape": "bid_ask"}, True),
        ({"shape": "gaussian"}, False),
        ({"weighting": -100}, True),
        ({"weighting": 100}, True),
        ({"weighting": -101}, False),
        ({"weighting": 101}, False),
        ({"concentration": 0}, True),
        ({"concentration": 100}, True),
        ({"concentration": -1}, False),
        ({"concentration": 101}, False),
    ],
)
def test_capital_bounds(capital: dict[str, Any], ok: bool) -> None:
    if ok:
        accepts(capital=capital)
    else:
        refuses(capital=capital)


def ema(fast: int = 21, slow: int = 50, timeframe: str | None = None) -> dict[str, Any]:
    return {"kind": "ema", "timeframe": timeframe, "fast": fast, "slow": slow}


@pytest.mark.parametrize(
    ("indicator", "ok"),
    [
        (ema(), True),
        (ema(2, 3), True),
        (ema(400, 500), True),
        (ema(1, 50), False),
        (ema(401, 500), False),
        (ema(21, 501), False),
        (ema(50, 50), False),  # fast must be shorter than slow
        (ema(timeframe="4h"), True),
        (ema(timeframe="2h"), False),
        ({"kind": "rsi", "timeframe": None, "period": 2, "bullish_above": 1}, True),
        ({"kind": "rsi", "timeframe": None, "period": 100, "bullish_above": 99}, True),
        ({"kind": "rsi", "timeframe": None, "period": 1, "bullish_above": 50}, False),
        ({"kind": "rsi", "timeframe": None, "period": 14, "bullish_above": 100}, False),
        ({"kind": "atr", "timeframe": "1d", "period": 100}, True),
        ({"kind": "atr", "timeframe": None, "period": 101}, False),
        ({"kind": "regime", "timeframe": None, "lookback": 10}, True),
        ({"kind": "regime", "timeframe": None, "lookback": 1000}, True),
        ({"kind": "regime", "timeframe": None, "lookback": 9}, False),
        ({"kind": "regime", "timeframe": None, "lookback": 1001}, False),
        ({"kind": "macd", "timeframe": None}, False),
        ({"kind": "atr", "timeframe": None, "period": 14, "extra": 1}, False),
        ({"kind": "atr", "period": 14}, False),  # every key is always present
    ],
)
def test_indicators(indicator: dict[str, Any], ok: bool) -> None:
    changes = {"signals": {"indicators": [indicator]}}
    if ok:
        accepts(**changes)
    else:
        refuses(**changes)


def test_at_most_eight_indicators_and_strict_signal_fields() -> None:
    accepts(signals={"indicators": [ema()] * 8})
    refuses(signals={"indicators": [ema()] * 9})
    assert "The fast EMA must be shorter than the slow EMA." in str(
        refuses(signals={"indicators": [ema(50, 21)]})
    )
    refuses(signals={"follow_regime": 1})
    refuses(signals={"when_not_bullish": "sell"})
    refuses(signals={"agreement": "two"})
    refuses(signals={"timeframe": "2h"})


@pytest.mark.parametrize(
    "field",
    [
        "spacing_from_volatility",
        "spacing_from_regime",
        "capital_from_regime",
        "weighting_from_momentum",
        "take_profit_from_regime",
    ],
)
def test_adaptation_bounds(field: str) -> None:
    accepts(adaptation={field: 0})
    accepts(adaptation={field: 100})
    refuses(adaptation={field: -1})
    refuses(adaptation={field: 101})
    refuses(adaptation={"enabled": "yes"})


@pytest.mark.parametrize(
    ("field", "low", "high", "below", "above"),
    [
        ("stop_loss_bps", "0.01", "5000", "0", "5000.01"),
        ("max_position_usd", "1", "10000000", "0.99", "10000000.01"),
        ("max_open_orders", 1, 1000, 0, 1001),
        ("activation_band_bps", "0.01", "10000", "0", "10000.01"),
        ("post_only_cushion_bps", "0", "1000", "-0.01", "1000.01"),
        ("park_far_exits_bps", "0.01", "10000", "0", "10000.01"),
    ],
)
def test_risk_bounds(field: str, low: Any, high: Any, below: Any, above: Any) -> None:
    for value in (low, high):
        accepts(risk={field: value})
    for value in (below, above):
        refuses(risk={field: value})
    if field != "post_only_cushion_bps":
        accepts(risk={field: None})  # empty means none / the default
    else:
        refuses(risk={field: None})
    if field != "max_open_orders":
        refuses(risk={field: "1.005"})  # at most 2 decimals


def test_the_parts_must_match_the_grid_type() -> None:
    accepts(**BIN)
    accepts(**DYNAMIC)
    refuses(**merge(BIN, {"range": {"min_price": "100", "max_price": "110"}}))  # range on bin
    refuses(**{**BIN, "bins": None})
    refuses(bins=BIN["bins"])  # bins on a static grid
    refuses(range=None)
    refuses(grid_type="dynamic")  # a dynamic grid needs its settings
    refuses(dynamic=DEFAULT_DYNAMIC)  # only a dynamic grid has them
    refuses(
        **{**BIN, "ladder": {"rungs": 12, "spacing": "auto", "spacing_bps": None, "placement": 0}}
    )
    refuses(**{**BIN, "ladder": manual("10")})
    refuses(**{**BIN, "ladder": {**BIN_LADDER, "placement": 10}})
    assert "This setting does not apply to this grid type." in str(refuses(range=None))


def test_unknown_and_missing_keys_are_refused() -> None:
    with pytest.raises(ValidationError):
        GridConfig.model_validate({**REFERENCE_CONFIG, "notes": "hi"})
    with pytest.raises(ValidationError):
        GridConfig.model_validate(merge(REFERENCE_CONFIG, {"risk": {"stop_bps": "1"}}))
    for key in REFERENCE_CONFIG:
        missing = {k: v for k, v in REFERENCE_CONFIG.items() if k != key}
        with pytest.raises(ValidationError):
            GridConfig.model_validate(missing)
    risk_missing = grid_config_json()
    del risk_missing["risk"]["park_far_exits_bps"]
    with pytest.raises(ValidationError):
        GridConfig.model_validate(risk_missing)


# --------------------------------------------------------------------------- "N set" (§6.4)

DEFAULTS_ONLY = {"risk": {"max_open_orders": None}}

CHANGED: dict[str, dict[str, Any]] = {
    "ladder.spacing": {"ladder": manual("25")},
    "ladder.placement": {"ladder": {"placement": -10}},
    "capital.shape": {"capital": {"shape": "curve"}},
    "capital.weighting": {"capital": {"weighting": 5}},
    "capital.concentration": {"capital": {"concentration": 5}},
    "signals.when_not_bullish": {"signals": {"when_not_bullish": "ignore"}},
    "signals.timeframe": {"signals": {"timeframe": "4h"}},
    "signals.agreement": {"signals": {"agreement": "all"}},
    "signals.follow_regime": {"signals": {"follow_regime": True}},
    "signals.indicators": {"signals": {"indicators": [ema()]}},
    "adaptation.enabled": {"adaptation": {"enabled": True}},
    "adaptation.spacing_from_volatility": {"adaptation": {"spacing_from_volatility": 1}},
    "adaptation.spacing_from_regime": {"adaptation": {"spacing_from_regime": 1}},
    "adaptation.capital_from_regime": {"adaptation": {"capital_from_regime": 1}},
    "adaptation.weighting_from_momentum": {"adaptation": {"weighting_from_momentum": 1}},
    "adaptation.take_profit_from_regime": {"adaptation": {"take_profit_from_regime": 1}},
    "risk.stop_loss_bps": {"risk": {"stop_loss_bps": "100"}},
    "risk.max_position_usd": {"risk": {"max_position_usd": "300"}},
    "risk.max_open_orders": {"risk": {"max_open_orders": 8}},
    "risk.activation_band_bps": {"risk": {"activation_band_bps": None}},
    "risk.post_only_cushion_bps": {"risk": {"post_only_cushion_bps": "2"}},
    "risk.park_far_exits_bps": {"risk": {"park_far_exits_bps": "200"}},
}


def test_advanced_fields_are_the_contracts_list() -> None:
    assert [path for path, _default in ADVANCED_FIELDS] == list(CHANGED)
    assert len(ADVANCED_FIELDS) == 22


def test_advanced_set_count_defaults_and_the_reference() -> None:
    assert advanced_set_count(grid_config(**DEFAULTS_ONLY)) == 0
    assert advanced_set_count(grid_config()) == 1  # §6.1: max open orders 8, like the screenshot


@pytest.mark.parametrize("path", list(CHANGED))
def test_each_advanced_field_counts_once(path: str) -> None:
    config = grid_config(**merge(DEFAULTS_ONLY, CHANGED[path]))
    assert advanced_set_count(config) == 1


def test_advanced_decimals_compare_by_value_and_indicators_count_once() -> None:
    same = grid_config(
        risk={
            "max_open_orders": None,
            "activation_band_bps": "500.0",
            "post_only_cushion_bps": "1.00",
        }
    )
    assert advanced_set_count(same) == 0
    two = grid_config(
        risk={"max_open_orders": None},
        signals={"indicators": [ema(), {"kind": "atr", "timeframe": None, "period": 14}]},
    )
    assert advanced_set_count(two) == 1
    # Manual spacing needs placement 0, so at most 21 of the 22 can differ at once.
    everything = grid_config(**DEFAULTS_ONLY)
    for path, changes in CHANGED.items():
        if path != "ladder.spacing":
            everything = GridConfig.model_validate(
                merge(everything.model_dump(mode="json"), changes)
            )
    assert advanced_set_count(everything) == 21
