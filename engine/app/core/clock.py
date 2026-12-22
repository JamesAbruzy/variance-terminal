"""The engine's notion of "now".

Code that needs the current time receives a ``Clock`` (any zero-argument callable
returning an aware UTC datetime) instead of calling ``datetime.now()`` directly.
Tests pass a fake clock so they can jump forward 61 minutes without sleeping.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """Current time as a timezone-aware UTC datetime (never naive)."""
    return datetime.now(UTC)
