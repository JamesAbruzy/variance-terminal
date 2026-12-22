"""What the API shows about a running grid (Phase 4 contract §9.14, §11.3, §11.4).

``GridRuntimeSummary`` is one grid row of the list page (and the ``grids_runtime`` WebSocket
message); ``GridRuntimeDetail`` adds the rungs, the live orders and the latest fills for the
editor. The control layer's API returns them as they are.

Money and sizes are decimal STRINGS on the wire (``ExactDecimalStr``: the same plain-notation
wire format as ``DecimalStr``). The float fingerprint is left out on purpose: these values are
the engine's own exact arithmetic (a bin ladder's rung price can be a long binary fraction such
as 135.408115386962890625, D-094/D-105), and a display model must never fail on them.
Amounts are shown without trailing zeros ("3.21", not "3.210000000000"); the average entry is
shown with the market tick's decimals ("105.320").
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.domain.types import ExactDecimalStr, UtcDatetime
from app.grid.numeric import canon
from app.grid.status import GridStatus
from app.orders.records import FillRecord, ManagedOrder
from app.strategies.grid.rungs import RungPhase
from app.strategies.grid.status import RunnerMode

__all__ = [
    "FillOut",
    "GridRuntimeDetail",
    "GridRuntimeSummary",
    "OrderOut",
    "RungRuntime",
    "display_amount",
    "empty_summary",
    "fill_out",
    "order_out",
]


def display_amount(value: Decimal) -> Decimal:
    """``value`` without trailing fractional zeros (exactly the same number)."""
    return Decimal(canon(value))


class _SnapshotModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class OrderOut(_SnapshotModel):
    """One order (§11.4 ``OrderOut``)."""

    venue: str
    account: str
    mode: str
    symbol: str
    client_id: str
    venue_order_id: str | None
    side: str
    price: ExactDecimalStr | None
    size: ExactDecimalStr
    filled_size: ExactDecimalStr
    avg_fill_price: ExactDecimalStr | None
    state: str
    time_in_force: str
    post_only: bool
    reduce_only: bool
    reject_reason: str | None
    grid_id: int | None
    purpose: str
    ladder_epoch: int | None
    rung_index: int | None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    closed_at: UtcDatetime | None
    unknown_outcome: bool
    cancel_requested: bool
    cancel_reason: str | None


class FillOut(_SnapshotModel):
    """One fill (§11.4 ``FillOut``)."""

    venue: str
    account: str
    mode: str
    symbol: str
    fill_id: str
    client_id: str | None
    side: str
    price: ExactDecimalStr
    size: ExactDecimalStr
    fee: ExactDecimalStr
    fee_asset: str
    liquidity: str
    grid_id: int | None
    purpose: str | None
    rung_index: int | None
    ts: UtcDatetime


class GridRuntimeSummary(_SnapshotModel):
    """One grid's live figures (§11.3). Zeros and nulls for a grid that never ran."""

    status: GridStatus
    status_reason: str | None
    mode: RunnerMode
    open_orders: int
    rest_cap: int | None
    bids_live: int
    exits_live: int
    parked_exits: int
    settling_rungs: int
    inventory_size: ExactDecimalStr
    inventory_cost_usd: ExactDecimalStr
    inventory_value_usd: ExactDecimalStr | None  # None without a reference price
    avg_entry: ExactDecimalStr | None  # None when nothing is held
    realised_pnl_usd: ExactDecimalStr
    unrealised_pnl_usd: ExactDecimalStr | None  # None without a reference price
    open_lot_fees_usd: ExactDecimalStr
    fees_usd: ExactDecimalStr
    funding_usd: ExactDecimalStr
    funding_estimate_usd: ExactDecimalStr
    funding_simulated: bool
    cycles: int
    volume_usd: ExactDecimalStr
    rebalance_count: int
    ladder_epoch: int
    range_min: ExactDecimalStr | None
    range_max: ExactDecimalStr | None
    dust_size: ExactDecimalStr
    stop_price: ExactDecimalStr | None
    stop_state: Literal["none", "exiting", "hit"]
    ref_price: ExactDecimalStr | None
    updated_at: UtcDatetime | None


class RungRuntime(_SnapshotModel):
    """One rung of the current ladder or a carry-over rung (§11.3)."""

    ladder_epoch: int
    index: int
    price: ExactDecimalStr
    tp_price: ExactDecimalStr
    size: ExactDecimalStr
    notional_usd: ExactDecimalStr
    phase: RungPhase
    in_plan: bool
    held: ExactDecimalStr
    parked: bool
    carry_over: bool
    retry_after: UtcDatetime | None
    bid: OrderOut | None
    exit: OrderOut | None


class GridRuntimeDetail(_SnapshotModel):
    grid_id: int
    summary: GridRuntimeSummary
    rungs: tuple[RungRuntime, ...]
    carry_over: tuple[RungRuntime, ...]
    orders: tuple[OrderOut, ...]  # live
    fills: tuple[FillOut, ...]  # the last 20, newest first


def order_out(order: ManagedOrder) -> OrderOut:
    owner = order.owner
    return OrderOut(
        venue=order.venue.value,
        account=order.account,
        mode=order.mode.value,
        symbol=order.symbol,
        client_id=order.client_id,
        venue_order_id=order.venue_order_id,
        side=order.side.value,
        price=order.price,
        size=order.size,
        filled_size=order.filled_size,
        avg_fill_price=order.avg_fill_price,
        state=order.state.value,
        time_in_force=order.time_in_force.value,
        post_only=order.post_only,
        reduce_only=order.reduce_only,
        reject_reason=order.reject_reason,
        grid_id=owner.grid_id,
        purpose=owner.purpose.value,
        ladder_epoch=owner.ladder_epoch,
        rung_index=owner.rung_index,
        created_at=order.created_at,
        updated_at=order.updated_at,
        closed_at=order.closed_at,
        unknown_outcome=order.live and order.unknown_since is not None,
        cancel_requested=order.cancel_requested_at is not None,
        cancel_reason=order.cancel_reason.value if order.cancel_reason else None,
    )


def fill_out(fill: FillRecord) -> FillOut:
    owner = fill.owner
    return FillOut(
        venue=fill.venue.value,
        account=fill.account,
        mode=fill.mode.value,
        symbol=fill.symbol,
        fill_id=fill.fill_id,
        client_id=fill.client_id,
        side=fill.side.value,
        price=fill.price,
        size=fill.size,
        fee=fill.fee,
        fee_asset=fill.fee_asset,
        liquidity=fill.liquidity.value,
        grid_id=owner.grid_id if owner else None,
        purpose=owner.purpose.value if owner else None,
        rung_index=owner.rung_index if owner else None,
        ts=fill.ts,
    )


ZERO = Decimal(0)


def empty_summary(
    *,
    status: GridStatus = GridStatus.STOPPED,
    updated_at: datetime | None = None,
    funding_simulated: bool = False,
) -> GridRuntimeSummary:
    """The summary of a grid that never ran (zeros and nulls)."""
    return GridRuntimeSummary(
        status=status,
        status_reason=None,
        mode=RunnerMode.STOPPED,
        open_orders=0,
        rest_cap=None,
        bids_live=0,
        exits_live=0,
        parked_exits=0,
        settling_rungs=0,
        inventory_size=ZERO,
        inventory_cost_usd=ZERO,
        inventory_value_usd=None,
        avg_entry=None,
        realised_pnl_usd=ZERO,
        unrealised_pnl_usd=None,
        open_lot_fees_usd=ZERO,
        fees_usd=ZERO,
        funding_usd=ZERO,
        funding_estimate_usd=ZERO,
        funding_simulated=funding_simulated,
        cycles=0,
        volume_usd=ZERO,
        rebalance_count=0,
        ladder_epoch=0,
        range_min=None,
        range_max=None,
        dust_size=ZERO,
        stop_price=None,
        stop_state="none",
        ref_price=None,
        updated_at=updated_at,
    )
