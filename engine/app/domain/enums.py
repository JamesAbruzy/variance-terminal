"""All shared enums.

Every enum is a ``StrEnum`` with lowercase values, so it serialises to JSON as a
plain string and compares equal to that string (``Side.BUY == "buy"``).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType


class VenueId(StrEnum):
    # Order matters: it is the registry order used by every API list (see venues/registry.py).
    HYPERLIQUID = "hyperliquid"
    LIGHTER = "lighter"
    VARIATIONAL = "variational"
    RISEX = "risex"
    BINANCE = "binance"
    OKX = "okx"
    BYBIT = "bybit"


class VenueKind(StrEnum):
    PERP_DEX = "perp_dex"
    CEX = "cex"


class AdapterStatus(StrEnum):
    NOT_IMPLEMENTED = "not_implemented"
    READ_ONLY = "read_only"
    TRADING = "trading"


class MarketType(StrEnum):
    PERP = "perp"
    SPOT = "spot"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    LIMIT = "limit"
    MARKET = "market"


class TimeInForce(StrEnum):
    GTC = "gtc"
    IOC = "ioc"
    FOK = "fok"
    POST_ONLY = "post_only"


class OrderState(StrEnum):
    PENDING = "pending"
    RESTING = "resting"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class Liquidity(StrEnum):
    MAKER = "maker"
    TAKER = "taker"


class Timeframe(StrEnum):
    M1 = "1m"
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    H12 = "12h"
    D1 = "1d"
    D3 = "3d"
    W1 = "1w"


# Length of each candle in seconds. Read-only so nobody can change it at runtime.
TIMEFRAME_SECONDS: Mapping[Timeframe, int] = MappingProxyType(
    {
        Timeframe.M1: 60,
        Timeframe.M15: 900,
        Timeframe.H1: 3_600,
        Timeframe.H4: 14_400,
        Timeframe.H12: 43_200,
        Timeframe.D1: 86_400,
        Timeframe.D3: 259_200,
        Timeframe.W1: 604_800,
    }
)


class RoundingMode(StrEnum):
    DOWN = "down"
    UP = "up"
    NEAREST = "nearest"


class TradingMode(StrEnum):
    PAPER = "paper"
    LIVE = "live"
