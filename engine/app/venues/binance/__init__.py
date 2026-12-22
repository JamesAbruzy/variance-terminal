"""Binance market data adapter (read-only in Phase 2; see docs/venues/binance.md).

The package exports ``BinanceAdapter``; the factory (app.venues.factory) imports it from here.
"""

from app.venues.binance.adapter import BinanceAdapter

__all__ = ["BinanceAdapter"]
