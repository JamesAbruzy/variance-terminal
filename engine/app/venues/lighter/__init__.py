"""Lighter market data adapter (read-only in Phase 2; see docs/venues/lighter.md).

The package exports ``LighterAdapter``; the factory (app.venues.factory) imports it from here.
"""

from app.venues.lighter.adapter import LighterAdapter

__all__ = ["LighterAdapter"]
