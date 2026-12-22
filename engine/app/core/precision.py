"""The precision policy for paper and grid accounting (Phase 4 contract §5.5, D-135).

Every amount the paper venue and the grid accounting STORE follows these rules, so it always
fits a ``DecimalText`` column (50 digits) and no fill can ever fail to be recorded:

- amounts the operator PAYS (fees, charges) round UP to ``1E-12``      -> ``charge``
- amounts the operator RECEIVES round DOWN to ``1E-12``                -> ``credit``
- signed results (realised PnL, funding) round toward -infinity        -> ``signed_amount``
  (a gain rounds down, a loss rounds toward the bigger loss)
- average entry prices round half-even to ``1E-18``                    -> ``avg_price``

Why: a quotient such as an average entry is not exact (it can need more than 50 digits), and
a 50-digit average times a size needs even more, so storing realised PnL would fail and every
later fill on that position would fail the same way: silently stuck. Rounding each stored
amount once, in the direction that never flatters the operator, keeps every number storable
and keeps paper PnL honest (never better than exact).

Sizes and prices are never quantized here: sizes are whole lots and prices are on the tick
(the venue rules). Products of a size and a price are exact (``money.computed_notional``).

Every function runs in a 50-digit context, raises ``TypeError`` for a non-Decimal input and
``decimal.InvalidOperation`` for a non-finite one. Callers treat ANY arithmetic error as fail
closed (the paper venue halts, a grid runner goes to ERROR).
"""

from __future__ import annotations

from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import Any

PRECISION = 50  # the same 50 significant digits as DecimalText and the money maths
AMOUNT_QUANTUM = Decimal("1E-12")  # USD / quote-asset amounts
AVG_PRICE_QUANTUM = Decimal("1E-18")  # average entry prices

__all__ = [
    "AMOUNT_QUANTUM",
    "AVG_PRICE_QUANTUM",
    "avg_price",
    "charge",
    "credit",
    "fee_amount",
    "pro_rata",
    "signed_amount",
]


def _finite(name: str, value: Any) -> Decimal:
    """A finite Decimal, or an error: TypeError for any other type (a float has already lost
    precision), InvalidOperation for NaN or Infinity."""
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise InvalidOperation(f"{name} must be a finite number, got {value}")
    return value


def _quantize(value: Decimal, quantum: Decimal, rounding: str) -> Decimal:
    # quantize raises InvalidOperation when the result would need more than 50 digits
    # (an absurd amount above 1E+38): fail closed rather than store something rounded.
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.traps[InvalidOperation] = True
        return value.quantize(quantum, rounding=rounding)


def charge(x: Decimal) -> Decimal:
    """An amount the operator pays (a fee, a reserved amount): quantize to 1E-12, toward +inf."""
    return _quantize(_finite("x", x), AMOUNT_QUANTUM, ROUND_CEILING)


def credit(x: Decimal) -> Decimal:
    """An amount the operator receives: quantize to 1E-12, toward -inf."""
    return _quantize(_finite("x", x), AMOUNT_QUANTUM, ROUND_FLOOR)


def signed_amount(x: Decimal) -> Decimal:
    """Realised PnL or funding: quantize to 1E-12 toward -inf, so a gain rounds down and a loss
    rounds toward the bigger loss."""
    return _quantize(_finite("x", x), AMOUNT_QUANTUM, ROUND_FLOOR)


def avg_price(x: Decimal) -> Decimal:
    """An average entry price: quantize to 1E-18, half-even (it is only ever compared and
    multiplied, never paid; 18 decimals sit far below any tick)."""
    return _quantize(_finite("x", x), AVG_PRICE_QUANTUM, ROUND_HALF_EVEN)


def fee_amount(price: Decimal, size: Decimal, rate: Decimal) -> Decimal:
    """The fee for a fill: ``price x size x rate``, then ``charge``.

    A negative rate (a maker rebate) also rounds toward +inf, i.e. toward zero: a rebate is
    never bigger than its exact value. The product is computed rounding toward +inf as well,
    so the final ceiling is the exact one even if the product needed more than 50 digits.
    """
    price = _finite("price", price)
    size = _finite("size", size)
    rate = _finite("rate", rate)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.rounding = ROUND_CEILING
        exact_or_up = price * size * rate
    return charge(exact_or_up)


def pro_rata(total_open: Decimal, consumed: Decimal, qty_open: Decimal) -> Decimal:
    """The share of an open amount (a lot's buy fee not yet charged) that ``consumed`` of
    ``qty_open`` takes.

    ``consumed == qty_open`` takes the remainder, ``total_open`` itself, exactly. Otherwise the
    share is ``charge(total_open x consumed / qty_open)`` (computed rounding toward +inf, so the
    ceiling is exact), never beyond ``total_open``. Because each piece is taken from what is
    still open and the last one takes the rest, the pieces always add up to the total.

    For a positive total the cap is ``min(total_open, piece)``. For a negative total (a maker
    rebate), rounding toward +inf already keeps each piece no bigger in size than its share,
    so the cap is ``max(total_open, piece)``; ``min`` there would hand the whole rebate to the
    first piece (DECISIONS, Phase 4 ORDERS report).
    """
    total_open = _finite("total_open", total_open)
    consumed = _finite("consumed", consumed)
    qty_open = _finite("qty_open", qty_open)
    if qty_open <= 0:
        raise InvalidOperation("qty_open must be greater than 0")
    if consumed <= 0 or consumed > qty_open:
        raise InvalidOperation("consumed must be greater than 0 and at most qty_open")
    if consumed == qty_open:
        return total_open
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.rounding = ROUND_CEILING
        share = total_open * consumed / qty_open
    piece = charge(share)
    return min(total_open, piece) if total_open >= 0 else max(total_open, piece)
