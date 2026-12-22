"""Errors the venue layer raises (Phase 2 contract §7.2).

They are deliberately few, so the market data hub and the API can map each one to exactly one
behaviour:

- ``VenueUnavailable``  the venue cannot be reached right now (connect failure, timeout, 5xx,
                        HTTP 451, any other refused request). The hub retries with backoff; the
                        API answers 503.
- ``VenueRateLimited``  the venue (HTTP 429, Binance 418, Lighter 405) or our own budget says
                        "slow down". The API answers 429 with ``Retry-After``.
- ``VenueDataError``    a value the venue sent cannot be parsed SAFELY (a NaN, a float where a
                        number string was expected, a broken timestamp). Also a ``ValueError``.
- ``UnknownSymbolError`` the symbol is not in the adapter's current symbol map (the API: 404).
- ``BookOutOfSync``     internal to an adapter: its local order book can no longer be trusted
                        and must be rebuilt (resync). It never leaves the adapter.

Messages never contain secrets, full URLs with query strings, or more than 200 characters of a
response body (``short_text`` below helps with the last one).
"""

from __future__ import annotations

from app.domain.enums import VenueId

MAX_ERROR_TEXT = 200  # characters of venue text kept in an error message


def short_text(text: object, limit: int = MAX_ERROR_TEXT) -> str:
    """``text`` on one line, cut to ``limit`` characters (venue bodies can be megabytes)."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


class VenueError(Exception):
    """Base class. ``venue`` is None only when a shared helper raised it before an adapter
    could add its venue (``jsonparse.loads`` on its own, say)."""

    def __init__(self, message: str, *, venue: VenueId | None = None) -> None:
        super().__init__(short_text(message, 400))
        self.venue = VenueId(venue) if venue is not None else None


class VenueUnavailable(VenueError):
    """The venue cannot be used right now. ``reason`` is short and secret-free, ready to show:
    "{Name} market data is not available right now: {reason}." """

    def __init__(
        self, reason: str, *, venue: VenueId | None = None, http_status: int | None = None
    ) -> None:
        super().__init__(reason, venue=venue)
        self.reason = str(self)
        # The HTTP status that caused it, when there was one: the hub waits 5 minutes after a
        # 451 ("blocked in this region") instead of retrying every few seconds.
        self.http_status = http_status


class VenueRateLimited(VenueError):
    """Slow down: try again in ``retry_after_s`` seconds (from the venue's Retry-After header,
    or our own budget's estimate)."""

    def __init__(
        self, retry_after_s: float, *, venue: VenueId | None = None, message: str | None = None
    ) -> None:
        seconds = max(0.0, float(retry_after_s))
        super().__init__(message or f"rate-limited; retry in {seconds:.1f} s", venue=venue)
        self.retry_after_s = seconds


class VenueDataError(VenueError, ValueError):
    """A venue value we cannot parse safely. ``field`` names what was being parsed."""

    def __init__(self, message: str, *, field: str, venue: VenueId | None = None) -> None:
        super().__init__(f"{field}: {message}", venue=venue)
        self.field = field


class UnknownSymbolError(ValueError):
    """The symbol is not in the adapter's current symbol map (not listed, or left out)."""

    def __init__(self, venue: VenueId, symbol: object) -> None:
        self.venue = VenueId(venue)
        self.symbol = short_text(symbol, 80)
        super().__init__(f"Unknown market {self.symbol} on {self.venue.value}.")


class BookOutOfSync(VenueError):
    """The local book for ``symbol`` cannot be trusted any more (a gap in the venue's sequence,
    or a crossed, locked or unsorted result). Triggers a resync; never leaves the adapter."""

    def __init__(self, symbol: str, reason: str = "", *, venue: VenueId | None = None) -> None:
        text = f"{symbol} book out of sync" + (f": {reason}" if reason else "")
        super().__init__(text, venue=venue)
        self.symbol = symbol
