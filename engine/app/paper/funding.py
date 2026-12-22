"""Paper funding (Phase 4 contract §8.11, D-107).

At each funding time ``T`` of a perp, every paper position that was open AT ``T`` pays or
receives ``−size_T × mark × rate`` (positive rate: longs pay shorts):

- the rate and mark come from the market's live ticker, remembered per funding time; a funding
  time is recorded only when its rate was seen within 120 s before ``T`` (otherwise it is
  skipped, with one warning);
- ``size_T`` is the position's size at ``T``: the current size minus every signed fill of that
  market after ``T`` (so a position opened just after a funding time never pays it).

What happens to the amount depends on whether the venue's funding unit is confirmed (D-059,
``app.domain.funding.FUNDING_UNIT_CONFIRMED``):

- **Binance** (confirmed): APPLIED to the balance and the position's ``funding_pnl``.
- **Hyperliquid, Lighter** (not confirmed): an ESTIMATE only, kept in ``funding_estimate`` and
  shown as ``unverified``; never credited, never part of equity, never read by any decision.
  An unconfirmed unit could be 100 times off, straight into the balance otherwise.

``funding_amount`` is also what the grid runner uses for its own per-grid funding (§9.7).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from app.core.precision import signed_amount
from app.domain.enums import Side, VenueId
from app.domain.funding import FUNDING_UNIT_CONFIRMED
from app.venues.registry import get_venue

__all__ = [
    "FUNDING_RATE_FRESH_S",
    "FundingSeen",
    "funding_amount",
    "funding_applied",
    "funding_note",
    "size_at",
]

# A funding time is recorded only when its rate was seen this long before it, at most.
FUNDING_RATE_FRESH_S = 120.0

ZERO = Decimal("0")


def funding_amount(qty: Decimal, mark: Decimal, rate: Decimal) -> Decimal:
    """What a position of signed ``qty`` receives at a funding time (negative = pays):
    ``−qty × mark × rate``, rounded toward the bigger loss (``signed_amount``, D-135)."""
    with localcontext() as ctx:
        ctx.prec = 50
        return signed_amount(-qty * mark * rate)


def funding_applied(venue: VenueId) -> bool:
    """True when ``venue``'s funding is credited to paper balances (its unit is confirmed)."""
    return FUNDING_UNIT_CONFIRMED[VenueId(venue)]


def funding_note(venue: VenueId) -> str | None:
    """The sentence shown with a position whose funding is only estimated; None when it is
    credited."""
    if funding_applied(venue):
        return None
    name = get_venue(VenueId(venue)).name
    return (
        f"{name} funding is not simulated in paper: its unit is not confirmed yet (DECISIONS "
        "D-059). The estimate shown uses the displayed rate and is not in your balance."
    )


@dataclass(frozen=True)
class FundingSeen:
    """The latest rate and mark seen for one funding time of one market."""

    funding_time: datetime
    rate: Decimal
    mark: Decimal | None
    seen_at: datetime  # our clock when it was read

    def fresh_for(self) -> bool:
        """Seen within the 120 s before its funding time (and not after it)."""
        window = timedelta(seconds=FUNDING_RATE_FRESH_S)
        return self.funding_time - window <= self.seen_at <= self.funding_time


def size_at(
    current_size: Decimal, fills: Iterable[tuple[Side, Decimal, datetime]], funding_time: datetime
) -> Decimal:
    """A position's signed size at ``funding_time``: the current size minus every fill
    (side, size, time) of that market after it."""
    size = current_size
    for side, qty, ts in fills:
        if ts > funding_time:
            size -= qty if Side(side) == Side.BUY else -qty
    return size
