"""Column types.

``UTCDateTime`` exists because SQLite has no real timezone support: even with
``DateTime(timezone=True)`` it hands back *naive* datetimes. Comparing a naive value with an
aware one raises ``TypeError``, and guessing the zone later is how off-by-hours bugs happen.
So every timestamp is converted to UTC on the way in and made aware again on the way out,
which behaves the same on SQLite (dev) and Postgres (compose).

``DecimalText`` stores money, prices, sizes and fees as TEXT (DECISIONS D-004, D-102). Never
``Numeric`` or ``Float``: on SQLite a ``Numeric`` column round-trips through a binary float
without a word (``Decimal("110.30")`` reads back as ``110.299999999999997158``), and a passive
bid rounded from that lands one tick lower.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, Text
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from app.domain.types import decimal_to_plain_str, decimal_within_bounds

# What DecimalText writes, and so the only thing it accepts back: plain notation, an optional
# minus sign, no exponent, no spaces. ASCII digits only ([0-9], not \d, which also matches
# other scripts' digits). Used with fullmatch, so a trailing newline does not slip through.
_PLAIN_DECIMAL_RE = re.compile(r"-?[0-9]+(\.[0-9]+)?")
MSG_CORRUPT_DECIMAL = "corrupt decimal column value"


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"expected a datetime, got {type(value).__name__}")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("naive datetime: pass a timezone-aware (UTC) datetime")
        return value.astimezone(UTC)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            # SQLite: we stored UTC, the driver dropped the zone. Put it back.
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class DecimalText(TypeDecorator[Decimal]):
    """A ``Decimal`` stored as plain-notation TEXT, read back EXACTLY (trailing zeros kept).

    Writing: ``None`` stays NULL; a finite ``Decimal`` within the usual bounds (50 digits, see
    ``app.domain.types.decimal_within_bounds``) becomes ``decimal_to_plain_str`` text ("110.30",
    "0.00000001", "-3.5"). Anything else is refused loudly: a float, int, str or bool raises
    ``TypeError`` (money must already be a Decimal), NaN, Infinity or an out-of-bounds value
    raises ``ValueError``.

    Reading: NULL stays ``None``; text in exactly the written form becomes ``Decimal(text)``;
    anything else raises ``ValueError("corrupt decimal column value")``. A damaged row is
    never guessed at: the caller fails closed.
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if not isinstance(value, Decimal):
            # bool is not a Decimal either, so True/False are refused here too.
            raise TypeError(f"expected a Decimal, got {type(value).__name__}")
        if not value.is_finite():
            raise ValueError("a decimal column cannot store NaN or Infinity")
        if not decimal_within_bounds(value):
            raise ValueError("decimal value out of range (too many digits, too large or too small)")
        return decimal_to_plain_str(value)

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if not isinstance(value, str) or _PLAIN_DECIMAL_RE.fullmatch(value) is None:
            raise ValueError(MSG_CORRUPT_DECIMAL)
        return Decimal(value)
