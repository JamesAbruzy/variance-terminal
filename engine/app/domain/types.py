"""Annotated field types shared by every model.

``DecimalStr``  - a ``Decimal`` in Python, a plain-notation JSON *string* on the wire
                  ("0.00000001", never "1E-8"). JSON floats are rejected on input because a
                  float has already lost precision by the time we see it, and so are
                  Decimals built from a float (``Decimal(110.3)``, see
                  ``looks_float_derived``). Values must also be of a sane size (see
                  ``bound_decimal``).
``ExactDecimalStr`` - ``DecimalStr`` without the float fingerprint, for the trading models'
                  money fields (orders, fills, positions, balances; D-105). They only ever hold
                  values the engine computed itself or parsed from a venue's own text.
``UtcDatetime`` - an aware ``datetime`` converted to UTC, written as
                  "2026-10-09T12:00:00.123Z" (milliseconds, ``Z`` suffix). Naive datetimes
                  are rejected: we never guess a timezone.

The serializers use ``when_used="json"``, so ``model_dump()`` (Python mode) still returns real
``Decimal`` and ``datetime`` objects for calculations.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, PlainSerializer

# Limits for every DecimalStr (and the money helpers' inputs). 50 significant digits is the
# precision the money math runs at (app.core.money), so any accepted value fits exactly.
# The exponent limits keep a tiny JSON string such as "1e-50000000" from turning into a
# 50 MB string when we write it back out in plain notation.
MAX_DIGITS = 50
MIN_EXPONENT = -60  # smallest step we accept: 1E-60
MAX_ADJUSTED = 30  # largest magnitude we accept: just under 1E+31

# A plain ASCII number: optional sign, digits with an optional fraction, optional exponent.
# Python's Decimal() alone would also accept "1_000", " 12 ", "NaN" and non-ASCII digits
# such as Arabic-Indic "١٢" (read as 12), none of which a venue or our UI ever sends.
_PLAIN_NUMBER_RE = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?", re.ASCII)


def reject_float_and_bool(value: Any) -> Any:
    """Allow str, int and Decimal; refuse float and bool (bool is an int subclass in Python).

    Strings must be plain ASCII numbers ("110.30", "-1e-8"); anything fancier is refused.
    """
    if isinstance(value, (float, bool)):
        raise ValueError("decimal values must be sent as strings, not floats")
    if isinstance(value, str) and not _PLAIN_NUMBER_RE.fullmatch(value):
        raise ValueError("decimal must be a plain ASCII number string")
    return value


# A float has at most 17 significant digits that matter (repr() never prints more).
_FLOAT_REPR_DIGITS = 17

MSG_FLOAT_DERIVED = (
    "looks like a float converted to Decimal (e.g. Decimal(110.3)); build it from the "
    "venue's string instead"
)
MSG_DECIMAL_OUT_OF_RANGE = "out of range (too many digits, too large or too small)"


def looks_float_derived(value: Decimal) -> bool:
    """True if ``value`` is a binary float written out in full, as ``Decimal(110.3)`` makes.

    ``Decimal(110.3)`` is 110.2999999999999971578290569595992565155029296875: the float's
    exact binary value, not 110.3. Rounding that to a 0.01 tick gives 110.29, one tick off.
    The fingerprint: more than 17 significant digits, a fractional part, the value is EXACTLY
    a float, and it is not that float's short form ('110.3'). Real venue strings ('110.30',
    or RISEx's '111.149000000000000000') and normal Decimal math (1/3 at 50 digits) never
    match. The rare exception is a value that really is a long binary fraction (such as
    125/2**38); no venue price or size looks like that.
    """
    if not value.is_finite():
        return False
    digits = value.as_tuple()
    if len(digits.digits) <= _FLOAT_REPR_DIGITS or int(digits.exponent) >= 0:
        return False
    as_float = float(value)  # never raises: too-large values become inf, which fails below
    return Decimal(as_float) == value and Decimal(repr(as_float)) != value


def decimal_within_bounds(value: Decimal) -> bool:
    """True if ``value`` is finite and within the MAX_DIGITS / exponent limits above.

    The size limits only, WITHOUT the float fingerprint. For values that cannot have come
    from a float: what the engine's own Decimal arithmetic computes (a grid rung price), and
    typed settings whose other rules already refuse every float-made value (``GridDecimal``
    in ``app.grid.config``). Exact binary fractions such as 100 x 1.0625^5 =
    135.408115386962890625 match the fingerprint although no float was involved.
    """
    if not value.is_finite():
        return False
    digits = value.as_tuple()
    exponent = int(digits.exponent)  # an int for every finite Decimal
    if len(digits.digits) > MAX_DIGITS or exponent < MIN_EXPONENT:
        return False
    if value.is_zero():
        return exponent <= MAX_ADJUSTED  # "0E+1000000" would print a million zeros
    return value.adjusted() <= MAX_ADJUSTED


def decimal_in_range(value: Decimal) -> bool:
    """True if ``value`` is finite, within the MAX_DIGITS / exponent limits above, and not
    built from a float (``looks_float_derived``).
    """
    return decimal_within_bounds(value) and not looks_float_derived(value)


def bound_decimal(value: Decimal) -> Decimal:
    # The float check first: its message tells the adapter author what to change.
    if looks_float_derived(value):
        raise ValueError(f"decimal {MSG_FLOAT_DERIVED}")
    if not decimal_in_range(value):
        raise ValueError(f"decimal {MSG_DECIMAL_OUT_OF_RANGE}")
    return value


def bound_decimal_exact(value: Decimal) -> Decimal:
    """``bound_decimal`` WITHOUT the float fingerprint (Phase 4 contract §5.1, D-105).

    For values the engine computed itself or parsed from a venue's own text: the trading
    models' money fields (``ExactDecimalStr``). Why: an exact Decimal result, such as a quantized
    average entry or a long binary fraction like 1234567890.00390625, can match the fingerprint
    although no float was ever involved, and refusing it would block a valid order or
    position. A price really made from a float is never on the tick, so the order gate's tick
    check still refuses it. The size limits stay: finite, at most 50 digits, a sane exponent.
    """
    if not isinstance(value, Decimal) or not decimal_within_bounds(value):
        raise ValueError(MSG_DECIMAL_OUT_OF_RANGE)
    return value


def decimal_to_plain_str(value: Decimal) -> str:
    """Plain notation that keeps trailing zeros: 1E-8 -> '0.00000001', 110.30 -> '110.30'."""
    if value.is_zero() and value.is_signed():
        value = value.copy_abs()  # "-0" (or "-0.00") would only confuse readers
    return format(value, "f")


def require_aware_to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware (UTC); naive datetimes are not allowed")
    return value.astimezone(UTC)


def iso_utc_ms(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


DecimalStr = Annotated[
    Decimal,
    BeforeValidator(reject_float_and_bool),
    AfterValidator(bound_decimal),
    PlainSerializer(decimal_to_plain_str, return_type=str, when_used="json"),
]

# The same wire format as DecimalStr, minus the float fingerprint (bound_decimal_exact). Only for
# the trading models' money fields, which hold engine-computed values or a venue's own text.
ExactDecimalStr = Annotated[
    Decimal,
    BeforeValidator(reject_float_and_bool),
    AfterValidator(bound_decimal_exact),
    PlainSerializer(decimal_to_plain_str, return_type=str, when_used="json"),
]

UtcDatetime = Annotated[
    datetime,
    AfterValidator(require_aware_to_utc),
    PlainSerializer(iso_utc_ms, return_type=str, when_used="json"),
]
