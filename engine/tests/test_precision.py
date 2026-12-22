"""The precision policy for paper and grid accounting (ARCHITECTURE Part 5 §5.5, D-135).

Every expectation is a hand-computed Decimal string, never a float."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext

import pytest

from app.core.precision import (
    AMOUNT_QUANTUM,
    AVG_PRICE_QUANTUM,
    avg_price,
    charge,
    credit,
    fee_amount,
    pro_rata,
    signed_amount,
)
from app.db.types import DecimalText
from app.domain.types import decimal_within_bounds

D = Decimal


def test_quanta() -> None:
    assert D("1E-12") == AMOUNT_QUANTUM
    assert D("1E-18") == AVG_PRICE_QUANTUM


def _same(result: Decimal, expected: str) -> bool:
    """Equal in value AND quantized to 1E-12 (12 decimals), whatever the sign of a zero."""
    return result == D(expected) and result.as_tuple().exponent == -12


@pytest.mark.parametrize(
    ("x", "up", "down"),
    [
        ("1.0000000000001", "1.000000000001", "1.000000000000"),  # 1E-13 above a step
        ("-1.0000000000001", "-1.000000000000", "-1.000000000001"),
        ("0.0000000000000001", "0.000000000001", "0"),
        ("-0.0000000000000001", "0", "-0.000000000001"),
        ("2.5", "2.5", "2.5"),  # already on the grid: unchanged
        ("-2.5", "-2.5", "-2.5"),
    ],
)
def test_rounding_directions(x: str, up: str, down: str) -> None:
    # charge rounds toward +inf (the operator never pays less than exact), credit and
    # signed_amount toward -inf (never receives more; a loss rounds toward the bigger loss).
    assert _same(charge(D(x)), up)
    assert _same(credit(D(x)), down)
    assert _same(signed_amount(D(x)), down)


def test_charge_and_credit_never_flatter_the_operator() -> None:
    third = D(1) / D(3)
    assert charge(third) >= third >= credit(third)
    assert charge(-third) >= -third >= credit(-third)
    assert signed_amount(-third) == D("-0.333333333334")
    assert signed_amount(third) == D("0.333333333333")


@pytest.mark.parametrize(
    ("x", "expected"),
    [
        ("105.3333333333333333333333333333333333333333333333", "105.333333333333333333"),
        ("105.3333333333333333335", "105.333333333333333334"),  # an exact half: to even
        ("105.3333333333333333325", "105.333333333333333332"),
        ("-1.0000000000000000005", "-1.000000000000000000"),
    ],
)
def test_avg_price_is_half_even_to_1e_18(x: str, expected: str) -> None:
    assert str(avg_price(D(x))) == expected


@pytest.mark.parametrize(
    ("price", "size", "rate", "expected"),
    [
        ("105.32", "0.395", "0.00015", "0.00624021"),  # exact
        ("105.32", "0.395", "0", "0"),
        ("110.30", "0.001", "0.00045", "0.000049635"),
        ("0.000001", "0.001", "0.0001", "0.000000000001"),  # 1E-13 rounds UP to 1E-12
        ("105.32", "0.395", "-0.0001", "-0.00416014"),  # a rebate, exact
        ("0.000001", "0.001", "-0.0001", "0"),  # a tiny rebate rounds to 0, never -1E-12
    ],
)
def test_fee_amount(price: str, size: str, rate: str, expected: str) -> None:
    assert _same(fee_amount(D(price), D(size), D(rate)), expected)


def test_fee_ceiling_is_exact_even_beyond_50_digits() -> None:
    # price x size x rate needs more than 50 digits here; the product is computed rounding
    # toward +inf, so the ceiling equals the exact one.
    price = D("123456789.123456789123456789")
    size = D("0.123456789123456789123")
    rate = D("0.000123456789")
    with localcontext() as ctx:
        ctx.prec = 200
        exact = price * size * rate
        exact_ceiling = exact.quantize(AMOUNT_QUANTUM, rounding="ROUND_CEILING")
    assert fee_amount(price, size, rate) == exact_ceiling


@pytest.mark.parametrize("pieces", [3, 7, 13])
@pytest.mark.parametrize("total", ["0.000000000010", "1.000000000001", "0.006240210000", "7"])
def test_pro_rata_pieces_add_up_exactly(pieces: int, total: str) -> None:
    # A lot of `pieces` units sold in `pieces` equal parts: the fee shares add up exactly.
    qty_open = D(pieces)
    total_open = D(total)
    shares = []
    for _ in range(pieces):
        piece = pro_rata(total_open, D(1), qty_open)
        assert piece <= total_open
        shares.append(piece)
        total_open -= piece
        qty_open -= 1
    assert total_open == 0
    assert sum(shares, D(0)) == D(total)


@pytest.mark.parametrize("pieces", [3, 7, 13])
def test_pro_rata_of_a_rebate_adds_up_and_is_spread(pieces: int) -> None:
    # A negative fee (a maker rebate): each piece is no bigger (in size) than its exact share,
    # so the rebate is not all credited to the first sale; the last piece takes the rest.
    total = D("-0.000000000030")
    total_open, qty_open = total, D(pieces)
    shares = []
    for _ in range(pieces):
        piece = pro_rata(total_open, D(1), qty_open)
        assert total_open <= piece <= 0
        shares.append(piece)
        total_open -= piece
        qty_open -= 1
    assert sum(shares, D(0)) == total
    assert shares[0] != total  # spread, not all in the first piece


def test_pro_rata_takes_the_remainder_exactly() -> None:
    assert pro_rata(D("0.123456789012"), D("0.395"), D("0.395")) == D("0.123456789012")
    # Not quantized: the remainder is exactly what is left, whatever its digits.
    assert pro_rata(D("0.1"), D("2"), D("2")) == D("0.1")
    assert pro_rata(D("1"), D("1"), D("3")) == D("0.333333333334")  # rounded UP
    assert pro_rata(D("0"), D("1"), D("3")) == D("0")


@pytest.mark.parametrize(
    ("consumed", "qty_open"), [("0", "1"), ("-1", "1"), ("2", "1"), ("1", "0"), ("1", "-1")]
)
def test_pro_rata_refuses_impossible_consumption(consumed: str, qty_open: str) -> None:
    with pytest.raises(InvalidOperation):
        pro_rata(D("1"), D(consumed), D(qty_open))


@pytest.mark.parametrize(
    "func",
    [charge, credit, signed_amount, avg_price],
    ids=["charge", "credit", "signed_amount", "avg_price"],
)
def test_non_finite_inputs_raise_invalid_operation(func: object) -> None:
    for bad in (D("NaN"), D("Infinity"), D("-Infinity"), D("sNaN")):
        with pytest.raises(InvalidOperation):
            func(bad)  # type: ignore[operator]
    with pytest.raises(TypeError):
        func(1.5)  # type: ignore[operator]


def test_fee_amount_and_pro_rata_refuse_non_finite_inputs() -> None:
    with pytest.raises(InvalidOperation):
        fee_amount(D("NaN"), D("1"), D("0.0001"))
    with pytest.raises(InvalidOperation):
        pro_rata(D("Infinity"), D("1"), D("2"))
    with pytest.raises(TypeError):
        fee_amount(D("1"), 1.0, D("0.0001"))  # type: ignore[arg-type]


def test_an_absurd_amount_fails_closed_instead_of_rounding() -> None:
    # 1E+40 at 12 decimals needs 53 digits: refused, never stored rounded.
    with pytest.raises(InvalidOperation):
        charge(D("1E+40"))


def test_every_policy_result_fits_decimal_text() -> None:
    with localcontext() as ctx:
        ctx.prec = 50
        average = (D("105.32") + D("105.33") + D("105.35")) / 3  # 50 digits, exact quotient cut
    assert len(average.as_tuple().digits) == 50
    stored = avg_price(average)
    assert stored == D("105.333333333333333333")
    text = DecimalText().process_bind_param(stored, None)  # type: ignore[arg-type]
    assert text == "105.333333333333333333"
    assert DecimalText().process_result_value(text, None) == stored  # type: ignore[arg-type]
    for value in (
        charge(average * 3),
        credit(average),
        signed_amount(-average),
        fee_amount(average, D("0.395"), D("0.00045")),
        pro_rata(D("0.006240210000"), D("0.1"), D("0.395")),
    ):
        assert decimal_within_bounds(value)
        assert (
            DecimalText().process_result_value(  # type: ignore[arg-type]
                DecimalText().process_bind_param(value, None),  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
            )
            == value
        )
