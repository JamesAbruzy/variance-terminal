"""Rungs and their phases (Phase 4 contract §9.3, D-112).

A rung is one price level of a grid's ladder. It is keyed by **(ladder epoch, rung index)**
everywhere, so after a range move (a new epoch) a bid of the old ladder can never be mistaken
for a bid of the new one (D-116).

A rung holds ONE order at a time: first a bid; once the bid has filled, a take-profit (sell)
for what it holds; once that fills, the rung bids again. Its phase is never stored: it is
DERIVED, every time, from

- the grid's orders for that rung (the order manager's records),
- the fills of those orders already applied to the grid,
- the rung's open lots (``held`` = the open quantity), and
- its stored ``parked`` flag.

Deriving instead of storing means a crash can never leave a stale phase behind (contract §7
rule 4).

The phases, in the order they are checked (the first that matches wins):

1. ``SETTLING``: some order of the rung reports more filled size than the fills applied to the
   grid so far (fills "in transit"). Nothing is placed for it: acting on a filled order whose
   fill is not applied yet would bid twice or sell lots already sold (D-112).
2. ``BIDDING``: a live bid.
3. ``EXITING``: a live take-profit.
4. ``PARKED``: it holds inventory and its take-profit was parked (park far exits, D-115).
5. ``HOLDING``: it holds a placeable quantity and has no order: its take-profit is due.
6. ``DUST``: it holds less than the venue minimum: it bids its normal size again, and the next
   take-profit sells the dust too.
7. ``IDLE``: nothing held, nothing live: it may bid.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.core.money import computed_notional
from app.domain.models import MarketMeta
from app.orders.records import ManagedOrder
from app.orders.types import OrderPurpose

__all__ = [
    "RungKey",
    "RungPhase",
    "RungSpec",
    "derive_phase",
    "placeable",
    "unsettled",
]

ZERO = Decimal(0)

# (ladder epoch, rung index): how a rung is identified everywhere.
RungKey = tuple[int, int]


class RungPhase(StrEnum):
    IDLE = "idle"
    BIDDING = "bidding"
    HOLDING = "holding"
    EXITING = "exiting"
    PARKED = "parked"
    DUST = "dust"
    SETTLING = "settling"


@dataclass(frozen=True)
class RungSpec:
    """What one rung trades: its bid price and size and its take-profit price.

    For the current ladder these come from ``app.grid.maths.build_ladder``; for a carry-over
    rung (one that still held inventory when the range moved) from its ``grid_rungs`` row."""

    epoch: int
    index: int
    price: Decimal
    tp_price: Decimal
    size: Decimal
    notional: Decimal
    carry_over: bool
    below_min: bool  # the rung's bid is below the venue's minimum size or order value

    @property
    def key(self) -> RungKey:
        return (self.epoch, self.index)


def unsettled(order: ManagedOrder, applied: Decimal) -> Decimal:
    """``max(0, order.filled_size - applied)``: the part of the order's fills (as the venue
    reports them) not yet applied to the grid."""
    gap = order.filled_size - applied
    return gap if gap > 0 else ZERO


def placeable(qty: Decimal, tp_price: Decimal, meta: MarketMeta) -> bool:
    """Can ``qty`` be sold in one take-profit at ``tp_price``? (above the venue's minimum size
    and minimum order value; the order gate would refuse it otherwise.)"""
    if qty <= 0:
        return False
    return qty >= meta.min_size and computed_notional(tp_price, qty) >= meta.min_notional


def derive_phase(
    orders: Iterable[ManagedOrder],
    applied: Mapping[int, Decimal],
    *,
    held: Decimal,
    parked: bool,
    can_place: bool,
) -> RungPhase:
    """The rung's phase from its orders (live ones and closed ones with fills not yet
    applied), the applied fill size per order (``applied[row_id]``), what it holds, its
    parked flag and whether ``held`` is placeable (see the module docstring)."""
    rung_orders = list(orders)
    if any(unsettled(o, applied.get(o.row_id, ZERO)) > 0 for o in rung_orders):
        return RungPhase.SETTLING
    if any(o.live and o.owner.purpose == OrderPurpose.BID for o in rung_orders):
        return RungPhase.BIDDING
    if any(o.live and o.owner.purpose == OrderPurpose.TAKE_PROFIT for o in rung_orders):
        return RungPhase.EXITING
    if held > 0 and parked:
        return RungPhase.PARKED
    if held > 0 and can_place:
        return RungPhase.HOLDING
    if held > 0:
        return RungPhase.DUST
    return RungPhase.IDLE
