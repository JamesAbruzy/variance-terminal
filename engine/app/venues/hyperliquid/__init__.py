"""Hyperliquid market data adapter (read-only in Phase 2; see docs/venues/hyperliquid.md).

The package exports ``HyperliquidAdapter``; the factory (app.venues.factory) imports it from here.
"""

from app.venues.hyperliquid.adapter import HyperliquidAdapter

__all__ = ["HyperliquidAdapter"]
