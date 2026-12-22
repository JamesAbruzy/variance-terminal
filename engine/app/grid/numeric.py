"""The numeric rules of the grid maths (Phase 3 contract §5, DECISIONS D-080).

The engine (this package) and the browser (``web/src/lib/grid/``, on decimal.js) must give
the SAME answer to the last digit, so both follow one recipe:

- every written operation (``+ - * /``, ``ln``, ``exp``) rounds once, to 50 significant
  digits, half-even. That is ``GRID_CONTEXT``; every grid formula runs inside
  ``with grid_context():``;
- a computed price is "snapped" to 30 significant digits before it is rounded to the tick
  (``snap``): ``exp(ln(x))`` can land a hair below an exact price (6.2499...98 instead of
  6.25), which would otherwise round down a whole tick;
- results are quantized with an explicit rounding mode (``q``) and printed in one canonical
  form (``canon``): plain notation, no trailing zeros, never ``-0``.

``Inexact`` is NOT trapped here: rounding at 50 digits is part of the design. The few steps
that must be exact (sizes in whole lots) trap it themselves (``exact_context``).
"""

from __future__ import annotations

import contextlib
import decimal
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    localcontext,
)

__all__ = [
    "BPS",
    "CEILING",
    "DOWN",
    "FLOOR",
    "GRID_CONTEXT",
    "GRID_PRECISION",
    "HALF_EVEN",
    "SNAP_DIGITS",
    "canon",
    "exact_context",
    "fixed2",
    "fixed2_down",
    "grid_context",
    "q",
    "snap",
    "step_decimals",
]

GRID_PRECISION = 50  # significant digits of every operation
SNAP_DIGITS = 30  # significant digits a computed price keeps before tick rounding
BPS = Decimal(10000)  # basis points in 1

# The rounding modes, by the names the contract uses (§5.3).
HALF_EVEN = ROUND_HALF_EVEN
DOWN = ROUND_DOWN  # toward zero
CEILING = ROUND_CEILING  # toward +infinity
FLOOR = ROUND_FLOOR  # toward -infinity

# The default traps, written out so a change to decimal.DefaultContext elsewhere cannot
# change the grid maths. Inexact is deliberately not trapped (see the module docstring).
GRID_CONTEXT = decimal.Context(
    prec=GRID_PRECISION,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def grid_context() -> contextlib.AbstractContextManager[decimal.Context]:
    """``with grid_context():`` runs the block with 50 digits, half-even (a private copy)."""
    return localcontext(GRID_CONTEXT)


def exact_context() -> contextlib.AbstractContextManager[decimal.Context]:
    """Like ``grid_context`` but ``Inexact`` raises: for the steps that must be exact
    (lot sizes, notionals, cent budgets). A rounding there would be a bug, never noise."""
    ctx = GRID_CONTEXT.copy()
    ctx.traps[Inexact] = True
    return localcontext(ctx)


def snap(x: Decimal) -> Decimal:
    """SNAP(x): ``x`` rounded half-even to 30 significant digits (§5.3).

    Removes the last-digit noise of ``exp`` / ``ln`` before a price is rounded to its tick:
    6.2499999...98 becomes 6.25, exactly the price it was meant to be.
    """
    with localcontext(GRID_CONTEXT) as ctx:
        ctx.prec = SNAP_DIGITS
        ctx.rounding = ROUND_HALF_EVEN
        return +x  # unary plus applies the context's rounding


def q(x: Decimal, dp: int, rounding: str) -> Decimal:
    """Q(x, dp, MODE): ``x`` rounded to ``dp`` decimal places with ``rounding``."""
    with grid_context():
        return x.quantize(Decimal(1).scaleb(-dp), rounding=rounding)


def canon(x: Decimal) -> str:
    """The canonical string of a value (§5.5): '110.670' -> '110.67', '500.00' -> '500',
    '1E-8' -> '0.00000001', '-0' -> '0'. Plain notation, never an exponent."""
    with grid_context():
        text = format(x.normalize(), "f")
    return "0" if text == "-0" else text


def fixed2(x: Decimal) -> str:
    """Exactly two decimals, half-even: 41.66 -> '41.66', 500 -> '500.00' (for $ amounts in
    messages)."""
    return format(q(x, 2, HALF_EVEN), "f")


def fixed2_down(x: Decimal) -> str:
    """Exactly two decimals, rounded DOWN (toward zero): 9.9984 -> '9.99', 80 -> '80.00'.

    For an amount a message compares with a minimum: an order worth $9.9984 is below a $10
    minimum, and half-even would print it as '$10.00', which reads as if it met it."""
    return format(q(x, 2, DOWN), "f")


def step_decimals(step: Decimal) -> int:
    """dp(step): how many decimals a step has once trailing zeros are dropped
    (0.10 -> 1, 0.001 -> 3, 1 -> 0, 10 -> 0)."""
    with grid_context():
        exponent = int(step.normalize().as_tuple().exponent)
    return max(0, -exponent)
