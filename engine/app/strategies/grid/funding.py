"""Funding per grid (Phase 4 contract §9.7, D-107, D-059).

At each funding time ``T`` of a perp grid's market, the grid's open quantity AT ``T`` pays (or
receives) ``−qty × mark × rate``, with the same rule as the paper venue
(``app.paper.funding``): the rate and mark come from the market's ticker and count only when
the rate was seen within 120 s before ``T``; the quantity is the grid's open quantity minus
every fill applied after ``T`` (a lot bought just after a funding time never pays it).

What the amount means depends on whether the venue's funding unit is confirmed
(``FUNDING_UNIT_CONFIRMED``):

- **Binance** (confirmed): ``simulated = True``; it adds to the grid's ``funding_usd``, like the
  paper balance it matches.
- **Hyperliquid, Lighter** (not confirmed): an ESTIMATE, ``simulated = False``; it adds to
  ``funding_estimate_usd``, shown as ``unverified``, and no decision ever reads it.

One ``grid_funding`` row per (grid, ``T``): the primary key makes it exactly once, even after a
restart. Times when the grid held nothing are not recorded.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.domain.enums import Side, VenueId
from app.domain.funding import FUNDING_UNIT_CONFIRMED
from app.domain.models import Ticker
from app.paper.funding import FundingSeen, funding_amount, size_at

logger = logging.getLogger(__name__)

__all__ = ["GridFundingEntry", "GridFundingTracker", "funding_entry"]


@dataclass(frozen=True)
class GridFundingEntry:
    """One ``grid_funding`` row."""

    funding_time: datetime
    symbol: str
    rate: Decimal
    mark: Decimal
    qty: Decimal  # the grid's open quantity at the funding time
    amount: Decimal  # what the grid received (negative: paid)
    simulated: bool  # True = the venue's unit is confirmed (Binance): counted in funding_usd


class GridFundingTracker:
    """Remembers, per upcoming funding time, the latest rate and mark seen, and says when a
    funding time has passed (``due``). One per perp runner; memory only (a funding time whose
    rate was not seen live after a restart is skipped, as in the paper venue)."""

    def __init__(self, venue: VenueId, symbol: str) -> None:
        self.venue = VenueId(venue)
        self.symbol = symbol
        self._seen: dict[datetime, FundingSeen] = {}

    def observe(self, ticker: Ticker | None, now: datetime) -> None:
        """Remember the ticker's rate for its next funding time (only while that time is still
        to come: a rate read after ``T`` belongs to the next one)."""
        if ticker is None or ticker.funding is None:
            return
        funding_time = ticker.funding.next_funding_time
        if funding_time is None or now > funding_time:
            return
        self._seen[funding_time] = FundingSeen(
            funding_time=funding_time,
            rate=ticker.funding.rate,
            mark=ticker.mark,
            seen_at=now,
        )

    def due(self, now: datetime) -> list[FundingSeen]:
        """The funding times that have passed, oldest first, each returned once. Those without
        a fresh rate or a mark are dropped with one log line (nothing is recorded for them)."""
        ready: list[FundingSeen] = []
        for funding_time in sorted(self._seen):
            if now < funding_time:
                break
            seen = self._seen.pop(funding_time)
            if seen.fresh_for() and seen.mark is not None:
                ready.append(seen)
            else:
                logger.warning(
                    "Grid funding not recorded for %s at %s: no fresh rate",
                    self.symbol,
                    funding_time.isoformat(),
                )
        return ready


def funding_entry(
    seen: FundingSeen,
    *,
    venue: VenueId,
    symbol: str,
    open_qty_now: Decimal,
    applied_fills: Iterable[tuple[Side, Decimal, datetime]],
) -> GridFundingEntry | None:
    """The grid's funding for ``seen`` (a passed funding time), or None when it held nothing
    then. ``applied_fills`` are the grid's applied fills (side, size, venue time) of at least
    the period since that funding time."""
    if seen.mark is None:
        return None
    qty = size_at(open_qty_now, applied_fills, seen.funding_time)
    if qty == 0:
        return None
    return GridFundingEntry(
        funding_time=seen.funding_time,
        symbol=symbol,
        rate=seen.rate,
        mark=seen.mark,
        qty=qty,
        amount=funding_amount(qty, seen.mark, seen.rate),
        simulated=FUNDING_UNIT_CONFIRMED[VenueId(venue)],
    )
