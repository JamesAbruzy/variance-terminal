"""One market's row for the UI (``MarketTicker``), merged from a ticker and a fresh book.

The engine computes every displayed number with Decimal (D-063); the browser only formats:

- **bid / ask**: from a FRESH book (venue connected, received less than ``book_fresh_s`` ago,
  both sides present) -> ``price_source="book"``; else the ticker's bid and ask when both are
  present -> ``"ticker"``; else none.
- **mid**: ``(bid + ask) / 2`` when both are present (exact); else the ticker's own mid.
- **spread_bps**: ``(ask - bid) / mid * 10000``, rounded half-up to 0.01.
- **funding**: the ticker's rate, plus ``rate_1h = rate / interval_hours`` (half-even to 1E-12,
  normalised, plain notation).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, localcontext

from app.api.schemas import FundingOut, MarketTicker
from app.domain.enums import MarketType, VenueId
from app.domain.models import FundingRate, OrderBook, Ticker
from app.domain.types import MAX_DIGITS

BPS = Decimal(10_000)
SPREAD_STEP = Decimal("0.01")
RATE_1H_STEP = Decimal("1E-12")


def book_is_fresh(
    book: OrderBook | None, *, connected: bool, now: datetime, fresh_s: float
) -> bool:
    return (
        book is not None
        and connected
        and bool(book.bids)
        and bool(book.asks)
        and now - book.received_at < timedelta(seconds=fresh_s)
    )


def spread_bps(bid: Decimal, ask: Decimal, mid: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = MAX_DIGITS
        return ((ask - bid) / mid * BPS).quantize(SPREAD_STEP, rounding=ROUND_HALF_UP)


def exact_mid(bid: Decimal, ask: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = MAX_DIGITS
        return (bid + ask) / 2  # exact: a sum of two short decimals halves without rounding


def rate_per_hour(funding: FundingRate) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = MAX_DIGITS
        per_hour = (funding.rate / funding.interval_hours).quantize(
            RATE_1H_STEP, rounding=ROUND_HALF_EVEN
        )
        return per_hour.normalize()


def funding_out(funding: FundingRate) -> FundingOut:
    return FundingOut(
        rate=funding.rate,
        interval_hours=funding.interval_hours,
        rate_1h=rate_per_hour(funding),
        next_funding_time=funding.next_funding_time,
        unit_confirmed=funding.unit_confirmed,
    )


def build_market_ticker(
    *,
    venue: VenueId,
    symbol: str,
    market_type: MarketType,
    ticker: Ticker | None,
    book: OrderBook | None,
    book_fresh: bool,
    updated_at: datetime,
) -> MarketTicker | None:
    """The UI row, or None when the hub has neither a ticker nor a fresh book."""
    bid = ask = None
    source: str | None = None
    ts = ticker.ts if ticker is not None else None
    if book_fresh and book is not None and book.bids and book.asks:
        bid, ask, source, ts = book.bids[0].price, book.asks[0].price, "book", book.ts
    elif ticker is not None and ticker.bid is not None and ticker.ask is not None:
        bid, ask, source = ticker.bid, ticker.ask, "ticker"
    if ticker is None and source is None:
        return None
    if bid is not None and ask is not None:
        mid: Decimal | None = exact_mid(bid, ask)
        spread = spread_bps(bid, ask, mid)  # type: ignore[arg-type]
    else:
        mid = ticker.mid if ticker is not None else None
        spread = None
    funding = ticker.funding if ticker is not None else None
    return MarketTicker(
        venue=venue,
        symbol=symbol,
        market_type=market_type,
        bid=bid,
        ask=ask,
        mid=mid,
        spread_bps=spread,
        last=ticker.last if ticker is not None else None,
        mark=ticker.mark if ticker is not None else None,
        volume_24h_quote=ticker.volume_24h_quote if ticker is not None else None,
        funding=funding_out(funding) if funding is not None else None,
        price_source=source,  # type: ignore[arg-type]
        ts=ts,
        updated_at=updated_at,
    )


def same_row(a: MarketTicker, b: MarketTicker) -> bool:
    """True when two rows show the same values (``updated_at`` aside)."""
    # JSON mode: "109.670" and "109.67" are equal numbers but different text on screen.
    skip = {"updated_at"}
    return a.model_dump(mode="json", exclude=skip) == b.model_dump(mode="json", exclude=skip)
