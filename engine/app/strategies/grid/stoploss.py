"""The grid stop loss: where it sits and when it fires (Phase 4 contract §9.8, D-114).

**Where.** ``stop_loss_bps`` is measured below the lowest rung of a ladder. A dynamic grid gets
a new ladder (a new "epoch") every time it re-centres; if the stop only followed the newest
ladder, a trailing grid in a downtrend would move its stop down with every move and never stop
out on the inventory it bought higher up. So the stop is the HIGHEST of:

- the current ladder's stop, and
- the stop of every older ladder that still holds inventory

(each ladder's lowest rung is stored in ``grid_epochs``), always with the current setting.

**When.** It fires when the reference price (book mid, else ticker, else the newest recent
print) is at or below the stop. A single print at or below it fires only when the best bid
confirms it (within 10 bps above the stop): one stray trade on a thin market should not sell a
whole position, a confirmed one should.

It is checked only while the grid has exposure (inventory, unsettled buys, or a live bid), in
every mode where that can be: ACTIVE, REBALANCING, ERROR and OBSERVE (the runner decides).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal

from app.domain.models import Trade
from app.grid.numeric import BPS, grid_context

__all__ = ["CONFIRM_BPS", "StopPriceUnknown", "epoch_stop", "grid_stop_price", "stop_triggered"]

ONE = Decimal(1)
CONFIRM_BPS = Decimal(10)  # a print fires the stop only with the best bid this close above it


class StopPriceUnknown(LookupError):
    """``GridSupervisor.stop_check`` could not tell whether new settings would fire the stop at
    once: the grid holds something and there is no live price to compare the stop with. The
    API asks the operator to confirm (fail closed), it never reads this as "would not fire"."""


def epoch_stop(lowest_rung_price: Decimal, stop_loss_bps: Decimal) -> Decimal:
    """``lowest_rung_price × (1 − stop_loss_bps / 10000)``, unrounded (it is only compared)."""
    with grid_context():
        f = stop_loss_bps / BPS
        m = ONE - f
        return lowest_rung_price * m


def grid_stop_price(
    current_lowest: Decimal | None,
    lowest_of_epochs_with_lots: Iterable[Decimal],
    stop_loss_bps: Decimal | None,
) -> Decimal | None:
    """The grid's stop: the MAX of ``epoch_stop`` over the current ladder's lowest rung and the
    lowest rung of every older ladder that still holds open lots. None when the grid has no
    stop loss, or no ladder to measure from."""
    if stop_loss_bps is None:
        return None
    lows = list(lowest_of_epochs_with_lots)
    if current_lowest is not None:
        lows.append(current_lowest)
    if not lows:
        return None
    return max(epoch_stop(low, stop_loss_bps) for low in lows)


def stop_triggered(
    stop: Decimal | None,
    ref: Decimal | None,
    best_bid: Decimal | None,
    recent_prints: Sequence[Trade],
    *,
    has_exposure: bool,
) -> bool:
    """Has the stop fired? (see the module docstring)

    ``recent_prints`` are the prints received in the last ``stop_print_lookback_s`` (2 s)."""
    if stop is None or not has_exposure:
        return False
    if ref is not None and ref <= stop:
        return True
    if best_bid is None:
        return False
    with grid_context():
        f = CONFIRM_BPS / BPS
        k = ONE + f
        confirm = stop * k
    return best_bid <= confirm and any(trade.price <= stop for trade in recent_prints)
