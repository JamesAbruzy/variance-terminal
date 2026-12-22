"""Runner modes and the grid's status column (Phase 4 contract §9.2, §9.11; D-087, D-133).

**Modes** are what a runner is doing; **statuses** are what the list page shows. A runner's
mode changes only by compare-and-set (``GridRunner.set_mode``) along ``ALLOWED_TRANSITIONS``.

The status is derived, never set by hand: ``derive_status`` takes a snapshot of the runner and
returns the FIRST row of the legend (most serious first, D-087) that matches, with a
one-sentence reason for the tooltip.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from app.grid.numeric import canon
from app.grid.status import GridStatus

__all__ = [
    "ALLOWED_TRANSITIONS",
    "ERROR_FALLBACK",
    "STOP_PENDING_NOTE",
    "RunnerMode",
    "StatusInputs",
    "derive_status",
]


class RunnerMode(StrEnum):
    STOPPED = "stopped"  # switched off, no live orders
    OBSERVE = "observe"  # switched on, engine not armed: follows fills, places nothing
    ACTIVE = "active"  # switched on and armed: trading
    REBALANCING = "rebalancing"  # a range move or a reload in progress
    STOP_EXIT = "stop_exit"  # the stop loss fired: selling the inventory
    STOPPING = "stopping"  # switched off, cancelling its orders
    ERROR = "error"  # an error it cannot recover from: bids cancelled, exits kept


# From -> the modes it may go to (§9.2). Anything else is refused by set_mode.
ALLOWED_TRANSITIONS: Mapping[RunnerMode, frozenset[RunnerMode]] = MappingProxyType(
    {
        RunnerMode.STOPPED: frozenset({RunnerMode.OBSERVE, RunnerMode.ACTIVE}),
        RunnerMode.OBSERVE: frozenset(
            {
                RunnerMode.ACTIVE,
                RunnerMode.STOP_EXIT,
                RunnerMode.REBALANCING,  # a reload
                RunnerMode.STOPPING,
                RunnerMode.ERROR,
            }
        ),
        RunnerMode.ACTIVE: frozenset(
            {
                RunnerMode.REBALANCING,
                RunnerMode.STOP_EXIT,
                RunnerMode.OBSERVE,
                RunnerMode.STOPPING,
                RunnerMode.ERROR,
            }
        ),
        RunnerMode.REBALANCING: frozenset(
            {
                RunnerMode.ACTIVE,
                RunnerMode.OBSERVE,
                RunnerMode.STOP_EXIT,
                RunnerMode.STOPPING,
                RunnerMode.ERROR,
            }
        ),
        RunnerMode.STOP_EXIT: frozenset(
            {RunnerMode.STOPPED, RunnerMode.OBSERVE, RunnerMode.STOPPING, RunnerMode.ERROR}
        ),
        RunnerMode.STOPPING: frozenset({RunnerMode.STOPPED}),
        # ERROR -> STOP_EXIT: a stop that fired (or was pending) while the grid was in ERROR
        # still sells once the engine can trade (D-114); set_mode adds the armed check.
        RunnerMode.ERROR: frozenset(
            {RunnerMode.STOPPING, RunnerMode.REBALANCING, RunnerMode.STOP_EXIT}
        ),
    }
)

# Added to the ERROR status reason while a stop exit waits (the error text alone hid it).
STOP_PENDING_NOTE = "The stop loss fired: its exit sells the inventory while the engine is armed."
# The ERROR reason when the grid has no stored error text (Phase 4 review, round 2: an ERROR
# grid is not "stopped": it stays ON, keeps its take-profits and still checks its stop).
ERROR_FALLBACK = (
    "An error it could not recover from: bids cancelled, take-profits kept, the stop loss "
    "still checked; switch the grid off and on to retry."
)


@dataclass(frozen=True)
class StatusInputs:
    enabled: bool
    mode: RunnerMode
    armed: bool  # armed and no kill switch running
    error: str | None
    stop_state: str  # "none" | "exiting" | "hit"
    blocking_mismatch: str | None  # the mismatch kind pausing the grid's bids
    market_live: bool  # a live book and a reference price
    rate_waiting_s: float | None  # how long the oldest action has waited on the rate gate
    live_orders: int
    disarm_cancelling: bool  # a disarm is still cancelling this grid's orders
    position_capped: bool  # the plan stopped at the position cap with rungs left
    in_range: bool | None  # the price is inside the ladder's range (None: unknown)
    # For the stop-loss sentence (Phase 4 review, round 2: "the inventory is being sold" was
    # shown while a stop that fired DISARMED held everything with no order at all):
    lease_held: bool = True  # this engine holds the trading lease
    open_qty: Decimal | None = None  # the grid's open quantity (None: not given)
    base: str = ""  # the base asset, for the sentence


def _held(i: StatusInputs) -> str:
    if i.open_qty is None:
        return "the inventory"
    return f"{canon(i.open_qty)} {i.base}".strip()


def _stop_reason(i: StatusInputs) -> str:
    """The stop_loss_hit sentence: what is held and what selling waits for, never a sale that
    is not happening."""
    if i.stop_state == "hit":
        if i.open_qty is not None and i.open_qty > 0:
            return (
                f"The stop loss fired; {_held(i)} is left on the account (below the venue "
                "minimum, or the exit was stopped by switching the grid off). Switch the grid "
                "on to restart."
            )
        return "The stop loss fired; switch the grid on to restart."
    # "exiting"
    if i.mode == RunnerMode.STOP_EXIT:
        return f"The stop loss fired: {_held(i)} is being sold."
    if not i.lease_held:
        return (
            f"The stop loss fired: {_held(i)} is held with no orders; it is sold at market once "
            "this engine holds the trading lease and is armed."
        )
    if not i.armed:
        return (
            f"The stop loss fired while the engine is DISARMED: {_held(i)} is held with no "
            "orders and is sold at market as soon as you arm."
        )
    return f"The stop loss fired: {_held(i)} is held; it is sold as soon as the grid can trade."


def derive_status(i: StatusInputs) -> tuple[GridStatus, str | None]:
    """(status, one-sentence reason): the first legend row that matches (§9.11)."""
    if i.mode == RunnerMode.ERROR or i.error:
        reason = i.error or ERROR_FALLBACK
        if i.stop_state == "exiting":
            reason = f"{reason} {STOP_PENDING_NOTE}"
        return GridStatus.ERROR, reason
    if i.stop_state in ("exiting", "hit"):
        return GridStatus.STOP_LOSS_HIT, _stop_reason(i)
    if i.blocking_mismatch is not None:
        return (
            GridStatus.RECONCILE_MISMATCH,
            f"Paused by a reconciliation mismatch ({i.blocking_mismatch.replace('_', ' ')}).",
        )
    if i.enabled and not i.market_live:
        return GridStatus.VENUE_DOWN, "No live order book: nothing new is placed."
    if i.enabled and i.armed and i.rate_waiting_s is not None and i.rate_waiting_s > 1.0:
        return GridStatus.RATE_LIMITED, "Orders are waiting for the venue's request budget."
    if (not i.enabled and i.live_orders > 0) or i.disarm_cancelling:
        return GridStatus.STOPPING, f"Cancelling {i.live_orders} open order(s)."
    if i.enabled and i.armed and i.position_capped:
        return GridStatus.MAX_POSITION, "Holding its position cap: bids paused, exits rest."
    if i.enabled and i.armed and i.in_range is False and i.mode != RunnerMode.REBALANCING:
        return GridStatus.OUT_OF_RANGE, "The price is outside the range: no bids rest."
    if i.mode == RunnerMode.REBALANCING:
        return GridStatus.REBALANCING, "Moving the range or applying new settings."
    if i.enabled and i.armed:
        return GridStatus.RUNNING, None
    if i.enabled:
        return GridStatus.DISARMED, "The engine is disarmed: nothing is placed."
    return GridStatus.STOPPED, None
