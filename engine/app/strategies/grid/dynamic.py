"""Dynamic grids: when to move the range, and where to (Phase 4 contract §9.9, D-116).

A dynamic grid moves its range around the price, like moving a DLMM position. Three modes:

- ``trailing``: as soon as the price is more than ``trailing_trigger_bps`` beyond either end;
- ``rebalance_on_exit``: once the price has stayed outside the range for
  ``exit_grace_seconds`` without coming back;
- ``schedule``: every ``schedule_minutes``, but only if the price is at least
  ``schedule_min_move_bps`` away from the range's (geometric) centre.

Every mode is limited by a cooldown (``cooldown_seconds`` since the last move) and a daily cap
(``max_rebalances_per_day``, counted per UTC day).

**Where to.** ``recentre`` keeps the range's width IN PERCENT: the new range is the old ratio
``hi / lo`` split evenly (geometrically) around the price, ``price ÷ √(hi/lo)`` to
``price × √(hi/lo)``, rounded outward to the tick. Arithmetic centring would make the range
narrower in percent above the price than below it.

Bin grids never move: shifting their bins is an edit of the saved grid (a reload).

Pure functions, no I/O; the runner persists what changes (``outside_since``,
``last_schedule_at``) and runs the move itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from app.core.money import round_computed_price_to_tick
from app.domain.enums import RoundingMode
from app.domain.models import MarketMeta
from app.grid.config import GridDynamic
from app.grid.numeric import BPS, grid_context, snap

__all__ = ["RebalanceDecision", "outside_since_after", "rebalance_due", "recentre"]

ONE = Decimal(1)


def outside_since_after(
    *, ref: Decimal, lo: Decimal, hi: Decimal, now: datetime, outside_since: datetime | None
) -> datetime | None:
    """``outside_since`` after one observation of ``ref``: set (to ``now``) when the price is
    outside ``[lo, hi]`` and it was not set yet, kept while it stays outside, cleared when the
    price is back inside (§9.9, ``rebalance_on_exit``)."""
    if lo <= ref <= hi:
        return None
    return outside_since or now


def recentre(ref: Decimal, lo: Decimal, hi: Decimal, meta: MarketMeta) -> tuple[Decimal, Decimal]:
    """The range ``lo``–``hi`` moved so it is centred (geometrically) on ``ref``, keeping its
    width in percent: ``ref ÷ √(hi/lo)`` rounded DOWN, ``ref × √(hi/lo)`` rounded UP."""
    with grid_context():
        q = hi / lo
        s = q.sqrt()
        a = ref / s
        b = ref * s
        new_lo = round_computed_price_to_tick(
            snap(a), meta.tick_size, RoundingMode.DOWN, max_sig_figs=meta.max_price_sig_figs
        )
        new_hi = round_computed_price_to_tick(
            snap(b), meta.tick_size, RoundingMode.UP, max_sig_figs=meta.max_price_sig_figs
        )
        return new_lo, new_hi


@dataclass(frozen=True)
class RebalanceDecision:
    due: bool  # a move should start now
    reason: Literal["trailing", "rebalance_on_exit", "schedule"] | None  # why it would be due
    blocked: Literal["cooldown", "daily_cap"] | None  # it would be due, but is blocked
    # The values to keep from now on (the runner persists them when they change):
    outside_since: datetime | None  # set when the price left the range, cleared when back
    last_schedule_at: datetime | None  # schedule mode: the last scheduled check


def rebalance_due(
    dynamic: GridDynamic,
    *,
    ref: Decimal,
    lo: Decimal,
    hi: Decimal,
    now: datetime,
    outside_since: datetime | None,
    last_schedule_at: datetime | None,
    last_rebalance_at: datetime | None,
    rebalances_today: int,
) -> RebalanceDecision:
    """Should the range move now? (see the module docstring).

    ``rebalances_today`` must already be the count for ``now``'s UTC day (0 on a new day)."""
    keep_outside = outside_since_after(ref=ref, lo=lo, hi=hi, now=now, outside_since=outside_since)
    keep_schedule = last_schedule_at
    reason: Literal["trailing", "rebalance_on_exit", "schedule"] | None = None
    with grid_context():
        if dynamic.mode == "trailing":
            t = dynamic.trailing_trigger_bps / BPS
            up = ONE + t
            top = hi * up
            down = ONE - t
            bottom = lo * down
            if ref > top or ref < bottom:
                reason = "trailing"
        elif dynamic.mode == "rebalance_on_exit":
            if keep_outside is not None and now - keep_outside >= timedelta(
                seconds=dynamic.exit_grace_seconds
            ):
                reason = "rebalance_on_exit"
        else:  # schedule
            if last_schedule_at is None:
                keep_schedule = now  # initialised when first seen (the grid was switched on)
            elif now >= last_schedule_at + timedelta(minutes=dynamic.schedule_minutes):
                keep_schedule = now
                prod = lo * hi
                c = prod.sqrt()
                diff = ref - c
                a = abs(diff)
                fr = a / c
                moved = fr * BPS
                if moved >= dynamic.schedule_min_move_bps:
                    reason = "schedule"
    if reason is None:
        return RebalanceDecision(False, None, None, keep_outside, keep_schedule)
    blocked: Literal["cooldown", "daily_cap"] | None = None
    if last_rebalance_at is not None and now - last_rebalance_at < timedelta(
        seconds=dynamic.cooldown_seconds
    ):
        blocked = "cooldown"
    elif rebalances_today >= dynamic.max_rebalances_per_day:
        blocked = "daily_cap"
    return RebalanceDecision(blocked is None, reason, blocked, keep_outside, keep_schedule)
