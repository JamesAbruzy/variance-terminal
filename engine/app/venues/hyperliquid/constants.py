"""Hyperliquid endpoints, request weights and fixed market rules (docs/venues/hyperliquid.md).

Everything here is public, mainnet and read-only (Phase 2). Testnet URLs arrive with the
testnet switch in Phase 5.
"""

from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType
from typing import Final

from app.domain.enums import Timeframe, VenueId

VENUE: Final = VenueId.HYPERLIQUID

# --- Endpoints ---------------------------------------------------------------------------
REST_URL: Final = "https://api.hyperliquid.xyz"
INFO_PATH: Final = "/info"  # every read is POST /info with a JSON "type"
WS_URL: Final = "wss://api.hyperliquid.xyz/ws"
LINK_NAME: Final = "ws"  # Hyperliquid runs one WebSocket link (D-058)

# --- Keep-alive (docs: .../websocket/timeouts-and-heartbeats) ------------------------------
APP_PING: Final = '{"method":"ping"}'  # answered with {"channel":"pong"}
PONG_CHANNEL: Final = "pong"
# The server MAY send this plain-text (non-JSON) frame first; the official SDK skips it.
# It counts as "heard" (the link does that) and is otherwise ignored.
GREETING: Final = "Websocket connection established."

# --- REST budget (D-064) -----------------------------------------------------------------
# The venue allows 1200 weight a minute per IP; market data uses at most half of it, so the
# Phase 4-5 order and reconciliation traffic always has the other half.
MARKET_DATA_WEIGHT_PER_MIN: Final = 600
INFO_WEIGHT: Final = 20  # metaAndAssetCtxs, spotMetaAndAssetCtxs, candleSnapshot base weight
CANDLES_PER_EXTRA_WEIGHT: Final = 60  # candleSnapshot costs +1 per 60 candles returned

# --- Candles -----------------------------------------------------------------------------
# The docs say time-range responses return at most 500 items, yet on 2026-10-10 one
# candleSnapshot returned 5039 bars. Paging forward (from the last open time) only when a
# response is at least this long covers both behaviours.
CANDLE_PAGE_HINT: Final = 500
MAX_CANDLE_PAGES: Final = 4  # 1000 bars at 500 a page, plus one spare
# Hyperliquid's interval names are exactly our Timeframe values; all 8 are native.
INTERVALS: Final = MappingProxyType({tf: tf.value for tf in Timeframe})

# --- Funding -----------------------------------------------------------------------------
FUNDING_INTERVAL_HOURS: Final = 1  # paid every hour (docs: trading/funding)
FUNDING_CACHE_S: Final = 30.0  # get_funding reuses a perp context younger than this

# --- Market rules (docs: .../api/tick-and-lot-size, error-responses) -----------------------
PERP_MAX_DECIMALS: Final = 6  # price decimals = MAX_DECIMALS - szDecimals
SPOT_MAX_DECIMALS: Final = 8
MAX_PRICE_SIG_FIGS: Final = 5  # and integer prices are always allowed
MIN_NOTIONAL: Final = Decimal("10")  # $10 on perps; 10 quote units (USDC) on spot
SETTLE_COIN: Final = "USDC"  # perps settle in USDC (D-027); spot is listed only against USDC
MAX_BOOK_LEVELS: Final = 20  # l2Book carries at most 20 levels per side

# --- Streams -----------------------------------------------------------------------------
TRADE_DEDUPE: Final = 2000  # remember this many (time, tid) per market
# The market data hub's pace for subscribe / unsubscribe calls on this venue
# (app/engine/market_data/control.py): half of Hyperliquid's 2000 WebSocket messages a minute
# per IP, which every connection shares (and, from Phase 5, order traffic too).
CONTROL_MESSAGES_PER_MIN: Final = 1000
# The 20-level l2Book (no "fast") pushed a snapshot every 3.9-5.5 s on 2026-10-10 (median
# 5.4 s), so the hub's default 5 s freshness blanked the Market Overview's bid / ask about four
# times a minute. 12 s = two pushes plus margin: one missed push still counts as live, two do
# not. The row's "updated" age stays visible in the UI (D-067).
BOOK_FRESH_S: Final = 12.0
