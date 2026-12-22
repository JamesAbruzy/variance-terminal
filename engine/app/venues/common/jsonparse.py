"""Venue JSON to Decimal and datetime, without ever passing through a float (D-006).

Why this matters: Python's ``json.loads`` turns the JSON number ``109.633`` into the float
109.632999999999995566..., and ``Decimal(that float)`` is one tick off after rounding. Some
venues send prices and sizes as JSON numbers (Lighter's ``last_trade_price`` and candles,
Hyperliquid's WebSocket candles), so ``loads`` builds every non-integer JSON number as a
``Decimal`` straight from its TEXT. NaN and Infinity (which Python's json accepts by default)
are refused.

Usage in a parser::

    msg = loads(frame)                                   # Decimal for every JSON float
    price = dec(msg["px"], field="px", venue=VENUE)      # "109.66" or Decimal("109.66") or 109
    size = quantize_step(dec(msg["sz"], field="sz"), Decimal("0.001"))  # Lighter float noise
    ts = ms_to_dt(msg["time"])                           # explicit unit: milliseconds

Errors are ``VenueDataError`` (a ``ValueError``) naming the field, so a parser can count the
bad row and skip it.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from app.domain.enums import VenueId
from app.domain.types import MAX_DIGITS, bound_decimal
from app.venues.errors import VenueDataError, short_text

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# A plain ASCII number, the same rule as the models' DecimalStr ("1_000", " 12", "NaN" and
# non-ASCII digits are refused; Python's Decimal() would accept them).
_PLAIN_NUMBER_RE = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?", re.ASCII)


def _refuse_constant(name: str) -> Any:
    raise VenueDataError(f"{name} is not a number", field="json")


def loads(data: str | bytes, *, venue: VenueId | None = None) -> Any:
    """Parse venue JSON; every JSON number with a fraction or exponent becomes a ``Decimal``
    built from its text. Bytes must be strict UTF-8. Raises ``VenueDataError`` for anything
    that is not valid JSON, and for NaN / Infinity."""
    if isinstance(data, bytes | bytearray):
        try:
            text = bytes(data).decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise VenueDataError("not valid UTF-8", field="json", venue=venue) from None
    elif isinstance(data, str):
        text = data
    else:
        raise VenueDataError(f"expected text, got {type(data).__name__}", field="json", venue=venue)
    try:
        return json.loads(text, parse_float=Decimal, parse_constant=_refuse_constant)
    except VenueDataError as exc:
        raise VenueDataError(str(exc).removeprefix("json: "), field="json", venue=venue) from None
    except (ValueError, RecursionError):
        # Never quote the whole frame: it may be megabytes. 80 characters show what it was.
        raise VenueDataError(
            f"not valid JSON ({short_text(text, 80)!r})", field="json", venue=venue
        ) from None


def dec(value: object, *, field: str, venue: VenueId | None = None) -> Decimal:
    """A venue number as a ``Decimal``: a plain ASCII number string, a ``Decimal`` (from
    ``loads``) or an ``int`` (not a bool). Checked with the models' size limits and the
    float fingerprint (``bound_decimal``). Anything else raises ``VenueDataError``."""
    if isinstance(value, bool):  # bool is an int subclass: True is not the number 1 here
        raise VenueDataError("a boolean is not a number", field=field, venue=venue)
    if isinstance(value, str):
        if not _PLAIN_NUMBER_RE.fullmatch(value):
            raise VenueDataError(
                f"{short_text(value, 40)!r} is not a plain number", field=field, venue=venue
            )
        number = Decimal(value)
    elif isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        # loads() never produces one; a float here means someone used json.loads directly.
        raise VenueDataError(
            "a float is not accepted (parse the venue JSON with jsonparse.loads)",
            field=field,
            venue=venue,
        )
    else:
        raise VenueDataError(
            f"expected a number, got {type(value).__name__}", field=field, venue=venue
        )
    try:
        return bound_decimal(number)
    except ValueError as exc:
        raise VenueDataError(str(exc), field=field, venue=venue) from None


def opt_dec(value: object, *, field: str, venue: VenueId | None = None) -> Decimal | None:
    """Like ``dec``, but ``None`` and ``""`` mean "no value" (venues use both)."""
    if value is None or value == "":
        return None
    return dec(value, field=field, venue=venue)


def quantize_step(value: Decimal, step: Decimal) -> Decimal:
    """Round ``value`` half-even to as many decimals as ``step`` has.

    For float noise from venues that send JSON numbers computed in floating point:
    Lighter's volume ``88.12800000000004`` with size step 0.001 -> ``88.128``.
    """
    if not step.is_finite() or step <= 0:
        raise ValueError(f"step must be a positive number, not {step}")
    exponent = min(0, int(step.normalize().as_tuple().exponent))
    with localcontext() as ctx:
        ctx.prec = MAX_DIGITS
        return value.quantize(Decimal(1).scaleb(exponent), rounding=ROUND_HALF_EVEN)


def _whole_number(value: object, unit: str) -> int:
    # Ints only. A float would hide sub-unit rounding; a bool is not a time.
    if isinstance(value, bool) or not isinstance(value, int):
        raise VenueDataError(
            f"expected a whole number of {unit}, got {type(value).__name__}", field="timestamp"
        )
    return value


def _from_epoch(delta: dict[str, int]) -> datetime:
    try:
        return EPOCH + timedelta(**delta)
    except OverflowError:
        raise VenueDataError("timestamp out of range", field="timestamp") from None


def ms_to_dt(ms: int) -> datetime:
    """Milliseconds since 1970-01-01 UTC -> aware UTC datetime (exact, integer arithmetic)."""
    return _from_epoch({"milliseconds": _whole_number(ms, "milliseconds")})


def us_to_dt(us: int) -> datetime:
    """Microseconds since 1970-01-01 UTC -> aware UTC datetime (Lighter's order book times)."""
    return _from_epoch({"microseconds": _whole_number(us, "microseconds")})


def s_to_dt(s: int) -> datetime:
    """Seconds since 1970-01-01 UTC -> aware UTC datetime (Lighter's ``GET /`` timestamp)."""
    return _from_epoch({"seconds": _whole_number(s, "seconds")})
