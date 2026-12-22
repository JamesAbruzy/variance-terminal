"""GET /api/market/*: market lists, the watchlist, tickers, candle history and feed status.

Every route declares a pydantic ``response_model`` (money leaves the engine as plain-notation
strings, D-006) and requires a session. With market data switched off
(``MARKET_DATA_ENABLED=false``) markets, watchlist, tickers and status still answer 200 (empty
lists, venues ``disabled``); candles answer 503 ``market_data_disabled``.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AfterValidator

from app.api.schemas import (
    CandleOut,
    CandlesResponse,
    ErrorEnvelope,
    MarketsResponse,
    MarketStatusResponse,
    TickersResponse,
    WatchlistResponse,
)
from app.auth.deps import require_session
from app.core.errors import ApiError
from app.domain.enums import MarketType, Timeframe, VenueId
from app.domain.symbols import normalize_symbol
from app.domain.types import require_aware_to_utc
from app.engine.market_data.errors import (
    MSG_MARKET_DATA_DISABLED,
    MarketDataDisabled,
    UnknownMarket,
    VenueNotAvailable,
    venue_unavailable_message,
)
from app.engine.market_data.hub import MarketDataHub
from app.venues.errors import VenueRateLimited, VenueUnavailable
from app.venues.registry import get_venue

router = APIRouter(prefix="/api/market", tags=["market"], dependencies=[Depends(require_session)])

_ERRORS = {
    401: {"model": ErrorEnvelope},
    404: {"model": ErrorEnvelope},
    422: {"model": ErrorEnvelope},
    429: {"model": ErrorEnvelope},
    503: {"model": ErrorEnvelope},
}

# Query types that validate (and normalise) on the way in, so a bad value is a 422 with fields.
SymbolQuery = Annotated[str, AfterValidator(normalize_symbol)]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware_to_utc)]


def _hub(request: Request) -> MarketDataHub:
    return request.app.state.market_data


@router.get("/markets", response_model=MarketsResponse, responses=_ERRORS)
async def markets(
    request: Request, venue: VenueId | None = None, market_type: MarketType | None = None
) -> MarketsResponse:
    return _hub(request).markets_response(venue, market_type)


@router.get("/watchlist", response_model=WatchlistResponse, responses=_ERRORS)
async def watchlist(request: Request) -> WatchlistResponse:
    return _hub(request).watchlist_response()


@router.get("/tickers", response_model=TickersResponse, responses=_ERRORS)
async def tickers(
    request: Request, venue: VenueId | None = None, market_type: MarketType | None = None
) -> TickersResponse:
    return _hub(request).tickers_response(venue, market_type)


@router.get("/candles", response_model=CandlesResponse, responses=_ERRORS)
async def candles(
    request: Request,
    venue: VenueId,
    symbol: Annotated[SymbolQuery, Query()],
    timeframe: Timeframe,
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
    end: Annotated[AwareDatetime | None, Query()] = None,
) -> CandlesResponse:
    hub = _hub(request)
    try:
        rows = await hub.candles(venue, symbol, timeframe, limit=limit, end=end)
    except MarketDataDisabled:
        raise ApiError(503, "market_data_disabled", MSG_MARKET_DATA_DISABLED) from None
    except VenueNotAvailable as exc:
        raise ApiError(503, "venue_unavailable", str(exc)) from None
    except UnknownMarket as exc:
        raise ApiError(404, "unknown_market", str(exc)) from None
    except VenueRateLimited as exc:
        seconds = max(1, math.ceil(exc.retry_after_s))
        raise ApiError(
            429,
            "venue_rate_limited",
            f"{get_venue(venue).name} market data is rate-limited; try again in {seconds} seconds.",
            headers={"Retry-After": str(seconds)},
            extra={"retry_after": seconds},
        ) from None
    except VenueUnavailable as exc:
        raise ApiError(
            503, "venue_unavailable", venue_unavailable_message(venue, exc.reason)
        ) from None
    return CandlesResponse(
        venue=venue,
        symbol=symbol,
        timeframe=timeframe,
        server_time=request.app.state.clock(),
        candles=[
            CandleOut(
                open_time=c.open_time,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
                closed=c.closed,
            )
            for c in rows
        ],
    )


@router.get("/status", response_model=MarketStatusResponse, responses=_ERRORS)
async def status(request: Request) -> MarketStatusResponse:
    return _hub(request).status()
