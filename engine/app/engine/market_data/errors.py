"""Why the hub refused a subscription or a candle request (mapped to WS and REST errors)."""

from __future__ import annotations

from app.domain.enums import VenueId
from app.venues.registry import get_venue

MSG_MARKET_DATA_DISABLED = "Market data is switched off (MARKET_DATA_ENABLED=false)."


class MarketDataError(Exception):
    """Base class of the hub's refusals."""


class MarketDataDisabled(MarketDataError):
    def __init__(self) -> None:
        super().__init__(MSG_MARKET_DATA_DISABLED)


class VenueNotAvailable(MarketDataError):
    """Not a market-data venue, switched off, still loading (for candles), or failing."""

    def __init__(self, venue: VenueId, reason: str) -> None:
        self.venue = VenueId(venue)
        self.reason = reason
        super().__init__(venue_unavailable_message(self.venue, reason))


class UnknownMarket(MarketDataError):
    def __init__(self, venue: VenueId, symbol: str) -> None:
        self.venue = VenueId(venue)
        self.symbol = symbol
        super().__init__(unknown_market_message(self.venue, symbol))


class TooManySubscriptions(MarketDataError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


def venue_unavailable_message(venue: VenueId, reason: str) -> str:
    """The exact REST and WS text (Phase 2 contract §10.3, §11.3)."""
    return f"{get_venue(venue).name} market data is not available right now: {reason}."


def unknown_market_message(venue: VenueId, symbol: str) -> str:
    return f"Unknown market {symbol} on {VenueId(venue).value}."
