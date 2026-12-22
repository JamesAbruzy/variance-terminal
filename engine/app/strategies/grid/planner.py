"""The bid plan: which rungs should have a resting bid right now (Phase 4 contract §9.5, D-111).

This is Phase 3's resting rule ("can rest now", Part 4 §7.8, D-083), the SAME walk the editor
previews, plus runtime adjustments that all vanish for a fresh grid:

- slots already used by exits (take-profits, rungs holding inventory, settling rungs) count
  toward the order cap before any bid (``slots_taken``), each rung ONCE (``exit_slots``);
- inventory already held counts toward the position cap (``held_cost``), and a partly filled
  live bid adds only what it can still buy (``RungView.bid_remaining_notional``);
- a rung that already has a live bid (or a bid on its way) keeps its place in the walk even if
  the price has since moved below it or the cushion would no longer let a NEW bid rest there:
  a resting bid cannot cross;
- a rung that holds an exit, or is settling, is skipped (its slot is in ``slots_taken``);
- the ask is the book's best ask lowered by any taker-buy print since that book
  (``app.paper.matching.best_opposite_estimate``), so on Hyperliquid's 5 s book the runner does
  not plan bids the venue would reject.

**The position cap** is ``max_position_usd``, or ``total_usd`` when unset. A fresh grid's bids
add up to at most ``total_usd`` (Part 4 §7.5), so for a fresh grid the cap never binds and the
walk is exactly the preview's (``tests/test_grid_plan_vectors.py`` proves it on every golden
vector). It binds when inventory from earlier ladders is still held: a dynamic grid moving
down cannot keep adding a whole new ``total_usd`` of bids on every move.

Every line of the walk runs inside the grid context (50 digits, half-even), in the order the
contract writes it, like ``app.grid.maths``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from app.grid.config import GridConfig
from app.grid.maths import Ladder
from app.grid.numeric import BPS, grid_context

__all__ = [
    "ExitSlotView",
    "PlanInputs",
    "PlanResult",
    "RungView",
    "bid_plan",
    "exit_slots",
    "plan_bids",
    "position_cap",
]

ONE = Decimal(1)

# Why a rung of the current ladder is not in the plan (for the drop rule and the status).
PlanReason = Literal[
    "stopped",  # the ladder has a stop issue: nothing rests
    "out_of_range",  # the price is outside the ladder's range: nothing rests
    "above_price",  # the rung is not strictly below the price (and has no live bid)
    "occupied",  # the rung holds an exit, is settling or has an action in flight
    "below_min",  # the rung's bid is below the venue's minimum size or order value
    "cushion",  # a new post-only bid there could cross the book
    "band",  # outside the activation band
    "order_cap",  # the walk stopped at the order cap first (the rung fits the position cap)
    "position_cap",  # the walk stopped at the position cap (with or without a free slot)
    "unknown",  # the caller gave no view of this rung (fail closed: never planned)
]


@dataclass(frozen=True)
class RungView:
    """What the plan needs to know about one rung of the current ladder."""

    index: int
    eligible: bool  # IDLE or DUST, not SETTLING, no action in flight
    has_live_bid: bool  # a live bid of this (epoch, rung), or a bid action in flight
    # With a live bid RECORD: what that bid can still buy, price x (size - filled), in USD. Its
    # filled part is already in held_cost (as lots, or as unsettled cost until its fills are
    # applied), and risk check 14 counts a live bid the same way. None: no live bid record (no
    # bid, or a bid action whose record does not exist yet): the walk adds the rung's full
    # notional (D-139).
    bid_remaining_notional: Decimal | None = None


@dataclass(frozen=True)
class ExitSlotView:
    """One rung (any epoch) as the exit-slot count sees it (§9.5, D-139)."""

    has_live_exit: bool  # a live non-bid order of this rung (its slot is counted as an order)
    exit_action: bool  # a take-profit or unpark place in flight for it
    holding: bool  # HOLDING: it needs a take-profit
    parked_due: bool  # PARKED and due to unpark
    settling_without_order: bool  # SETTLING with no live order at all


def exit_slots(live_non_bid_orders: int, rungs: Iterable[ExitSlotView]) -> int:
    """``slots_taken`` of §9.5: every live non-bid order of the grid once, plus every rung that
    needs an exit slot and has no live non-bid order yet, once, whatever combination applies.

    A take-profit waiting at the rate gate is a HOLDING rung with an action in flight; a
    ``pending`` take-profit record with its action still in flight is a live order; a PARKED
    rung due to unpark may have its unpark in flight. Each is ONE slot: summing the terms
    counted those rungs twice, so the walk stopped at the order cap a rung early and the drop
    rule then cancelled a bid that had a slot (Phase 4 review, D-139)."""
    needing = sum(
        1
        for rung in rungs
        if not rung.has_live_exit
        and (rung.exit_action or rung.holding or rung.parked_due or rung.settling_without_order)
    )
    return live_non_bid_orders + needing


@dataclass(frozen=True)
class PlanInputs:
    ladder: Ladder  # app.grid.maths.build_ladder(...)
    ask: Decimal | None  # best_opposite_estimate(BUY, book, prints since the book)
    ref: Decimal  # the reference price (book mid, else the ticker)
    rungs: Mapping[int, RungView]  # the current epoch's rungs only
    # The grid's exit slots, each counted ONCE (``exit_slots``).
    slots_taken: int
    # Σ qty_open × price over every open lot of the grid + Σ unsettled × price over its buy
    # orders with unsettled fills.
    held_cost: Decimal


@dataclass(frozen=True)
class PlanResult:
    rungs: frozenset[int]  # the rungs that should have a resting bid
    reasons: Mapping[int, PlanReason] = field(default_factory=dict)  # why the others do not
    stopped_by: Literal["order_cap", "position_cap"] | None = None  # why the walk stopped

    @property
    def position_capped(self) -> bool:
        """The walk stopped at the position cap with an eligible rung left (status
        ``max_position``)."""
        return self.stopped_by == "position_cap"


def position_cap(config: GridConfig) -> Decimal:
    """``max_position_usd``, or ``total_usd`` when unset (D-111; risk check 14 uses the same)."""
    risk_cap = config.risk.max_position_usd
    return risk_cap if risk_cap is not None else config.total_usd


def bid_plan(inputs: PlanInputs) -> frozenset[int]:
    """The rungs of the current ladder that should have a resting bid now (§9.5)."""
    return plan_bids(inputs).rungs


def plan_bids(inputs: PlanInputs) -> PlanResult:
    """``bid_plan`` with the reasons: why each other rung is not planned, and what stopped
    the walk (the drop rule cancels a bid displaced by the position cap at once, D-111)."""
    with grid_context():
        return _walk(inputs)


def _walk(inputs: PlanInputs) -> PlanResult:
    ladder = inputs.ladder
    if ladder.stopped or ladder.range_lo is None or ladder.range_hi is None:
        return PlanResult(frozenset(), {r.index: "stopped" for r in ladder.rungs})
    ref = inputs.ref
    r_lo, r_hi = ladder.range_lo, ladder.range_hi
    if not (r_lo <= ref <= r_hi):
        return PlanResult(frozenset(), {r.index: "out_of_range" for r in ladder.rungs})

    risk = ladder.config.risk
    ask = inputs.ask if inputs.ask is not None else ref
    c = risk.post_only_cushion_bps / BPS
    m = ONE - c
    ask_cap = ask * m
    floor: Decimal | None = None
    if risk.activation_band_bps is not None:
        bb = risk.activation_band_bps / BPS
        m2 = ONE - bb
        floor = ref * m2
    cap = ladder.rest_cap
    cap_usd = position_cap(ladder.config)

    count = inputs.slots_taken
    held = inputs.held_cost
    chosen: set[int] = set()
    reasons: dict[int, PlanReason] = {}
    stopped_by: Literal["order_cap", "position_cap"] | None = None
    for rung in reversed(ladder.rungs):  # highest index first: nearest the price
        i = rung.index
        view = inputs.rungs.get(i)
        if view is None:
            reasons[i] = "unknown"  # fail closed: a rung the caller did not describe
            continue
        if not (rung.price < ref or view.has_live_bid):
            reasons[i] = "above_price"
            continue
        if not (view.eligible or view.has_live_bid):
            reasons[i] = "occupied"  # holds an exit: its slot is in slots_taken
            continue
        if rung.below_min_size or rung.below_min_notional:
            reasons[i] = "below_min"
            continue
        if not view.has_live_bid and not rung.price < ask_cap:
            reasons[i] = "cushion"  # only NEW bids: a resting bid cannot cross
            continue
        if floor is not None and rung.price < floor:
            reasons[i] = "band"
            continue
        if stopped_by is not None:
            # The walk has stopped; this rung would otherwise have been considered.
            reasons[i] = stopped_by
            continue
        # Each dollar of exposure once (D-139): a live bid adds only what it can still buy.
        n_i = view.bid_remaining_notional
        adds = n_i if n_i is not None else rung.notional
        if cap is not None and count >= cap:
            # The order cap stops the walk here. Say "order_cap" only when a slot is all this
            # rung lacks: if it would also break the position cap, a free slot would not let it
            # bid either. The runner parks a far take-profit to free a slot only for
            # "order_cap" (§9.4 step 12.5): parking for a rung the position cap then stops
            # took an exit off the book for nothing (Phase 4 review, round 2). The set of
            # planned rungs is the same either way; only the label differs.
            stopped_by = "order_cap" if (held + adds) <= cap_usd else "position_cap"
            reasons[i] = stopped_by
            continue
        if (held + adds) > cap_usd:
            stopped_by = "position_cap"
            reasons[i] = stopped_by
            continue
        chosen.add(i)
        count = count + 1
        held = held + adds
    return PlanResult(frozenset(chosen), reasons, stopped_by)
