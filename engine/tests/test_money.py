"""Money math: rounding, notional and the validate_order gate (spec safety rule 8)."""

from __future__ import annotations

import math
import random
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction

import pytest

from app.core.money import (
    MSG_AMEND_FOREIGN,
    MSG_AMEND_NOT_LIMIT,
    MSG_AMEND_NOTHING,
    MSG_AMEND_SIZE_NOT_DECIMAL,
    MSG_AMEND_STATE,
    MSG_CLIENT_ID_INVALID,
    MSG_OUT_OF_RANGE,
    MSG_POST_ONLY_NOT_BOOL,
    MSG_POST_ONLY_TIF_MISMATCH,
    MSG_REDUCE_ONLY_NOT_BOOL,
    MSG_REDUCE_ONLY_SPOT,
    MSG_TIF_INVALID,
    computed_notional,
    computed_price_step_at,
    is_multiple_of,
    notional,
    price_step_at,
    round_computed_price_to_tick,
    round_computed_size_to_lot,
    round_price_passive,
    round_price_to_tick,
    round_size_to_lot,
    validate_amend,
    validate_order,
)
from app.domain.enums import (
    MarketType,
    OrderState,
    OrderType,
    RoundingMode,
    Side,
    TimeInForce,
    VenueId,
)
from app.domain.models import MarketMeta, Order, OrderRequest
from app.domain.types import (
    decimal_in_range,
    decimal_to_plain_str,
    decimal_within_bounds,
    looks_float_derived,
)

D = Decimal

# --------------------------------------------------------------------------- rounding table

# (price, tick, down, up, nearest, passive buy, passive sell) - contract §8.12
ROUNDING_TABLE = [
    ("110.299", "0.01", "110.29", "110.30", "110.30", "110.29", "110.30"),
    ("3.67825", "0.0001", "3.6782", "3.6783", "3.6783", "3.6782", "3.6783"),
    ("110.25", "0.5", "110.0", "110.5", "110.5", "110.0", "110.5"),
    ("82626.35", "1", "82626", "82627", "82626", "82626", "82627"),
    (
        "0.123456785",
        "0.00000001",
        "0.12345678",
        "0.12345679",
        "0.12345679",
        "0.12345678",
        "0.12345679",
    ),
    ("110.30", "0.01", "110.30", "110.30", "110.30", "110.30", "110.30"),
    # Ticks that are not a power of ten (value AND number of decimals must match).
    ("1.0125", "0.025", "1.000", "1.025", "1.025", "1.000", "1.025"),
    ("12.5", "5", "10", "15", "15", "10", "15"),
    ("12.4", "2.5", "10.0", "12.5", "12.5", "10.0", "12.5"),
    ("1.13", "0.25", "1.00", "1.25", "1.25", "1.00", "1.25"),
]


@pytest.mark.parametrize(("price", "tick", "down", "up", "nearest", "buy", "sell"), ROUNDING_TABLE)
def test_rounding_table(
    price: str, tick: str, down: str, up: str, nearest: str, buy: str, sell: str
) -> None:
    p, t = D(price), D(tick)
    results = {
        "down": round_price_to_tick(p, t, RoundingMode.DOWN),
        "up": round_price_to_tick(p, t, RoundingMode.UP),
        "nearest": round_price_to_tick(p, t, RoundingMode.NEAREST),
        "buy": round_price_passive(p, t, Side.BUY),
        "sell": round_price_passive(p, t, Side.SELL),
    }
    expected = {"down": down, "up": up, "nearest": nearest, "buy": buy, "sell": sell}
    for key, value in results.items():
        # Compare the string form too: the number of decimals must match the tick exactly.
        assert str(value) == expected[key], key
        assert value == D(expected[key]), key


def test_rounding_keeps_tick_decimals_and_no_positive_exponent() -> None:
    assert str(round_price_to_tick(D("110.3"), D("0.01"), RoundingMode.NEAREST)) == "110.30"
    assert str(round_price_to_tick(D("1E+2"), D("0.01"), RoundingMode.DOWN)) == "100.00"
    # A tick larger than 1 gives a whole number (no "1.1E+2").
    assert str(round_price_to_tick(D("117"), D("10"), RoundingMode.DOWN)) == "110"
    assert str(round_price_to_tick(D("117"), D("10"), RoundingMode.UP)) == "120"
    # A tick written with trailing zeros still means one decimal.
    assert str(round_price_to_tick(D("110.27"), D("0.50"), RoundingMode.DOWN)) == "110.0"


def test_tiny_ticks_need_plain_formatting() -> None:
    # Quantizing fixes the decimals, but str() still switches to scientific notation below
    # 1E-6. Venues reject "6.123E-7", so wire strings must use decimal_to_plain_str.
    price = round_price_passive(D("0.000000612345"), D("0.0000000001"), Side.BUY)
    assert price == D("0.0000006123")
    assert str(price) == "6.123E-7"  # the pitfall this test documents
    assert format(price, "f") == "0.0000006123"
    assert decimal_to_plain_str(price) == "0.0000006123"
    size = round_size_to_lot(D("0.00000077"), D("0.00000001"))
    assert str(size) == "7.7E-7"
    assert decimal_to_plain_str(size) == "0.00000077"
    zero = round_size_to_lot(D("0"), D("0.00000001"))
    assert str(zero) == "0E-8"
    assert decimal_to_plain_str(zero) == "0.00000000"


def test_nearest_rounds_exact_half_tick_up() -> None:
    assert round_price_to_tick(D("1.005"), D("0.01"), RoundingMode.NEAREST) == D("1.01")
    assert round_price_to_tick(D("1.0049"), D("0.01"), RoundingMode.NEAREST) == D("1.00")


def test_rounding_mode_accepts_enum_string_values() -> None:
    assert round_price_to_tick(D("1.234"), D("0.01"), "up") == D("1.24")  # type: ignore[arg-type]


def test_passive_rounding_never_crosses() -> None:
    tick = D("0.01")
    for raw in ("99.991", "99.999", "100.005"):
        price = D(raw)
        assert round_price_passive(price, tick, Side.BUY) <= price
        assert round_price_passive(price, tick, Side.SELL) >= price


# --------------------------------------------------------------------------- sizes & notional


@pytest.mark.parametrize(
    ("size", "lot", "expected"),
    [
        ("4.517891", "0.001", "4.517"),
        ("0.0009", "0.001", "0.000"),
        ("12.5", "1", "12"),
        ("0", "0.001", "0.000"),
        ("4.517", "0.001", "4.517"),
        ("0.99999999", "0.1", "0.9"),
    ],
)
def test_round_size_to_lot(size: str, lot: str, expected: str) -> None:
    result = round_size_to_lot(D(size), D(lot))
    assert result == D(expected)
    assert format(result, "f") == expected


def test_round_size_never_rounds_up() -> None:
    assert round_size_to_lot(D("0.0019999"), D("0.001")) == D("0.001")


def test_notional_is_exact() -> None:
    assert notional(D("110.30"), D("4.517")) == D("498.2251")
    assert notional(D("0.00000001"), D("100000000")) == D("1")
    assert notional(D("0.1"), D("0.2")) == D("0.02")


def test_is_multiple_of() -> None:
    assert is_multiple_of(D("110.30"), D("0.01"))
    assert not is_multiple_of(D("110.305"), D("0.01"))
    assert is_multiple_of(D("110.5"), D("0.5"))
    assert not is_multiple_of(D("110.25"), D("0.5"))
    assert is_multiple_of(D("0"), D("0.001"))


# --------------------------------------------------------------------------- error cases


@pytest.mark.parametrize("tick", ["0", "-0.01"])
def test_zero_or_negative_tick_raises(tick: str) -> None:
    with pytest.raises(ValueError):
        round_price_to_tick(D("1"), D(tick), RoundingMode.DOWN)
    with pytest.raises(ValueError):
        round_price_passive(D("1"), D(tick), Side.BUY)
    with pytest.raises(ValueError):
        is_multiple_of(D("1"), D(tick))


@pytest.mark.parametrize("lot", ["0", "-1"])
def test_zero_or_negative_lot_raises(lot: str) -> None:
    with pytest.raises(ValueError):
        round_size_to_lot(D("1"), D(lot))


@pytest.mark.parametrize("price", ["0", "-110.30"])
def test_zero_or_negative_price_raises(price: str) -> None:
    with pytest.raises(ValueError):
        round_price_to_tick(D(price), D("0.01"), RoundingMode.NEAREST)
    with pytest.raises(ValueError):
        round_price_passive(D(price), D("0.01"), Side.SELL)


def test_negative_size_raises() -> None:
    with pytest.raises(ValueError):
        round_size_to_lot(D("-0.001"), D("0.001"))


@pytest.mark.parametrize("bad", [110.3, 110, "110.30", None])
def test_non_decimal_input_raises_type_error(bad: object) -> None:
    with pytest.raises(TypeError):
        round_price_to_tick(bad, D("0.01"), RoundingMode.DOWN)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        round_price_to_tick(D("110.30"), bad, RoundingMode.DOWN)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        round_size_to_lot(bad, D("0.001"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        notional(bad, D("1"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        is_multiple_of(bad, D("1"))  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_nan_and_infinity_raise_value_error(bad: str) -> None:
    with pytest.raises(ValueError):
        round_price_to_tick(D(bad), D("0.01"), RoundingMode.DOWN)
    with pytest.raises(ValueError):
        round_price_to_tick(D("1"), D(bad), RoundingMode.DOWN)
    with pytest.raises(ValueError):
        round_size_to_lot(D(bad), D("0.001"))
    with pytest.raises(ValueError):
        notional(D(bad), D("1"))


def test_invalid_rounding_mode_raises() -> None:
    with pytest.raises(ValueError):
        round_price_to_tick(D("1"), D("0.01"), "sideways")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- validate_order


def make_meta(**overrides: object) -> MarketMeta:
    values: dict[str, object] = {
        "venue": VenueId.LIGHTER,
        "symbol": "SOL-PERP",
        "market_type": MarketType.PERP,
        "base": "SOL",
        "quote": "USDC",
        "tick_size": "0.01",
        "lot_size": "0.001",
        "min_size": "0.01",
        "min_notional": "10",
        "maker_fee": "0.0002",
        "taker_fee": "0.0005",
    }
    values.update(overrides)
    return MarketMeta.model_validate(values)


def make_request(**overrides: object) -> OrderRequest:
    values: dict[str, object] = {
        "client_id": "13",
        "venue": VenueId.LIGHTER,
        "account": "main",
        "symbol": "SOL-PERP",
        "side": Side.BUY,
        "price": "110.30",
        "size": "0.100",
    }
    values.update(overrides)
    return OrderRequest.model_validate(values)


MSG_TICK = "Price 110.305 is not a multiple of the tick size 0.01."


def test_valid_order_has_no_errors() -> None:
    assert validate_order(make_meta(), make_request()) == []
    assert validate_order(make_meta(), make_request(side=Side.SELL, post_only=True)) == []


def test_price_not_on_tick() -> None:
    assert validate_order(make_meta(), make_request(price="110.305")) == [MSG_TICK]


def test_size_not_on_lot() -> None:
    errors = validate_order(make_meta(), make_request(size="0.0015"))
    assert errors == [
        "Size 0.0015 is not a multiple of the lot size 0.001.",
        "Size 0.001 is below the minimum size 0.01.",
        "Order value 0.1103 is below the minimum notional 10.",
    ]


def test_size_below_minimum() -> None:
    errors = validate_order(make_meta(), make_request(size="0.005"))
    assert errors == [
        "Size 0.005 is below the minimum size 0.01.",
        "Order value 0.5515 is below the minimum notional 10.",
    ]


def test_below_min_notional() -> None:
    errors = validate_order(make_meta(), make_request(price="50.00", size="0.100"))
    assert errors == ["Order value 5 is below the minimum notional 10."]


def test_min_notional_uses_passively_rounded_price() -> None:
    meta = make_meta(tick_size="0.01")
    # Exactly at the minimum is allowed: 100.00 x 0.100 = 10.
    assert validate_order(meta, make_request(price="100.00", size="0.100")) == []
    # A buy at 99.999 would be sent as 99.99 (rounded DOWN): 99.99 x 0.100 = 9.999 < 10.
    errors = validate_order(meta, make_request(price="99.999", size="0.100"))
    assert errors == [
        "Price 99.999 is not a multiple of the tick size 0.01.",
        "Order value 9.999 is below the minimum notional 10.",
    ]


def test_market_order_rejected() -> None:
    errors = validate_order(make_meta(), make_request(order_type=OrderType.MARKET))
    assert errors == ["Market orders are not supported; use a limit order (IOC for taker fills)."]


def test_venue_and_symbol_mismatch() -> None:
    errors = validate_order(make_meta(), make_request(venue=VenueId.BINANCE))
    assert errors == [
        "Order is for SOL-PERP on binance but market metadata is for SOL-PERP on lighter."
    ]
    errors = validate_order(make_meta(), make_request(symbol="BTC-PERP"))
    assert errors == [
        "Order is for BTC-PERP on lighter but market metadata is for SOL-PERP on lighter."
    ]


def test_bad_metadata_via_model_construct_fails_closed() -> None:
    good = make_meta()
    bad = MarketMeta.model_construct(**{**dict(good), "tick_size": D("0"), "lot_size": D("-1")})
    errors = validate_order(bad, make_request())
    assert errors == [
        "Market metadata is invalid: tick size must be greater than 0.",
        "Market metadata is invalid: lot size must be greater than 0.",
    ]


def test_metadata_with_nan_or_missing_values_fails_closed() -> None:
    good = make_meta()
    bad = MarketMeta.model_construct(
        **{**dict(good), "tick_size": D("NaN"), "min_size": None, "min_notional": D("-5")}
    )
    errors = validate_order(bad, make_request())
    assert "Market metadata is invalid: tick size must be greater than 0." in errors
    assert "Market metadata is invalid: minimum size must be 0 or greater." in errors
    assert "Market metadata is invalid: minimum notional must be 0 or greater." in errors


def test_zero_price_and_size_skip_dependent_checks() -> None:
    good = make_request()
    bad = OrderRequest.model_construct(**{**dict(good), "price": D("0"), "size": D("0")})
    assert validate_order(make_meta(), bad) == [
        "Price must be greater than 0.",
        "Size must be greater than 0.",
    ]


def test_negative_price_skips_tick_and_notional_but_checks_size() -> None:
    good = make_request()
    bad = OrderRequest.model_construct(**{**dict(good), "price": D("-1"), "size": D("0.0015")})
    assert validate_order(make_meta(), bad) == [
        "Price must be greater than 0.",
        "Size 0.0015 is not a multiple of the lot size 0.001.",
        "Size 0.001 is below the minimum size 0.01.",
    ]


def test_non_decimal_price_fails_closed() -> None:
    good = make_request()
    bad = OrderRequest.model_construct(**{**dict(good), "price": 110.3, "size": None})
    assert validate_order(make_meta(), bad) == [
        "Price must be greater than 0.",
        "Size must be greater than 0.",
    ]


def test_combined_errors_are_all_reported_in_order() -> None:
    meta = make_meta()
    request = make_request(
        venue=VenueId.OKX, order_type=OrderType.MARKET, price="110.305", size="0.0015"
    )
    assert validate_order(meta, request) == [
        "Order is for SOL-PERP on okx but market metadata is for SOL-PERP on lighter.",
        "Market orders are not supported; use a limit order (IOC for taker fills).",
        MSG_TICK,
        "Size 0.0015 is not a multiple of the lot size 0.001.",
        "Size 0.001 is below the minimum size 0.01.",
        "Order value 0.1103 is below the minimum notional 10.",
    ]


def test_bad_side_or_order_type_via_model_construct_fails_closed() -> None:
    good = make_request()
    bad = OrderRequest.model_construct(**{**dict(good), "side": "long", "order_type": "stop"})
    errors = validate_order(make_meta(), bad)
    assert "Order type stop is not supported; use a limit order." in errors
    assert "Side must be buy or sell." in errors


@pytest.mark.parametrize(
    "client_id",
    [None, 5, "0", "abc", "01", str(2**48), "1\n", "١٢"],
    ids=repr,
)
def test_bad_client_id_via_model_construct_fails_closed(client_id: object) -> None:
    # Check 11 (D-041): every order sent needs a reversible client ID, the key that finds an
    # unknown-outcome order again (D-034). Lighter's "0" means "placed in the UI".
    good = make_request()
    bad = OrderRequest.model_construct(**{**dict(good), "client_id": client_id})
    assert validate_order(make_meta(), bad) == [MSG_CLIENT_ID_INVALID]


def test_missing_client_id_via_model_construct_fails_closed() -> None:
    values = dict(make_request())
    del values["client_id"]
    bad = OrderRequest.model_construct(**values)
    assert validate_order(make_meta(), bad) == [MSG_CLIENT_ID_INVALID]


def test_client_id_message_and_valid_ids() -> None:
    assert MSG_CLIENT_ID_INVALID == (
        "Client ID must be a whole number from 1 to 281474976710655 (D-041)."
    )
    for client_id in ("1", "281474976710655"):
        good = OrderRequest.model_construct(**{**dict(make_request()), "client_id": client_id})
        assert validate_order(make_meta(), good) == []


def test_post_only_ioc_request_is_valid_shape() -> None:
    # Sanity check that TIF variants do not affect the money checks.
    request = make_request(time_in_force=TimeInForce.IOC)
    assert validate_order(make_meta(), request) == []


# --------------------------------------------------------------------------- post-only (D-015)
# OrderRequest itself refuses a post_only / time_in_force mismatch; model_construct skips that,
# so the gate re-checks it (check 3b). An adapter reading time_in_force would otherwise send a
# plain GTC order that can cross the book and fill as a taker.


@pytest.mark.parametrize(
    ("post_only", "tif"),
    [
        (True, TimeInForce.GTC),
        (True, TimeInForce.IOC),
        (False, TimeInForce.POST_ONLY),
    ],
)
def test_post_only_and_tif_disagreeing_via_model_construct_fails_closed(
    post_only: bool, tif: TimeInForce
) -> None:
    good = make_request()
    bad = OrderRequest.model_construct(
        **{**dict(good), "post_only": post_only, "time_in_force": tif}
    )
    assert validate_order(make_meta(), bad) == [MSG_POST_ONLY_TIF_MISMATCH]


@pytest.mark.parametrize("bad_tif", ["junk", None, "gtc"])
def test_time_in_force_that_is_not_the_enum_fails_closed(bad_tif: object) -> None:
    # Even the text "gtc": the gate accepts only the real enum, never a look-alike.
    good = make_request()
    bad = OrderRequest.model_construct(**{**dict(good), "time_in_force": bad_tif})
    assert validate_order(make_meta(), bad) == [MSG_TIF_INVALID]


@pytest.mark.parametrize("bad", [None, "true", 1])
def test_post_only_that_is_not_a_bool_fails_closed(bad: object) -> None:
    good = make_request()
    request = OrderRequest.model_construct(**{**dict(good), "post_only": bad})
    assert validate_order(make_meta(), request) == [MSG_POST_ONLY_NOT_BOOL]


def test_valid_post_only_requests_pass_the_re_check() -> None:
    assert validate_order(make_meta(), make_request(post_only=True)) == []
    constructed = OrderRequest.model_construct(**dict(make_request(post_only=True)))
    assert validate_order(make_meta(), constructed) == []


# --------------------------------------------------------------------------- reduce-only (D-033)
# Reduce-only exists on perps only. On spot an adapter would have to drop the flag, turning a
# "close" into a plain order that GROWS the position, so the gate refuses it (check 10).

SPOT = {"symbol": "SOL/USDC", "market_type": MarketType.SPOT, "base": "SOL", "quote": "USDC"}


def spot_meta(**overrides: object) -> MarketMeta:
    return make_meta(**{**SPOT, **overrides})


def test_reduce_only_is_allowed_on_perps() -> None:
    request = make_request(side=Side.SELL, reduce_only=True)
    assert validate_order(make_meta(), request) == []


def test_reduce_only_is_refused_on_spot() -> None:
    spot_request = make_request(symbol="SOL/USDC", side=Side.SELL, reduce_only=True)
    assert validate_order(spot_meta(), spot_request) == [MSG_REDUCE_ONLY_SPOT]
    # The same spot order without the flag is fine.
    plain = make_request(symbol="SOL/USDC", side=Side.SELL)
    assert validate_order(spot_meta(), plain) == []


def test_reduce_only_minimums_still_apply_and_spot_error_comes_last() -> None:
    # Checks 8 and 9 apply to reduce-only orders too (D-033), and check 10 is reported last.
    request = make_request(symbol="SOL/USDC", size="0.005", reduce_only=True)
    assert validate_order(spot_meta(), request) == [
        "Size 0.005 is below the minimum size 0.01.",
        "Order value 0.5515 is below the minimum notional 10.",
        MSG_REDUCE_ONLY_SPOT,
    ]
    perp = make_request(size="0.005", reduce_only=True)
    assert validate_order(make_meta(), perp) == [
        "Size 0.005 is below the minimum size 0.01.",
        "Order value 0.5515 is below the minimum notional 10.",
    ]


def test_reduce_only_fails_closed_when_metadata_and_symbol_disagree() -> None:
    # model_construct skips MarketMeta's own symbol/market_type check, so the gate trusts
    # neither alone: a perp symbol with spot metadata (or no market type) is not a perp.
    request = make_request(reduce_only=True)
    spot_typed = MarketMeta.model_construct(**{**dict(make_meta()), "market_type": "spot"})
    assert validate_order(spot_typed, request) == [MSG_REDUCE_ONLY_SPOT]
    untyped = MarketMeta.model_construct(**{**dict(make_meta()), "market_type": None})
    assert validate_order(untyped, request) == [MSG_REDUCE_ONLY_SPOT]
    # Perp metadata, but the order itself names a spot market (also a mismatch, check 1).
    perp_typed = MarketMeta.model_construct(**{**dict(spot_meta()), "market_type": "perp"})
    spot_request = make_request(symbol="SOL/USDC", reduce_only=True)
    assert MSG_REDUCE_ONLY_SPOT in validate_order(perp_typed, spot_request)


@pytest.mark.parametrize("bad", [None, "true", 1])
def test_reduce_only_that_is_not_a_bool_fails_closed(bad: object) -> None:
    good = make_request()
    request = OrderRequest.model_construct(**{**dict(good), "reduce_only": bad})
    assert validate_order(make_meta(), request) == [MSG_REDUCE_ONLY_NOT_BOOL]


# --------------------------------------------------------------------------- validate_amend
# An amend re-places a live order at a new price and/or size, so it passes the same gate.


def make_order(**overrides: object) -> Order:
    """A post-only buy of 0.100 SOL-PERP at 110.30, partly filled (0.040)."""
    values: dict[str, object] = {
        "client_id": "13",
        "venue": VenueId.LIGHTER,
        "account": "main",
        "symbol": "SOL-PERP",
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "time_in_force": TimeInForce.POST_ONLY,
        "price": "110.30",
        "size": "0.100",
        "filled_size": "0.040",
        "state": OrderState.PARTIALLY_FILLED,
        "post_only": True,
        "reduce_only": False,
        "venue_order_id": "777",
        "created_at": "2026-10-09T12:00:00.000Z",
        "updated_at": "2026-10-09T12:00:00.000Z",
    }
    values.update(overrides)
    return Order.model_validate(values)


def test_valid_amends_have_no_errors() -> None:
    order = make_order()
    assert validate_amend(make_meta(), order, D("110.20"), None) == []
    assert validate_amend(make_meta(), order, None, D("0.150")) == []
    assert validate_amend(make_meta(), order, D("110.20"), D("0.150")) == []
    resting = make_order(filled_size="0", state=OrderState.RESTING)
    assert validate_amend(make_meta(), resting, None, D("0.100")) == []


def test_amend_to_an_off_tick_price_is_refused() -> None:
    assert validate_amend(make_meta(), make_order(), D("110.305"), None) == [MSG_TICK]


def test_amend_below_min_notional_is_refused() -> None:
    errors = validate_amend(make_meta(), make_order(), D("50.00"), None)
    assert errors == ["Order value 5 is below the minimum notional 10."]


def test_amend_size_off_lot_and_below_minimum_is_refused() -> None:
    order = make_order(filled_size="0", state=OrderState.RESTING)
    assert validate_amend(make_meta(), order, None, D("0.0015")) == [
        "Size 0.0015 is not a multiple of the lot size 0.001.",
        "Size 0.001 is below the minimum size 0.01.",
        "Order value 0.1103 is below the minimum notional 10.",
    ]


@pytest.mark.parametrize(("new_size", "shown"), [("0.040", "0.04"), ("0.030", "0.03")])
def test_amend_size_not_above_the_filled_size_is_refused(new_size: str, shown: str) -> None:
    errors = validate_amend(make_meta(), make_order(), None, D(new_size))
    assert errors == [f"The new size {shown} must be greater than the 0.04 already filled."]


@pytest.mark.parametrize("bad", [D("0"), D("-1"), 0.15, D("NaN")])
def test_amend_size_that_is_not_a_positive_decimal_is_refused(bad: object) -> None:
    errors = validate_amend(make_meta(), make_order(), None, bad)  # type: ignore[arg-type]
    assert errors == [MSG_AMEND_SIZE_NOT_DECIMAL]


def test_amend_of_a_foreign_order_is_refused() -> None:
    foreign = make_order(client_id=None)
    assert validate_amend(make_meta(), foreign, D("110.20"), None) == [MSG_AMEND_FOREIGN]


def test_amend_with_nothing_to_change_is_refused() -> None:
    assert validate_amend(make_meta(), make_order(), None, None) == [MSG_AMEND_NOTHING]


@pytest.mark.parametrize(
    ("state", "filled"),
    [
        (OrderState.PENDING, "0"),  # outcome still unknown (D-034)
        (OrderState.FILLED, "0.100"),
        (OrderState.CANCELLED, "0.040"),
        (OrderState.REJECTED, "0"),
    ],
)
def test_amend_of_an_order_that_is_not_live_is_refused(state: OrderState, filled: str) -> None:
    order = make_order(state=state, filled_size=filled)
    assert validate_amend(make_meta(), order, D("110.20"), None) == [MSG_AMEND_STATE]


def test_amend_of_a_market_order_is_refused() -> None:
    market = make_order(
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.IOC,
        post_only=False,
        price=None,
        filled_size="0",
        state=OrderState.RESTING,
    )
    assert validate_amend(make_meta(), market, None, D("0.100")) == [MSG_AMEND_NOT_LIMIT]


@pytest.mark.parametrize(
    "bad_price",
    [110.2, D("-1")],
    ids=["float", "negative"],
)
def test_amend_to_a_float_or_bad_price_fails_closed(bad_price: object) -> None:
    errors = validate_amend(make_meta(), make_order(), bad_price, None)  # type: ignore[arg-type]
    assert errors == ["The amended order is not valid (price)."]


def test_amend_to_a_float_derived_price_is_refused_by_the_tick_check() -> None:
    # D-105: the trading models no longer carry the float fingerprint, so a Decimal built from a
    # float is refused by the gate's tick check (6) instead, which names the real problem.
    errors = validate_amend(make_meta(), make_order(), D(110.2), None)  # on purpose
    assert errors == [
        "Price 110.2000000000000028421709430404007434844970703125 is not a multiple of the "
        "tick size 0.01."
    ]


def test_amend_of_a_contradictory_model_construct_order_fails_closed() -> None:
    # post_only=True with GTC: the amended request cannot be built, so the amend is refused
    # instead of being checked against the wrong rules.
    bad = Order.model_construct(**{**dict(make_order()), "time_in_force": TimeInForce.GTC})
    assert validate_amend(make_meta(), bad, D("110.20"), None) == [
        "The amended order is not valid (order)."
    ]
    # Missing fields entirely: still a list of errors, never an exception.
    unreadable = Order.model_construct(
        client_id="13", order_type=OrderType.LIMIT, state=OrderState.RESTING
    )
    errors = validate_amend(make_meta(), unreadable, D("110.20"), None)
    assert errors == ["The amended order is not valid (unreadable order)."]


def test_amend_keeps_the_reduce_only_rule() -> None:
    spot_order = make_order(symbol="SOL/USDC", side=Side.SELL, reduce_only=True)
    assert validate_amend(spot_meta(), spot_order, None, D("0.150")) == [MSG_REDUCE_ONLY_SPOT]


def test_amend_against_metadata_for_another_market_is_refused() -> None:
    other = make_meta(symbol="BTC-PERP", base="BTC")
    assert validate_amend(other, make_order(), D("110.20"), None) == [
        "Order is for SOL-PERP on lighter but market metadata is for BTC-PERP on lighter."
    ]


# --------------------------------------------------------------------------- boundaries


def test_size_equal_to_min_size_is_valid() -> None:
    # Catches a "<" -> "<=" slip in the minimum-size check.
    assert validate_order(make_meta(), make_request(price="1000.00", size="0.010")) == []


def test_min_notional_sell_rounds_up() -> None:
    # A sell is sent rounded UP (100.00), so 100.00 x 0.100 = 10 meets the minimum...
    errors = validate_order(make_meta(), make_request(side=Side.SELL, price="99.991", size="0.100"))
    assert errors == ["Price 99.991 is not a multiple of the tick size 0.01."]
    # ...while an on-tick 99.99 x 0.100 = 9.999 does not.
    errors = validate_order(make_meta(), make_request(side=Side.SELL, price="99.99", size="0.100"))
    assert errors == ["Order value 9.999 is below the minimum notional 10."]


def test_negative_zero_size_rounds_to_zero() -> None:
    # The sign of zero survives Decimal math; the JSON serializer prints it as "0".
    assert round_size_to_lot(D("-0"), D("0.001")) == 0


# --------------------------------------------------------------------------- property checks

PROPERTY_TICKS = ["0.01", "0.0001", "0.5", "1", "0.00000001", "10", "0.25", "0.025", "2.5"]
PROPERTY_TICKS += ["5", "0.05", "50"]


def _decimals_of(step: Decimal) -> int:
    """The exponent every rounded result must have: tick 0.025 -> -3, tick 50 -> 0."""
    return min(0, int(step.normalize().as_tuple().exponent))


def test_price_rounding_properties() -> None:
    rng = random.Random(12345)  # seeded: the same "random" cases on every run
    for _ in range(2000):
        tick = D(rng.choice(PROPERTY_TICKS))
        price = D(rng.randint(1, 10**9)).scaleb(rng.randint(-10, 8))
        down = round_price_to_tick(price, tick, RoundingMode.DOWN)
        up = round_price_to_tick(price, tick, RoundingMode.UP)
        nearest = round_price_to_tick(price, tick, RoundingMode.NEAREST)
        buy = round_price_passive(price, tick, Side.BUY)
        sell = round_price_passive(price, tick, Side.SELL)
        case = f"price={price} tick={tick}"
        for result in (down, up, nearest, buy, sell):
            assert is_multiple_of(result, tick), case
            # Same number of decimals as the tick, so no "1.1E+2" and no lost trailing zero.
            assert result.as_tuple().exponent == _decimals_of(tick), case
        assert down <= price <= up, case
        assert price - down < tick, case
        assert up - price < tick, case
        assert abs(nearest - price) <= tick / 2, case
        assert buy == down, case
        assert sell == up, case


def test_size_rounding_properties() -> None:
    rng = random.Random(54321)
    for _ in range(2000):
        lot = D(rng.choice(PROPERTY_TICKS))
        size = D(rng.randint(0, 10**9)).scaleb(rng.randint(-10, 6))
        rounded = round_size_to_lot(size, lot)
        case = f"size={size} lot={lot}"
        assert is_multiple_of(rounded, lot), case
        assert rounded <= size, case
        assert size - rounded < lot, case
        assert rounded.as_tuple().exponent == _decimals_of(lot), case


# --------------------------------------------------------------------------- out-of-range inputs


def test_validate_order_reports_out_of_range_instead_of_raising() -> None:
    good = make_request()
    huge_price = OrderRequest.model_construct(**{**dict(good), "price": D("1E+60")})
    assert validate_order(make_meta(), huge_price) == [MSG_OUT_OF_RANGE]
    huge_size = OrderRequest.model_construct(**{**dict(good), "size": D("1E+60")})
    assert validate_order(make_meta(), huge_size) == [MSG_OUT_OF_RANGE]
    # Each value is in range, but price / tick needs 61 digits: the division cannot be exact.
    errors = validate_order(make_meta(tick_size="1E-30"), make_request(price="1E+30"))
    assert errors == [MSG_OUT_OF_RANGE]


def test_notional_raises_instead_of_rounding() -> None:
    big = D("1.2345678901234567890123456789012")  # 32 digits; the exact product needs 64
    with pytest.raises(Inexact):
        notional(big, big)


@pytest.mark.parametrize("bad", [D("1" * 51), D("1E+31"), D("1E-61")])
def test_out_of_range_inputs_raise_value_error(bad: Decimal) -> None:
    with pytest.raises(ValueError, match="out of range"):
        round_size_to_lot(bad, D("0.1"))
    with pytest.raises(ValueError, match="out of range"):
        round_price_to_tick(D("1"), bad, RoundingMode.DOWN)


# Built from floats on purpose (never do this in app code): Decimal(110.3) is the float's
# exact value 110.29999..., which rounds DOWN to 110.29 on a 0.01 tick, one tick off.
FLOAT_DERIVED = [D(0.3), D(0.1), D(110.3), D(110.7), D(82626.35)]


@pytest.mark.parametrize("bad", FLOAT_DERIVED, ids=str)
def test_float_derived_inputs_raise_value_error(bad: Decimal) -> None:
    with pytest.raises(ValueError, match="looks like a float"):
        round_size_to_lot(bad, D("0.1"))
    with pytest.raises(ValueError, match="looks like a float"):
        round_price_to_tick(D("1"), bad, RoundingMode.DOWN)
    with pytest.raises(ValueError, match="looks like a float"):
        round_price_passive(bad, D("0.01"), Side.BUY)
    with pytest.raises(ValueError, match="looks like a float"):
        notional(bad, D("1"))


def test_validate_order_refuses_a_float_derived_price_with_the_tick_check() -> None:
    # D-105: the gate computes with exact helpers (no fingerprint); a float-made price is never
    # on the tick, so check 6 refuses it and says why.
    good = make_request()
    bad = OrderRequest.model_construct(**{**dict(good), "price": D(110.3)})
    assert validate_order(make_meta(), bad) == [
        "Price 110.2999999999999971578290569595992565155029296875 is not a multiple of the "
        "tick size 0.01."
    ]
    # The model itself now builds (ExactDecimalStr has no fingerprint), and the gate refuses.
    built = OrderRequest.model_validate({**dict(good), "price": D(110.3)})
    assert validate_order(make_meta(), built) == validate_order(make_meta(), bad)


# --------------------------------------------------------------------------- computed prices
# The grid maths rounds prices it computed itself. Exact Decimal results can match the float
# fingerprint: 100 x (17/16)^5 = 135.408115386962890625 has 21 digits and is exactly a binary
# float, although no float was ever involved. The "computed" helpers skip only that check.

BINARY_FRACTION = D("135.408115386962890625")


def test_computed_prices_skip_only_the_float_fingerprint() -> None:
    assert looks_float_derived(BINARY_FRACTION)
    with pytest.raises(ValueError, match="looks like a float"):
        round_price_to_tick(BINARY_FRACTION, D("0.001"), RoundingMode.DOWN)
    with pytest.raises(ValueError, match="looks like a float"):
        price_step_at(BINARY_FRACTION, D("0.001"))
    down = round_computed_price_to_tick(BINARY_FRACTION, D("0.001"), RoundingMode.DOWN)
    up = round_computed_price_to_tick(BINARY_FRACTION, D("0.001"), RoundingMode.UP)
    assert (down, up) == (D("135.408"), D("135.409"))
    # Hyperliquid-style significant figures work the same way: 5 figures at 135 is 0.01.
    assert computed_price_step_at(BINARY_FRACTION, D("0.000001"), 5) == D("0.01")
    assert round_computed_price_to_tick(
        BINARY_FRACTION, D("0.000001"), RoundingMode.NEAREST, max_sig_figs=5
    ) == D("135.41")
    # The tick still comes from outside (venue metadata): it keeps the fingerprint check.
    with pytest.raises(ValueError, match="looks like a float"):
        round_computed_price_to_tick(D("1"), D(0.1), RoundingMode.DOWN)


@pytest.mark.parametrize("price", ["110.30", "0.00000001", "9999.97", "10000.4", "1E+30", "0.5"])
@pytest.mark.parametrize(
    ("tick", "sig_figs"), [("0.01", None), ("0.1", 5), ("0.000001", 5), ("0.5", None)]
)
def test_computed_rounding_is_the_gates_rounding(
    price: str, tick: str, sig_figs: int | None
) -> None:
    for mode in RoundingMode:
        assert round_computed_price_to_tick(
            D(price), D(tick), mode, max_sig_figs=sig_figs
        ) == round_price_to_tick(D(price), D(tick), mode, max_sig_figs=sig_figs)
    assert computed_price_step_at(D(price), D(tick), sig_figs) == price_step_at(
        D(price), D(tick), sig_figs
    )


@pytest.mark.parametrize("bad", [110.3, 110, "110.30", None])
def test_computed_rounding_still_refuses_non_decimals(bad: object) -> None:
    with pytest.raises(TypeError):
        round_computed_price_to_tick(bad, D("0.01"), RoundingMode.DOWN)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        computed_price_step_at(bad, D("0.01"))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad", ["NaN", "Infinity", "1E+31", "1E-61", "1." + "1" * 50, "0", "-1"], ids=str
)
def test_computed_rounding_still_refuses_nan_zero_and_out_of_range(bad: str) -> None:
    with pytest.raises(ValueError):
        round_computed_price_to_tick(D(bad), D("0.01"), RoundingMode.DOWN)
    with pytest.raises(ValueError):
        computed_price_step_at(D(bad), D("0.01"), 5)


def test_decimal_within_bounds_has_no_float_fingerprint() -> None:
    float_made = D(110.3)  # on purpose: the fingerprint's own example
    assert decimal_within_bounds(float_made) and not decimal_in_range(float_made)
    assert decimal_within_bounds(BINARY_FRACTION) and not decimal_in_range(BINARY_FRACTION)
    for good in ["1E+30", "0E+30", "1E-60", "1." + "1" * 49, "-5"]:
        assert decimal_within_bounds(D(good)) and decimal_in_range(D(good)), good
    for bad in ["1E+31", "0E+31", "1E-61", "1." + "1" * 50, "NaN", "Infinity"]:
        assert not decimal_within_bounds(D(bad)) and not decimal_in_range(D(bad)), bad


# --------------------------------------------------------------------------- exact rounding
# Rounding must be exact even for inputs that use all 50 digits: a rounded quotient such as
# 199.99...9 -> 200 would otherwise push a bid ABOVE its price (or a size above the request).


def test_rounding_is_exact_for_50_digit_inputs() -> None:
    with localcontext() as ctx:
        ctx.prec = 50
        price = D(100) / 3 * 3  # 99.999...9: what the module's own precision produces
    assert len(price.as_tuple().digits) == 50
    assert price < 100
    # The regression row of ARCHITECTURE §8.12 (the old formula gave 100.0 for down and buy).
    half = D("0.5")
    assert str(round_price_to_tick(price, half, RoundingMode.DOWN)) == "99.5"
    assert str(round_price_to_tick(price, half, RoundingMode.UP)) == "100.0"
    assert str(round_price_to_tick(price, half, RoundingMode.NEAREST)) == "100.0"
    assert str(round_price_passive(price, half, Side.BUY)) == "99.5"
    assert str(round_price_passive(price, half, Side.SELL)) == "100.0"
    assert str(round_size_to_lot(price, half)) == "99.5"
    for tick in ("0.25", "0.05", "0.3", "0.01"):
        assert round_price_to_tick(price, D(tick), RoundingMode.DOWN) < price, tick
    # A size is never rounded up to more than was asked for.
    nines = D("0." + "9" * 50)
    assert round_size_to_lot(nines, D("0.5")) == D("0.5")
    # NEAREST just below a half step rounds down...
    just_below_half = D("0.74" + "9" * 48)
    assert round_price_to_tick(just_below_half, D("0.5"), RoundingMode.NEAREST) == D("0.5")
    # ...also where doubling the remainder needs a 51st digit.
    assert round_price_to_tick(just_below_half, D("1.5"), RoundingMode.NEAREST) == 0
    # UP never ends below the input.
    above = D("430.825" + "0" * 43 + "1")
    assert len(above.as_tuple().digits) == 50
    assert round_price_to_tick(above, D("0.025"), RoundingMode.UP) == D("430.850")


def test_rounding_that_would_need_too_many_digits_raises() -> None:
    # The whole number of steps needs 61 digits: raise instead of rounding it.
    with pytest.raises(ArithmeticError):
        round_price_to_tick(D("1E+30"), D("1E-30"), RoundingMode.DOWN)


def _reference(value: Decimal, step: Decimal, mode: RoundingMode) -> Fraction:
    """The exact answer, computed with fractions (no precision limit at all)."""
    steps = Fraction(value) / Fraction(step)
    if mode == RoundingMode.DOWN:
        whole = math.floor(steps)
    elif mode == RoundingMode.UP:
        whole = math.ceil(steps)
    else:
        whole = math.floor(steps + Fraction(1, 2))  # an exact half rounds up
    return whole * Fraction(step)


REFERENCE_STEPS = ["0.5", "0.25", "0.05", "0.025", "2.5", "7", "0.3", "1.5", "0.01", "0.0001"]


def test_rounding_matches_an_exact_reference_near_step_boundaries() -> None:
    rng = random.Random(97531)  # seeded: the same cases on every run
    checked = 0
    for _ in range(3000):
        step = D(rng.choice(REFERENCE_STEPS))
        with localcontext() as ctx:
            ctx.prec = 120  # build the input exactly
            boundary = step * rng.randint(1, 10**6)
            if rng.random() < 0.5:
                boundary += step / 2  # a half step: the NEAREST edge
            # Nudge by a few units of the 50th significant digit, either way.
            nudge = D(rng.randint(1, 9)).scaleb(boundary.adjusted() - 49)
            value = boundary + nudge if rng.random() < 0.5 else boundary - nudge
        if value <= 0 or len(value.as_tuple().digits) > 50:
            continue
        checked += 1
        case = f"value={value} step={step}"
        for mode in RoundingMode:
            result = round_price_to_tick(value, step, mode)
            assert Fraction(result) == _reference(value, step, mode), (case, mode)
        assert round_price_passive(value, step, Side.BUY) <= value, case
        assert round_price_passive(value, step, Side.SELL) >= value, case
        size = round_size_to_lot(value, step)
        assert size <= value, case
        assert Fraction(size) == _reference(value, step, RoundingMode.DOWN), case
    assert checked > 2500  # nearly every generated case was usable


# --------------------------------------------------------------------------- significant figures
# Hyperliquid: at most 5 significant figures AND at most MAX_DECIMALS - szDecimals decimals
# (MAX_DECIMALS 6 for perps, 8 for spot); integer prices are always allowed. The decimals
# limit is the tick, e.g. szDecimals 0 on a perp -> tick 0.000001.

HL_PERP_TICK = "0.000001"


def hl_meta(tick: str = HL_PERP_TICK, sig_figs: int | None = 5, **overrides: object) -> MarketMeta:
    values: dict[str, object] = {
        "venue": VenueId.HYPERLIQUID,
        "symbol": "BTC-PERP",
        "base": "BTC",
        "tick_size": tick,
        "lot_size": "1",
        "min_size": "0",
        "min_notional": "0",
        "max_price_sig_figs": sig_figs,
    }
    values.update(overrides)
    return make_meta(**values)


def hl_request(price: str, **overrides: object) -> OrderRequest:
    values: dict[str, object] = {
        "venue": VenueId.HYPERLIQUID,
        "symbol": "BTC-PERP",
        "price": price,
        "size": "1",
    }
    values.update(overrides)
    return make_request(**values)


@pytest.mark.parametrize(
    "price",
    ["1234.5", "0.001234", "123456", "9.9999", "10.000", "99999", "100000", "100001"],
)
def test_sig_figs_valid_prices(price: str) -> None:
    assert validate_order(hl_meta(), hl_request(price)) == []


@pytest.mark.parametrize("price", ["1234.56", "12345.6", "10.0001", "100000.5"])
def test_sig_figs_too_many(price: str) -> None:
    assert validate_order(hl_meta(), hl_request(price)) == [
        f"Price {price} has more than 5 significant figures."
    ]


def test_sig_figs_decimals_limit_is_the_tick() -> None:
    assert validate_order(hl_meta(), hl_request("0.0012345")) == [
        "Price 0.0012345 is not a multiple of the tick size 0.000001."
    ]
    # szDecimals 1 -> tick 0.00001
    assert validate_order(hl_meta(tick="0.00001"), hl_request("0.01234")) == []
    assert validate_order(hl_meta(tick="0.00001"), hl_request("0.012345")) == [
        "Price 0.012345 is not a multiple of the tick size 0.00001."
    ]


def test_sig_figs_btc_example() -> None:
    # BTC: szDecimals 5 -> tick 0.1. 82626.3 is on the tick but has 6 significant figures.
    meta = hl_meta(tick="0.1")
    assert validate_order(meta, hl_request("82626.3")) == [
        "Price 82626.3 has more than 5 significant figures."
    ]
    assert validate_order(meta, hl_request("82626")) == []
    # Without the limit, the fixed-tick gate alone accepts it (the gap this closes).
    assert validate_order(hl_meta(tick="0.1", sig_figs=None), hl_request("82626.3")) == []


def test_sig_figs_spot_uses_eight_decimals() -> None:
    meta = hl_meta(
        tick="0.00000001", symbol="PURR/USDC", base="PURR", quote="USDC", market_type="spot"
    )
    request = hl_request("0.00012345", symbol="PURR/USDC")
    assert validate_order(meta, request) == []
    assert validate_order(meta, hl_request("0.12345", symbol="PURR/USDC")) == []
    assert validate_order(meta, hl_request("0.12345678", symbol="PURR/USDC")) == [
        "Price 0.12345678 has more than 5 significant figures."
    ]


def test_price_step_at() -> None:
    tick = D(HL_PERP_TICK)
    assert price_step_at(D("1234.5"), tick, 5) == D("0.1")
    assert price_step_at(D("0.001234"), tick, 5) == tick  # the decimals limit wins
    assert price_step_at(D("123456"), tick, 5) == 1  # integers are always allowed
    assert price_step_at(D("1234.5"), tick) == tick  # no limit: the plain tick
    for bad in (0, True, 1.5, "5"):
        with pytest.raises(ValueError):
            price_step_at(D("1"), tick, bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        price_step_at(D("0"), tick, 5)


def test_sig_figs_rounding_across_powers_of_ten() -> None:
    tick = D(HL_PERP_TICK)
    up = round_price_to_tick(D("99999.7"), tick, RoundingMode.UP, max_sig_figs=5)
    assert str(up) == "100000"
    nearest = round_price_to_tick(D("9.99996"), tick, RoundingMode.NEAREST, max_sig_figs=5)
    assert str(nearest) == "10.0000"
    down = round_price_to_tick(D("1234.56"), tick, RoundingMode.DOWN, max_sig_figs=5)
    assert str(down) == "1234.5"
    buy = round_price_passive(D("82626.37"), D("0.1"), Side.BUY, max_sig_figs=5)
    assert str(buy) == "82626"
    sell = round_price_passive(D("82626.37"), D("0.1"), Side.SELL, max_sig_figs=5)
    assert str(sell) == "82627"
    # Every rounded price passes the gate.
    for price in (up, nearest, down):
        assert validate_order(hl_meta(), hl_request(str(price))) == []


def test_sig_figs_none_keeps_fixed_tick_behaviour() -> None:
    for price, tick, mode in [("110.299", "0.01", RoundingMode.DOWN), ("3.67825", "0.0001", "up")]:
        plain = round_price_to_tick(D(price), D(tick), mode)  # type: ignore[arg-type]
        same = round_price_to_tick(D(price), D(tick), mode, max_sig_figs=None)  # type: ignore[arg-type]
        assert str(plain) == str(same)


def test_min_notional_uses_sig_fig_rounding() -> None:
    # A buy at 99999.7 would be sent as 99999 (rounded down to 5 significant figures).
    meta = hl_meta(tick="0.1", min_notional="99999.5")
    errors = validate_order(meta, hl_request("99999.7"))
    assert errors == [
        "Price 99999.7 has more than 5 significant figures.",
        "Order value 99999 is below the minimum notional 99999.5.",
    ]


def test_bad_sig_figs_metadata_fails_closed() -> None:
    bad = MarketMeta.model_construct(**{**dict(hl_meta()), "max_price_sig_figs": 0})
    assert validate_order(bad, hl_request("1234.5")) == [
        "Market metadata is invalid: max price significant figures must be a whole number "
        "of at least 1."
    ]


# --------------------------------------------------------------------------- Phase 4: D-105
# The float fingerprint guards parsing boundaries only. The gate computes with exact helpers,
# the trading models use ExactDecimalStr, and engine-computed values have computed_* helpers.

LONG_BINARY_PRICE = D("1234567890.00390625")  # 1234567890 + 1/256: exactly a float, 18 digits


def test_a_long_exact_binary_price_passes_the_gate() -> None:
    # The D-094 caveat, closed: a real tick-aligned price that happens to be exactly a binary
    # float was refused as "float-derived" before Phase 4.
    assert looks_float_derived(LONG_BINARY_PRICE)
    meta = make_meta(tick_size="0.00000001", lot_size="0.001", min_size="0.001")
    request = make_request(price=LONG_BINARY_PRICE, size="0.001")  # the model builds
    assert request.price == LONG_BINARY_PRICE
    assert validate_order(meta, request) == []


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (D(110.3), "110.2999999999999971578290569595992565155029296875"),  # on purpose
        (D(82626.35), "82626.35000000000582076609134674072265625"),  # on purpose
    ],
)
def test_a_float_made_price_is_refused_by_check_6(value: Decimal, text: str) -> None:
    errors = validate_order(make_meta(), make_request(price=value))
    assert errors == [f"Price {text} is not a multiple of the tick size 0.01."]


def test_a_float_made_price_beyond_50_digits_is_out_of_range() -> None:
    # Decimal(0.1) has 55 significant digits: beyond the 50-digit bound, so the model refuses
    # it and the gate (for a model_construct request) fails closed with the range message
    # before it can reach check 6. Either way it is refused (ORDERS report: deviation).
    point_one = D(0.1)  # on purpose
    assert len(point_one.as_tuple().digits) == 55
    with pytest.raises(ValueError):
        make_request(price=point_one)
    bad = OrderRequest.model_construct(**{**dict(make_request()), "price": point_one})
    assert validate_order(make_meta(), bad) == [MSG_OUT_OF_RANGE]


def test_a_60_digit_price_is_still_out_of_range() -> None:
    sixty = D("1" * 30 + "." + "1" * 30)
    bad = OrderRequest.model_construct(**{**dict(make_request()), "price": sixty})
    assert validate_order(make_meta(), bad) == [MSG_OUT_OF_RANGE]
    huge = OrderRequest.model_construct(**{**dict(make_request()), "price": D("1E+60")})
    assert validate_order(make_meta(), huge) == [MSG_OUT_OF_RANGE]


def test_round_computed_size_to_lot_skips_only_the_fingerprint() -> None:
    computed = D("1.000003814697265625")  # 1 + 1/2^18: exact, but float-shaped
    assert looks_float_derived(computed)
    assert round_computed_size_to_lot(computed, D("0.001")) == D("1.000")
    assert str(round_computed_size_to_lot(computed, D("0.001"))) == "1.000"
    with pytest.raises(ValueError, match="looks like a float"):
        round_size_to_lot(computed, D("0.001"))
    # The same answers as the checked twin wherever both accept the input.
    for size, lot in [("4.517891", "0.001"), ("0.0009", "0.001"), ("12.5", "1"), ("0", "0.1")]:
        assert str(round_computed_size_to_lot(D(size), D(lot))) == str(
            round_size_to_lot(D(size), D(lot))
        )
    # The lot comes from venue metadata: it keeps the fingerprint check.
    with pytest.raises(ValueError, match="looks like a float"):
        round_computed_size_to_lot(D("1"), D(0.1))  # on purpose
    with pytest.raises(ValueError):
        round_computed_size_to_lot(D("-1"), D("0.1"))
    with pytest.raises(TypeError):
        round_computed_size_to_lot(1.5, D("0.1"))  # type: ignore[arg-type]


def test_computed_notional_is_exact_and_skips_only_the_fingerprint() -> None:
    assert computed_notional(D("110.30"), D("4.517")) == D("498.2251")
    assert computed_notional(LONG_BINARY_PRICE, D("0.001")) == D("1234567.89000390625")
    with pytest.raises(ValueError, match="looks like a float"):
        notional(LONG_BINARY_PRICE, D("0.001"))
    big = D("1.2345678901234567890123456789012")
    with pytest.raises(Inexact):
        computed_notional(big, big)
    for bad in [D("NaN"), D("1E+31")]:
        with pytest.raises(ValueError):
            computed_notional(bad, D("1"))
    with pytest.raises(TypeError):
        computed_notional(1.5, D("1"))  # type: ignore[arg-type]
