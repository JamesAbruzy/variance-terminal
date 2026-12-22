"""The grid status vocabulary: 13 states, most serious first (DECISIONS D-087).

Built once so the list page's status pill and legend never change shape. The grid runner
(``app.strategies.grid.status.derive_status``) picks the status of a running grid; a grid
that is switched off and has no orders is ``stopped``.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

__all__ = ["GRID_STATUSES", "GRID_STATUS_MEANINGS", "GridStatus"]


class GridStatus(StrEnum):
    ERROR = "error"
    STOP_LOSS_HIT = "stop_loss_hit"
    RECONCILE_MISMATCH = "reconcile_mismatch"
    VENUE_DOWN = "venue_down"
    RATE_LIMITED = "rate_limited"
    STOPPING = "stopping"
    MAX_POSITION = "max_position"
    OUT_OF_RANGE = "out_of_range"
    PAUSED_BY_SIGNAL = "paused_by_signal"
    REBALANCING = "rebalancing"
    RUNNING = "running"
    DISARMED = "disarmed"
    STOPPED = "stopped"


# Most serious first: the order of the list page's legend.
GRID_STATUSES: tuple[GridStatus, ...] = tuple(GridStatus)

# One sentence each; the list page's legend shows the same text (web/src/lib/gridUi.ts and the
# ARCHITECTURE legend table: change all three together).
GRID_STATUS_MEANINGS: Mapping[GridStatus, str] = MappingProxyType(
    {
        # Phase 4 review, round 2: an ERROR grid is not "stopped". It stays ON, its take-profits
        # keep resting (they can fill) and its stop loss is still checked (it can cancel and sell).
        GridStatus.ERROR: (
            "An error it could not recover from: its bids are cancelled and nothing new is "
            "placed, but its take-profits keep resting and its stop loss is still checked; open "
            "the grid to see why, and switch it off and on to retry."
        ),
        # Phase 4 review, round 2: a stop that fires while the engine is DISARMED cancels the
        # grid's orders but cannot sell; the grid stays ON holding everything and the next arm
        # sells it at once. "Closed its position" read as flat.
        GridStatus.STOP_LOSS_HIT: (
            "The stop loss fired: the grid cancels its orders and sells what it holds (while "
            "DISARMED the sale waits for the arm; switch the grid off to cancel it); it then "
            "stays off until you switch it on again."
        ),
        GridStatus.RECONCILE_MISMATCH: (
            "The venue's orders or position disagree with the grid's records; trading is paused "
            "until they match."
        ),
        GridStatus.VENUE_DOWN: (
            "The venue is disconnected or its data is stale; the grid places nothing new until "
            "it is back."
        ),
        GridStatus.RATE_LIMITED: (
            "The venue's request budget is used up; order changes wait until it refills."
        ),
        GridStatus.STOPPING: (
            "Switched off and cancelling its orders; some may still rest until this finishes."
        ),
        GridStatus.MAX_POSITION: (
            "Holding its max position: buys are paused, take-profits still rest."
        ),
        GridStatus.OUT_OF_RANGE: (
            "Price is outside the range: the grid rests nothing until it comes back inside."
        ),
        GridStatus.PAUSED_BY_SIGNAL: "The signal panel is not bullish, so buys are paused.",
        GridStatus.REBALANCING: "A dynamic grid is moving its range.",
        GridStatus.RUNNING: "Switched on, the engine is armed, and the grid is resting orders.",
        # Phase 4 review (§9.11, §10.8): orders left resting from before a restart can still
        # fill while disarmed, so "nothing trades" was not true.
        GridStatus.DISARMED: (
            "Switched on, but the engine is disarmed: it places no new orders. Orders left "
            "from before a restart can still fill."
        ),
        GridStatus.STOPPED: "Switched off: no orders.",
    }
)
