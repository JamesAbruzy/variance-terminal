"""Lighter endpoints, budgets and timings (Phase 2 contract §8.2; docs/venues/lighter.md).

Mainnet only in Phase 2: testnet selection arrives with trading in Phase 5. Market ids differ
between mainnet and testnet (4097 is the PRL perp on mainnet but SOL on testnet), so ids are
always read from ``orderBookDetails`` at connect and never written down here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from app.core.config import LighterAccountTier
from app.domain.enums import MarketType, Timeframe, VenueId
from app.venues.common.candles import Alignment

VENUE = VenueId.LIGHTER

# --- endpoints -----------------------------------------------------------------------------
REST_URL = "https://mainnet.zklighter.elliot.ai"
WS_URL = "wss://mainnet.zklighter.elliot.ai/stream"
STATUS_PATH = "/"  # {"status":200,"network_id":1,"timestamp":<seconds>}
MARKETS_PATH = "/api/v1/orderBookDetails"  # ?filter=all: perps and spot in one call
CANDLES_PATH = "/api/v1/candles"

# --- REST budget (D-064, D-078) ---------------------------------------------------------------
# Market data may use HALF of the account tier's REST budget, so orders and reconciliation
# (Phases 4-5) keep the other half. LIGHTER_ACCOUNT_TIER picks the row:
# - Standard allows 60 requests a minute per IP, unweighted: 30 for market data, each 1.
# - Premium allows 24,000 weighted requests a minute: 12,000 for market data, and every
#   endpoint market data calls (``/``, ``orderBookDetails``, ``candles``) weighs 300, so 40
#   requests a minute (docs/venues/lighter.md, "Rate limits").


@dataclass(frozen=True)
class RestBudget:
    limit: int  # per 60 s window
    request_weight: int  # what one market-data request costs
    unit: Literal["requests", "weight"]  # what the budget counts (shown on System Monitoring)


REST_BUDGETS: Mapping[LighterAccountTier, RestBudget] = MappingProxyType(
    {
        LighterAccountTier.STANDARD: RestBudget(limit=30, request_weight=1, unit="requests"),
        LighterAccountTier.PREMIUM: RestBudget(limit=12000, request_weight=300, unit="weight"),
    }
)

CANDLES_PER_REQUEST = 500  # the venue's cap per /candles call

# --- WebSocket -------------------------------------------------------------------------------
# Documented keepalive: {"type":"ping"} is answered with {"type":"pong"}; the server closes a
# socket that sent nothing for 2 minutes. The link pings every 2.5 s anyway (D-058).
APP_PING = '{"type":"ping"}'
PONG_REPLY = {"type": "pong"}  # our answer to a server {"type":"ping"} (SDK source only)
# Subscribed first on every (re)connect: they feed get_tickers() and get_funding().
TICKER_CHANNELS = ("market_stats/all", "spot_market_stats/all")
# Lighter allows 50 client messages "in flight" per connection: re-subscribing after a
# reconnect goes out in batches with a short pause between them.
SUBSCRIBE_BATCH = 20
SUBSCRIBE_BATCH_PAUSE_S = 0.25
# The market data hub's pace for subscribe / unsubscribe calls on this venue
# (app/engine/market_data/control.py): half of Lighter's documented 200 client messages a
# minute per connection (beyond it the socket may be dropped, and REST is rate-limited too).
# The other half is for the link's pings (24 a minute), book resyncs and re-subscribing after
# a reconnect.
CONTROL_MESSAGES_PER_MIN = 100
# EVERY client message the adapter itself sends on one connection (subscribes, unsubscribes,
# book resync pairs, the re-subscribes after a reconnect, the pong answering a server ping) goes
# through one MessagePacer per connection (app/venues/common/pacer.py, D-125): at most 150 in
# any 60 s. Lighter allows 200; the link's own pings (one every 2.5 s, 24 a minute) are not
# routed through the pacer and fit in the remaining 50. The hub's control budget above stays on
# top of this (its calls are a subset of these messages).
LIGHTER_CLIENT_MESSAGES_PER_MIN = 150
CLIENT_MESSAGE_WINDOW_S = 60.0

# The message field each ticker channel's rows arrive in, by market type.
STATS_FIELDS: Mapping[MarketType, str] = MappingProxyType(
    {MarketType.PERP: "market_stats", MarketType.SPOT: "spot_market_stats"}
)

# --- timings ---------------------------------------------------------------------------------
TICKER_POLL_INTERVAL_S = 2.0  # get_tickers() only reads a cache, so the hub may poll often
# A ticker channel silent this long serves no rows (its cache is a dead feed). The perp
# channel updated about every second on 2026-10-10, the spot one several times a second.
STATS_SILENT_S = 60.0
CONNECT_TIMEOUT_S = 15.0  # connect() waits this long for the WebSocket's first connection
# A book whose snapshot has not arrived this long after its subscribe is resynced. Lighter's
# error frames carry no channel and subscribe answers arrive out of order, so a refused book
# subscribe can only be recognised by its missing snapshot (observed live 2026-10-10).
SNAPSHOT_TIMEOUT_S = 10.0
MAINTENANCE_INTERVAL_S = 0.5  # how often due resyncs and snapshot timeouts are checked
SEED_RETRY_BASE_S = 2.0  # live 3d/1w bars: retry the REST seed of the current bucket
SEED_RETRY_CAP_S = 60.0

# --- streams ---------------------------------------------------------------------------------
TRADE_DEDUPE = 2000  # trade ids remembered per market (the subscribe answer replays ~50)
FUNDING_INTERVAL_HOURS = 1  # "Funding payments occur at each hour mark"
SPOT_QUOTES = frozenset({"USDC", "USDT"})  # D-061: other spot quotes are left out

# Lighter's own candle resolutions for our timeframes (it also has 5m and 30m, unused).
NATIVE_RESOLUTIONS: Mapping[Timeframe, str] = MappingProxyType(
    {
        Timeframe.M1: "1m",
        Timeframe.M15: "15m",
        Timeframe.H1: "1h",
        Timeframe.H4: "4h",
        Timeframe.H12: "12h",
        Timeframe.D1: "1d",
    }
)
# 3d and 1w are not native: built from 1d bars (D-062). Days per bar and bar alignment:
# EPOCH like Hyperliquid's 3d, ISO_WEEK (Monday) like Binance's 1w.
RESAMPLED: Mapping[Timeframe, tuple[int, Alignment]] = MappingProxyType(
    {
        Timeframe.D3: (3, Alignment.EPOCH),
        Timeframe.W1: (7, Alignment.ISO_WEEK),
    }
)
