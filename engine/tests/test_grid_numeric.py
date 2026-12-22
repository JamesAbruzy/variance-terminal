"""The grid's numeric rules (app/grid/numeric.py, Phase 3 contract §5)."""

from __future__ import annotations

import decimal
from decimal import Decimal, Inexact

import pytest

from app.grid.numeric import (
    BPS,
    CEILING,
    DOWN,
    FLOOR,
    GRID_CONTEXT,
    GRID_PRECISION,
    HALF_EVEN,
    SNAP_DIGITS,
    canon,
    exact_context,
    fixed2,
    fixed2_down,
    grid_context,
    q,
    snap,
    step_decimals,
)


def test_the_grid_context() -> None:
    assert GRID_PRECISION == 50 and SNAP_DIGITS == 30
    assert str(BPS) == "10000"
    assert GRID_CONTEXT.prec == 50 and GRID_CONTEXT.rounding == decimal.ROUND_HALF_EVEN
    traps = {signal for signal, on in GRID_CONTEXT.traps.items() if on}
    assert traps == {decimal.InvalidOperation, decimal.DivisionByZero, decimal.Overflow}
    with grid_context():
        third = Decimal(1) / Decimal(3)  # Inexact is NOT trapped: 50 digits, rounded
        assert len(third.as_tuple().digits) == 50
        with pytest.raises(decimal.DivisionByZero):
            _ = Decimal(1) / Decimal(0)
    # A private copy: changing it inside the block leaves the shared context alone.
    with grid_context() as ctx:
        ctx.prec = 5
    assert GRID_CONTEXT.prec == 50


def test_exact_context_refuses_to_round() -> None:
    with exact_context():
        assert Decimal("110.30") * Decimal("0.001") == Decimal("0.1103")
        with pytest.raises(Inexact):
            _ = Decimal(1) / Decimal(3)


def test_snap_keeps_30_significant_digits_half_even() -> None:
    # exp(ln(x)) noise: 6.2499...98 (50 digits) is 6.25 at 30 digits.
    noisy = Decimal("6.2499999999999999999999999999999999999999999999998")
    assert snap(noisy) == Decimal("6.25")
    assert canon(snap(noisy)) == "6.25"
    # Half-even on the 30th digit: ...0|5 stays, ...1|5 goes up.
    assert snap(Decimal("1.000000000000000000000000000005")) == Decimal(1)
    assert snap(Decimal("1.000000000000000000000000000015")) == Decimal(
        "1.00000000000000000000000000002"
    )
    with grid_context():
        two_thirds = Decimal(2) / Decimal(3)  # 50 digits
    assert len(snap(two_thirds).as_tuple().digits) == 30
    assert snap(Decimal("110.3")) == Decimal("110.3")  # short values are untouched


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("110.670", "110.67"),
        ("500.00", "500"),
        ("1E-8", "0.00000001"),
        ("0.00000001", "0.00000001"),
        ("-0", "0"),
        ("-0.00", "0"),
        ("0E-12", "0"),
        ("1E+2", "100"),
        ("-1.50", "-1.5"),
        ("123456789.123456789", "123456789.123456789"),
    ],
)
def test_canon(value: str, text: str) -> None:
    assert canon(Decimal(value)) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [("41.66", "41.66"), ("500", "500.00"), ("0.125", "0.12"), ("0.135", "0.14"), ("2.5", "2.50")],
)
def test_fixed2_is_two_decimals_half_even(value: str, text: str) -> None:
    assert fixed2(Decimal(value)) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("9.9984", "9.99"),  # below a $10 minimum: never "10.00"
        ("9.999999", "9.99"),
        ("80", "80.00"),
        ("41.66", "41.66"),
        ("0.125", "0.12"),
        ("0.135", "0.13"),
        ("0.001", "0.00"),
    ],
)
def test_fixed2_down_is_two_decimals_rounded_down(value: str, text: str) -> None:
    assert fixed2_down(Decimal(value)) == text
    assert Decimal(fixed2_down(Decimal(value))) <= Decimal(value)


@pytest.mark.parametrize(
    ("step", "places"),
    [("0.10", 1), ("0.001", 3), ("1", 0), ("10", 0), ("1E+1", 0), ("0.5", 1), ("0.000001", 6)],
)
def test_step_decimals(step: str, places: int) -> None:
    assert step_decimals(Decimal(step)) == places


def test_q_rounds_with_the_given_mode() -> None:
    assert q(Decimal("110.6695"), 3, HALF_EVEN) == Decimal("110.670")
    assert q(Decimal("110.6685"), 3, HALF_EVEN) == Decimal("110.668")  # half-even: 8 stays
    assert q(Decimal("1.009"), 2, DOWN) == Decimal("1.00")
    assert q(Decimal("1.001"), 2, CEILING) == Decimal("1.01")
    assert q(Decimal("-1.009"), 2, FLOOR) == Decimal("-1.01")
    assert canon(q(Decimal("-0.001"), 2, CEILING)) == "0"  # -0.00 prints as 0
