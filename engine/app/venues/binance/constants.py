"""Binance URLs, stream routes, request weights and timings (docs/venues/binance.md).

Everything Binance-specific that is a number or a name lives here, so it can be checked
against the official docs in one place. Weights and routes were re-checked on 2026-10-10
against the official docs and the official futures SDK source (see the adapter builder's
report); the comments say where each one comes from.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from app.domain.enums import MarketType, Timeframe


class Product(StrEnum):
    """Binance runs two separate products on separate hosts: USDⓈ-M futures and spot."""

    FUTURES = "futures"
    SPOT = "spot"


def product_of(market_type: MarketType) -> Product:
    """Perps live on USDⓈ-M futures, spot pairs on spot (both mapped from one symbol map)."""
    return Product.FUTURES if MarketType(market_type) == MarketType.PERP else Product.SPOT


# --------------------------------------------------------------------------- REST

REST_URLS: Mapping[Product, str] = MappingProxyType(
    {Product.FUTURES: "https://fapi.binance.com", Product.SPOT: "https://api.binance.com"}
)

# Market data may use at most HALF of each documented per-IP budget (D-064); the other half
# stays free for orders and reconciliation (Phases 4-5).
MARKET_DATA_BUDGET: Mapping[Product, int] = MappingProxyType(
    {Product.FUTURES: 1200, Product.SPOT: 3000}
)
# The venue's own per-IP REQUEST_WEIGHT per minute, used to read X-MBX-USED-WEIGHT-1M. The
# live value from exchangeInfo.rateLimits replaces it once the markets are loaded.
SERVER_WEIGHT_LIMIT: Mapping[Product, int] = MappingProxyType(
    {Product.FUTURES: 2400, Product.SPOT: 6000}
)
# GET /fapi/v1/fundingInfo has weight 0 but its own limit: 500 per 5 minutes per IP, shared
# with /fapi/v1/fundingRate. Half of it, like every other market-data budget.
FUNDING_INFO_BUDGET = 250
FUNDING_INFO_WINDOW_S = 300.0

WEIGHT_HEADER = "x-mbx-used-weight-1m"
# The futures docs: this endpoint's X-MBX-USED-WEIGHT-1M "is not accurate ..., please ignore".
WEIGHT_HEADER_IGNORED_PATHS = frozenset({"/fapi/v1/ticker/bookTicker"})
# HTTP 418 = an IP ban for ignoring 429s; 429 = slow down. Either stops every request to that
# host for Retry-After seconds (these defaults when the header is missing).
PAUSE_DEFAULT_S: Mapping[int, float] = MappingProxyType({418: 120.0, 429: 60.0})

# Paths and weights (official docs / SDK, re-checked 2026-10-10).
FUTURES_EXCHANGE_INFO = "/fapi/v1/exchangeInfo"  # weight 1
SPOT_EXCHANGE_INFO = "/api/v3/exchangeInfo"  # weight 20 (about 2.5 MB without the filter)
SPOT_EXCHANGE_INFO_PARAMS: Mapping[str, str] = MappingProxyType(
    {"showPermissionSets": "false", "symbolStatus": "TRADING"}
)
FUTURES_TIME = "/fapi/v1/time"  # weight 1
FUTURES_FUNDING_INFO = "/fapi/v1/fundingInfo"  # weight 0 (own 500 / 5 min budget)
FUTURES_TICKER_24HR = "/fapi/v1/ticker/24hr"  # 40 without a symbol
FUTURES_BOOK_TICKER = "/fapi/v1/ticker/bookTicker"  # 5 without a symbol
FUTURES_PREMIUM_INDEX = "/fapi/v1/premiumIndex"  # 10 without a symbol, 1 with one
SPOT_TICKER_24HR = "/api/v3/ticker/24hr"  # 80 without a symbol (type=MINI: same weight)
SPOT_BOOK_TICKER = "/api/v3/ticker/bookTicker"  # 4 without a symbol
DEPTH_PATH: Mapping[Product, str] = MappingProxyType(
    {Product.FUTURES: "/fapi/v1/depth", Product.SPOT: "/api/v3/depth"}
)
KLINES_PATH: Mapping[Product, str] = MappingProxyType(
    {Product.FUTURES: "/fapi/v1/klines", Product.SPOT: "/api/v3/klines"}
)

W_FUTURES_EXCHANGE_INFO = 1
W_SPOT_EXCHANGE_INFO = 20
W_FUTURES_TIME = 1
W_FUTURES_TICKER_24HR_ALL = 40
W_FUTURES_BOOK_TICKER_ALL = 5
W_FUTURES_PREMIUM_INDEX_ALL = 10
W_FUTURES_PREMIUM_INDEX_ONE = 1
W_SPOT_TICKER_24HR_ALL = 80
W_SPOT_BOOK_TICKER_ALL = 4
# Per-symbol ticker calls, used when MARKET_DATA_BASES narrows the markets (D-151).
W_FUTURES_TICKER_24HR_ONE = 1
W_FUTURES_BOOK_TICKER_ONE = 2
W_SPOT_TICKER_24HR_PER_SYMBOL = 2  # symbols=[...]: 2 per symbol up to 20, then 40 flat
W_SPOT_BOOK_TICKER_SYMBOLS = 4  # symbols=[...]
# Above this many markets of one product the bulk (all-symbol) calls are cheaper.
PER_SYMBOL_TICKERS_MAX = 5
W_SPOT_KLINES = 2

# The depth snapshot of the official sync procedure: 1000 levels per side.
DEPTH_SNAPSHOT_LIMIT = 1000
W_DEPTH_SNAPSHOT: Mapping[Product, int] = MappingProxyType(
    {Product.FUTURES: 20, Product.SPOT: 50}  # futures limit 1000: 20; spot 501-1000: 50
)

KLINES_MAX_LIMIT = 1000  # spot's maximum (futures allows 1500); our get_candles limit is 1..1000


def futures_klines_weight(limit: int) -> int:
    """GET /fapi/v1/klines weight by ``limit``: [1,100) 1, [100,500) 2, [500,1000] 5, >1000 10."""
    if limit < 100:
        return 1
    if limit < 500:
        return 2
    if limit <= 1000:
        return 5
    return 10


def klines_weight(product: Product, limit: int) -> int:
    return futures_klines_weight(limit) if product == Product.FUTURES else W_SPOT_KLINES


# --------------------------------------------------------------------------- WebSocket

LINK_FUTURES_PUBLIC = "futures-public"
LINK_FUTURES_MARKET = "futures-market"
LINK_SPOT = "spot"
# Combined-stream paths (frames arrive as {"stream": ..., "data": ...}); streams are added
# with SUBSCRIBE after the socket opens. Since 2026-04-23 USDⓈ-M futures streams are routed:
# depth on /public, trades and klines on /market. A stream on the WRONG route is silently
# empty (docs/venues/binance.md, Gotcha 1), so the routes are fixed here and tested.
LINK_URLS: Mapping[str, str] = MappingProxyType(
    {
        LINK_FUTURES_PUBLIC: "wss://fstream.binance.com/public/stream",
        LINK_FUTURES_MARKET: "wss://fstream.binance.com/market/stream",
        LINK_SPOT: "wss://stream.binance.com:9443/stream",
    }
)
LINK_NAMES: tuple[str, ...] = tuple(LINK_URLS)

STREAM_ROUTES: Mapping[tuple[Product, str], str] = MappingProxyType(
    {
        (Product.FUTURES, "book"): LINK_FUTURES_PUBLIC,
        (Product.FUTURES, "trades"): LINK_FUTURES_MARKET,
        (Product.FUTURES, "candles"): LINK_FUTURES_MARKET,
        (Product.SPOT, "book"): LINK_SPOT,
        (Product.SPOT, "trades"): LINK_SPOT,
        (Product.SPOT, "candles"): LINK_SPOT,
    }
)


def depth_stream(venue_symbol: str) -> str:
    """Diff depth every 100 ms (spot's plain @depth is only every 1000 ms)."""
    return f"{venue_symbol.lower()}@depth@100ms"


def trade_stream(venue_symbol: str) -> str:
    return f"{venue_symbol.lower()}@aggTrade"


def kline_stream(venue_symbol: str, timeframe: Timeframe) -> str:
    # Binance spells all eight of our timeframes the same way: 1m 15m 1h 4h 12h 1d 3d 1w.
    return f"{venue_symbol.lower()}@kline_{Timeframe(timeframe).value}"


SHUTDOWN_STREAM = "!serverShutdown"  # spot only; 10 minutes before the server disconnects

# Binance allows 5 incoming messages a second per spot connection (10 on futures), counting
# ping and pong frames. Our control messages keep at least this gap, so with the link's ping
# every 2.5 s we stay below 4 a second.
CONTROL_MIN_GAP_S = 0.3
SUBSCRIBE_CHUNK = 50  # streams per SUBSCRIBE / UNSUBSCRIBE message
SUBSCRIBE_COALESCE_S = 0.05  # gather subscriptions made together into one message

# Binance drops every connection at 24 h: reopen each link a little before that.
LINK_MAX_AGE_S = 23 * 3600 + 50 * 60

# --------------------------------------------------------------------------- timings

TICKER_POLL_INTERVAL_S = 30.0
FUNDING_INFO_REFRESH_S = 30 * 60.0
FUNDING_INFO_RETRY_S = 60.0  # after a failed fundingInfo fetch, try again no sooner
SNAPSHOT_TIMEOUT_S = 10.0  # a depth snapshot slower than this restarts the sync
MAX_BUFFERED_EVENTS = 10_000  # more buffered diff events than this restarts the sync
MAX_BOOK_DEPTH = DEPTH_SNAPSHOT_LIMIT
