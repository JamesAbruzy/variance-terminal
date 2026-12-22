"""The grid runner's database side (Phase 4 contract §7, §9.7, §9.9, §9.13).

The runner's own tables, keyed by grid id:

- ``grid_runtime``: one row per grid: its ladder epoch and dynamic range, counters (cycles,
  realised PnL, fees, volume, funding), the stop-loss state, the last reference price;
- ``grid_epochs``: every ladder the grid has had, with its lowest rung (the stop is anchored
  to every ladder that still holds inventory, D-114);
- ``grid_rungs``: flags of rungs that need them (carry-over after a range move, parked
  take-profits, a backoff after refusals);
- ``grid_lots``: what each rung bought and still holds (FIFO, D-113);
- ``grid_fills_applied``: one marker per fill applied to the grid: the primary key makes
  application EXACTLY once, even across a crash;
- ``grid_funding``: one row per funding time.

Every write here is one transaction, and the runner swaps its memory only after it committed.
All database work is counted in a ``BusyCounter`` the replay harness waits for.

Nothing here decides anything: the runner computes, this module stores.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.money import computed_notional
from app.db.models import (
    FillRow,
    GridEpochRow,
    GridFillAppliedRow,
    GridFundingRow,
    GridLotRow,
    GridRungRow,
    GridRuntimeRow,
    OrderRow,
)
from app.domain.enums import Side, TradingMode
from app.orders.records import FillRecord, ManagedOrder, fill_from_row, order_from_row
from app.orders.store import BusyCounter
from app.orders.types import OrderPurpose
from app.strategies.grid.funding import GridFundingEntry
from app.strategies.grid.inventory import Lot, SellResult
from app.strategies.grid.rungs import RungKey

__all__ = [
    "AppliedFill",
    "EpochInfo",
    "FillChange",
    "FundingStored",
    "GridRuntime",
    "GridRuntimeMissing",
    "InventoryState",
    "LoadedGrid",
    "MarkedFill",
    "ResetDone",
    "RetaggedLot",
    "RungFlags",
    "RunnerStore",
]

ZERO = Decimal(0)
FUNDING_FILL_LOOKBACK = timedelta(hours=2)  # applied fills kept in memory for funding at T
RECENT_FILLS = 20


class GridRuntimeMissing(LookupError):
    """The grid's ``grid_runtime`` row is gone: the grid was deleted (its runtime rows go with
    it). The runner stops following it."""

    def __init__(self, grid_id: int) -> None:
        super().__init__(f"grid {grid_id} has no runtime row")
        self.grid_id = grid_id


@dataclass(frozen=True)
class GridRuntime:
    """A ``grid_runtime`` row in memory (replaced, never mutated)."""

    grid_id: int
    config_revision: int
    ladder_epoch: int = 0
    range_min: Decimal | None = None  # a dynamic grid's moved range; None = the config's
    range_max: Decimal | None = None
    rebalance_count: int = 0
    rebalance_day: str | None = None  # UTC date "YYYY-MM-DD" of rebalances_today
    rebalances_today: int = 0
    last_rebalance_at: datetime | None = None
    outside_since: datetime | None = None
    last_schedule_at: datetime | None = None
    last_move_error: str | None = None
    cycles: int = 0
    realized_pnl: Decimal = ZERO
    fees_paid: Decimal = ZERO
    volume_usd: Decimal = ZERO
    funding_usd: Decimal = ZERO
    funding_estimate_usd: Decimal = ZERO
    stop_state: str = "none"  # "none" | "exiting" | "hit"
    stop_price: Decimal | None = None
    stop_hit_at: datetime | None = None
    error: str | None = None
    last_ref_price: Decimal | None = None
    last_ref_at: datetime | None = None
    updated_at: datetime | None = None

    def replace(self, **changes: Any) -> GridRuntime:
        return dataclasses.replace(self, **changes)


_RUNTIME_FIELDS = tuple(f.name for f in dataclasses.fields(GridRuntime))


def _runtime_from_row(row: GridRuntimeRow) -> GridRuntime:
    return GridRuntime(**{name: getattr(row, name) for name in _RUNTIME_FIELDS})


@dataclass(frozen=True)
class EpochInfo:
    """A ``grid_epochs`` row: one ladder of the grid."""

    epoch: int
    config_revision: int
    range_min: Decimal | None
    range_max: Decimal | None
    lowest_rung_price: Decimal
    created_at: datetime


@dataclass(frozen=True)
class RungFlags:
    """A ``grid_rungs`` row: the stored flags of one rung (its phase is derived, §9.3).

    ``price`` / ``tp_price`` / ``size`` are the rung's SPEC as it bought: stored for a
    carry-over rung (an older ladder's rung that still holds inventory) and, since the Phase 4
    review round 2, for every rung that holds inventory. The spec a rung bought with must
    survive a restart: after one, the current ladder may not be rebuildable from the settings
    it was built with (a saved revision not applied yet, market rules changed while the engine
    was down), and a held rung priced from another ladder's rung by index would rest its
    take-profit at another rung's price, or have none at all."""

    epoch: int
    index: int
    price: Decimal | None = None  # the rung's bid price, take-profit and size (see above)
    tp_price: Decimal | None = None
    size: Decimal | None = None
    carry_over: bool = False
    parked: bool = False
    parked_at: datetime | None = None
    retry_after: datetime | None = None
    reject_streak: int = 0

    @property
    def key(self) -> RungKey:
        return (self.epoch, self.index)

    @property
    def has_spec(self) -> bool:
        return self.price is not None and self.tp_price is not None and self.size is not None

    def is_default(self) -> bool:
        """Nothing worth a row (the rung's lots are in ``grid_lots`` anyway)."""
        return (
            not self.carry_over
            and not self.parked
            and self.retry_after is None
            and self.reject_streak == 0
            and self.price is None
            and self.tp_price is None
            and self.size is None
        )

    def without_spec(self) -> RungFlags:
        return dataclasses.replace(self, price=None, tp_price=None, size=None)

    def replace(self, **changes: Any) -> RungFlags:
        return dataclasses.replace(self, **changes)


@dataclass(frozen=True)
class LoadedGrid:
    """Everything the runner reads at boot for one grid."""

    runtime: GridRuntime | None
    epochs: dict[int, EpochInfo]
    rungs: dict[RungKey, RungFlags]
    lots: list[Lot]  # open lots
    applied_by_order: dict[int, Decimal]  # order row id -> Σ applied fill size
    unapplied_fills: list[FillRecord]  # owned fills without a marker, oldest first
    unsettled_orders: list[ManagedOrder]  # closed orders whose fills are not all applied
    recent_fills: list[FillRecord]  # the grid's last 20 fills, newest first
    recent_applied: list[tuple[Side, Decimal, datetime]]  # applied fills of the last 2 h
    # Open lot id -> the ladder epoch its buy fill belonged to (the epoch it was BOUGHT on,
    # which a dust re-tag never changes); None for an adopted lot (no fill bought it). The
    # stop loss anchors each lot to the ladder it was bought on (D-114).
    lot_origins: dict[int, int | None] = field(default_factory=dict)
    # Every ladder epoch on which a bid of this grid ever filled.
    bought_epochs: frozenset[int] = frozenset()


@dataclass(frozen=True)
class InventoryState:
    """The grid's inventory as stored: what a fill's committed transaction left behind (the
    runner re-reads it when a commit's answer was lost, so memory matches the database)."""

    lots: list[Lot]  # open lots
    lot_origins: dict[int, int | None]
    applied_by_order: dict[int, Decimal]
    runtime: GridRuntime


@dataclass(frozen=True)
class FillChange:
    """What applying one fill changes (computed in memory by the runner, stored here)."""

    fill: FillRecord
    new_lot: Lot | None = None  # a buy: the lot it opens (its id is assigned on insert)
    lots: tuple[Lot, ...] = ()  # a sell: the lots it consumed, updated
    sell: SellResult | None = None
    carry_row: RungFlags | None = None  # a buy on an old-epoch rung: its carry-over row
    rung_updates: tuple[RungFlags, ...] = ()  # flags reset by the fill (streak, parked)
    rung_deletes: tuple[RungKey, ...] = ()  # rows no longer needed


@dataclass(frozen=True)
class AppliedFill:
    lot_id: int | None  # the new lot's id (a buy)
    cycle: bool  # a take-profit just completed: cycles + 1
    runtime: GridRuntime  # the runtime row after the fill


@dataclass(frozen=True)
class RetaggedLot:
    lot_id: int
    epoch: int
    index: int


@dataclass(frozen=True)
class FundingStored:
    """What ``record_funding`` left in the database: whether THIS call inserted the row, and the
    grid's funding totals as stored afterwards (in both cases: a retry of a write whose commit
    landed but reported an error finds the row and must still bring memory up to date)."""

    recorded: bool
    funding_usd: Decimal
    funding_estimate_usd: Decimal


@dataclass(frozen=True)
class MarkedFill:
    """An owned fill the paper reset marked applied without applying it (§9.13)."""

    fill_row_id: int
    order_row_id: int | None
    size: Decimal


@dataclass(frozen=True)
class ResetDone:
    """``reset_inventory``'s answer: the runtime row after the reset (None: no runtime row) and
    every owned fill it marked applied (a sell held back for good, a fill never applied)."""

    runtime: GridRuntime | None
    marked: tuple[MarkedFill, ...] = ()


class RunnerStore:
    """The grid runner's reads and writes. One per supervisor; every method is one
    transaction and is counted in ``busy`` (the replay harness's idle probe)."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        mode: TradingMode,
        busy: BusyCounter,
    ) -> None:
        self._sessionmaker = sessionmaker
        self.mode = TradingMode(mode)
        self.busy = busy

    # --- boot ------------------------------------------------------------------------------

    async def load(self, grid_id: int, now: datetime) -> LoadedGrid:
        async with self.busy.track(), self._sessionmaker() as session:
            runtime_row = await session.get(GridRuntimeRow, grid_id)
            epochs = {
                row.ladder_epoch: EpochInfo(
                    epoch=row.ladder_epoch,
                    config_revision=row.config_revision,
                    range_min=row.range_min,
                    range_max=row.range_max,
                    lowest_rung_price=row.lowest_rung_price,
                    created_at=row.created_at,
                )
                for row in (
                    await session.scalars(
                        select(GridEpochRow).where(GridEpochRow.grid_id == grid_id)
                    )
                ).all()
            }
            rungs = {
                (row.ladder_epoch, row.rung_index): RungFlags(
                    epoch=row.ladder_epoch,
                    index=row.rung_index,
                    price=row.price,
                    tp_price=row.tp_price,
                    size=row.size,
                    carry_over=bool(row.carry_over),
                    parked=bool(row.parked),
                    parked_at=row.parked_at,
                    retry_after=row.retry_after,
                    reject_streak=int(row.reject_streak or 0),
                )
                for row in (
                    await session.scalars(select(GridRungRow).where(GridRungRow.grid_id == grid_id))
                ).all()
            }
            lots = await _open_lots(session, grid_id)
            lot_origins = await _lot_origins(session, lots)
            bought_epochs = frozenset(
                int(epoch)
                for epoch in (
                    await session.scalars(
                        select(FillRow.ladder_epoch)
                        .where(
                            FillRow.grid_id == grid_id,
                            FillRow.mode == self.mode.value,
                            FillRow.purpose == OrderPurpose.BID.value,
                            FillRow.ladder_epoch.is_not(None),
                        )
                        .distinct()
                    )
                ).all()
                if epoch is not None
            )
            # Applied fills: per order, and the recent ones (funding needs the fills after a
            # funding time).
            applied_rows = (
                await session.execute(
                    select(FillRow.order_row_id, FillRow.side, FillRow.size, FillRow.ts)
                    .join(
                        GridFillAppliedRow,
                        (GridFillAppliedRow.fill_row_id == FillRow.id)
                        & (GridFillAppliedRow.grid_id == grid_id),
                    )
                    .order_by(FillRow.id)
                )
            ).all()
            applied_by_order: dict[int, Decimal] = {}
            recent_applied: list[tuple[Side, Decimal, datetime]] = []
            since = now - FUNDING_FILL_LOOKBACK
            for row in applied_rows:
                if row.order_row_id is not None:
                    applied_by_order[row.order_row_id] = (
                        applied_by_order.get(row.order_row_id, ZERO) + row.size
                    )
                if row.ts >= since:
                    recent_applied.append((Side(row.side), row.size, row.ts))
            applied_ids = select(GridFillAppliedRow.fill_row_id).where(
                GridFillAppliedRow.grid_id == grid_id
            )
            unapplied = [
                fill_from_row(row)
                for row in (
                    await session.scalars(
                        select(FillRow)
                        .where(
                            FillRow.grid_id == grid_id,
                            FillRow.mode == self.mode.value,
                            FillRow.id.not_in(applied_ids),
                        )
                        .order_by(FillRow.id)
                    )
                ).all()
            ]
            # Closed orders whose fills are not all applied (live ones are in the order
            # manager's memory; the runner reads those from there).
            unsettled: list[ManagedOrder] = []
            for row in (
                await session.scalars(
                    select(OrderRow).where(
                        OrderRow.grid_id == grid_id, OrderRow.mode == self.mode.value
                    )
                )
            ).all():
                if row.filled_size > applied_by_order.get(row.id, ZERO):
                    unsettled.append(order_from_row(row))
            recent = [
                fill_from_row(row)
                for row in (
                    await session.scalars(
                        select(FillRow)
                        .where(FillRow.grid_id == grid_id, FillRow.mode == self.mode.value)
                        .order_by(FillRow.id.desc())
                        .limit(RECENT_FILLS)
                    )
                ).all()
            ]
        return LoadedGrid(
            runtime=_runtime_from_row(runtime_row) if runtime_row is not None else None,
            epochs=epochs,
            rungs=rungs,
            lots=lots,
            applied_by_order=applied_by_order,
            unapplied_fills=unapplied,
            unsettled_orders=unsettled,
            recent_fills=recent,
            recent_applied=recent_applied,
            lot_origins=lot_origins,
            bought_epochs=bought_epochs,
        )

    async def inventory(self, grid_id: int) -> InventoryState:
        """The grid's open lots (with where each was bought), its applied fill size per order
        and its runtime row, as stored now (one read)."""
        async with self.busy.track(), self._sessionmaker() as session:
            runtime_row = await session.get(GridRuntimeRow, grid_id)
            if runtime_row is None:
                raise GridRuntimeMissing(grid_id)
            lots = await _open_lots(session, grid_id)
            origins = await _lot_origins(session, lots)
            applied_by_order: dict[int, Decimal] = {}
            rows = (
                await session.execute(
                    select(FillRow.order_row_id, FillRow.size).join(
                        GridFillAppliedRow,
                        (GridFillAppliedRow.fill_row_id == FillRow.id)
                        & (GridFillAppliedRow.grid_id == grid_id),
                    )
                )
            ).all()
            for row in rows:
                if row.order_row_id is not None:
                    applied_by_order[row.order_row_id] = (
                        applied_by_order.get(row.order_row_id, ZERO) + row.size
                    )
            return InventoryState(
                lots=lots,
                lot_origins=origins,
                applied_by_order=applied_by_order,
                runtime=_runtime_from_row(runtime_row),
            )

    async def create_runtime(self, grid_id: int, revision: int, now: datetime) -> GridRuntime:
        """The grid's ``grid_runtime`` row, created (epoch 0) when missing."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            row = await session.get(GridRuntimeRow, grid_id)
            if row is None:
                row = GridRuntimeRow(
                    grid_id=grid_id,
                    config_revision=revision,
                    ladder_epoch=0,
                    last_schedule_at=now,
                    updated_at=now,
                )
                session.add(row)
                await session.flush()
            return _runtime_from_row(row)

    async def ensure_epoch(self, grid_id: int, info: EpochInfo) -> EpochInfo:
        """The epoch's ``grid_epochs`` row, created when missing (the stored one wins)."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            row = await session.get(GridEpochRow, (grid_id, info.epoch))
            if row is None:
                session.add(_epoch_row(grid_id, info))
                return info
            return EpochInfo(
                epoch=row.ladder_epoch,
                config_revision=row.config_revision,
                range_min=row.range_min,
                range_max=row.range_max,
                lowest_rung_price=row.lowest_rung_price,
                created_at=row.created_at,
            )

    # --- fills -----------------------------------------------------------------------------

    async def apply_fill(
        self, grid_id: int, change: FillChange, now: datetime
    ) -> AppliedFill | None:
        """Apply one fill to the grid, exactly once, in ONE transaction (§9.7): the marker,
        the lots, the runtime counters (cycles included), and the carry-over and rung rows.
        None when the marker already exists (applied before: nothing changes; the runner then
        re-reads ``inventory``, because a commit whose answer was lost lands here on its
        retry and memory must catch up with what was stored)."""
        fill = change.fill
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            marker = await session.get(GridFillAppliedRow, (grid_id, fill.row_id))
            if marker is not None:
                return None  # applied before: nothing was written, nothing changes
            session.add(
                GridFillAppliedRow(grid_id=grid_id, fill_row_id=fill.row_id, applied_at=now)
            )
            runtime = await session.get(GridRuntimeRow, grid_id)
            if runtime is None:
                raise GridRuntimeMissing(grid_id)
            lot_id: int | None = None
            if change.new_lot is not None:
                lot_row = _lot_row(grid_id, change.new_lot)
                session.add(lot_row)
                await session.flush()
                lot_id = int(lot_row.id)
            for lot in change.lots:
                await _update_lot(session, lot, closed_at=fill.ts if lot.qty_open == 0 else None)
            cycle = False
            owner = fill.owner
            if change.sell is not None:
                runtime.realized_pnl = runtime.realized_pnl + change.sell.realized
            runtime.fees_paid = runtime.fees_paid + fill.fee
            runtime.volume_usd = runtime.volume_usd + _exact_product(fill.price, fill.size)
            if (
                owner is not None
                and owner.purpose == OrderPurpose.TAKE_PROFIT
                and fill.order_row_id is not None
            ):
                await session.flush()  # the new marker counts in the sum below
                cycle = await _take_profit_completed(session, grid_id, fill)
                if cycle:
                    runtime.cycles = runtime.cycles + 1
            if change.carry_row is not None:
                existing = await session.get(
                    GridRungRow, (grid_id, change.carry_row.epoch, change.carry_row.index)
                )
                if existing is None:
                    session.add(_rung_row(grid_id, change.carry_row, now))
                else:
                    _copy_rung(existing, change.carry_row, now)
            for flags in change.rung_updates:
                if flags.is_default():
                    await _delete_rung(session, grid_id, flags.key)  # nothing worth a row
                else:
                    await _upsert_rung(session, grid_id, flags, now)
            for epoch, index in change.rung_deletes:
                await session.execute(
                    delete(GridRungRow).where(
                        GridRungRow.grid_id == grid_id,
                        GridRungRow.ladder_epoch == epoch,
                        GridRungRow.rung_index == index,
                    )
                )
            runtime.updated_at = now
            await session.flush()
            return AppliedFill(lot_id=lot_id, cycle=cycle, runtime=_runtime_from_row(runtime))

    async def unapplied_fills(self, grid_id: int) -> list[FillRecord]:
        """The grid's owned fills without a marker, oldest first."""
        async with self.busy.track(), self._sessionmaker() as session:
            applied_ids = select(GridFillAppliedRow.fill_row_id).where(
                GridFillAppliedRow.grid_id == grid_id
            )
            rows = (
                await session.scalars(
                    select(FillRow)
                    .where(
                        FillRow.grid_id == grid_id,
                        FillRow.mode == self.mode.value,
                        FillRow.id.not_in(applied_ids),
                    )
                    .order_by(FillRow.id)
                )
            ).all()
        return [fill_from_row(row) for row in rows]

    async def is_applied(self, grid_id: int, fill_row_id: int) -> bool:
        async with self.busy.track(), self._sessionmaker() as session:
            return await session.get(GridFillAppliedRow, (grid_id, fill_row_id)) is not None

    async def order(self, row_id: int) -> ManagedOrder | None:
        async with self.busy.track(), self._sessionmaker() as session:
            row = await session.get(OrderRow, row_id)
            return order_from_row(row) if row is not None else None

    # --- runtime, rungs, epochs -------------------------------------------------------------

    async def update_runtime(
        self, grid_id: int, values: Mapping[str, Any], now: datetime
    ) -> GridRuntime:
        """Write some ``grid_runtime`` columns; returns the row after the write."""
        unknown = set(values) - set(_RUNTIME_FIELDS)
        if unknown:
            raise ValueError(f"unknown grid_runtime columns: {sorted(unknown)}")
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            runtime = await session.get(GridRuntimeRow, grid_id)
            if runtime is None:
                raise GridRuntimeMissing(grid_id)
            for name, value in values.items():
                setattr(runtime, name, value)
            runtime.updated_at = now
            await session.flush()
            return _runtime_from_row(runtime)

    async def save_rung(self, grid_id: int, flags: RungFlags, now: datetime) -> None:
        """Write a rung's flags; a rung whose flags are all default loses its row."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            if flags.is_default():
                await session.execute(
                    delete(GridRungRow).where(
                        GridRungRow.grid_id == grid_id,
                        GridRungRow.ladder_epoch == flags.epoch,
                        GridRungRow.rung_index == flags.index,
                    )
                )
                return
            await _upsert_rung(session, grid_id, flags, now)

    async def commit_epoch(
        self,
        grid_id: int,
        *,
        runtime_values: Mapping[str, Any],
        epoch: EpochInfo,
        carry_rows: Sequence[RungFlags],
        retagged: Sequence[RetaggedLot],
        dropped_rungs: Iterable[RungKey],
        now: datetime,
    ) -> GridRuntime:
        """A range move or a reload (§9.9 step 4), in ONE transaction: the runtime (new epoch,
        range, counters), the new ``grid_epochs`` row, the carry-over rows, lots re-tagged to
        the new ladder, and the rows of rungs that no longer need one."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            runtime = await session.get(GridRuntimeRow, grid_id)
            if runtime is None:
                raise GridRuntimeMissing(grid_id)
            for name, value in runtime_values.items():
                setattr(runtime, name, value)
            runtime.updated_at = now
            existing = await session.get(GridEpochRow, (grid_id, epoch.epoch))
            if existing is None:
                session.add(_epoch_row(grid_id, epoch))
            for epoch_index in dropped_rungs:
                await session.execute(
                    delete(GridRungRow).where(
                        GridRungRow.grid_id == grid_id,
                        GridRungRow.ladder_epoch == epoch_index[0],
                        GridRungRow.rung_index == epoch_index[1],
                    )
                )
            for flags in carry_rows:
                await _upsert_rung(session, grid_id, flags, now)
            for item in retagged:
                lot_row = await session.get(GridLotRow, item.lot_id)
                if lot_row is None or lot_row.grid_id != grid_id:
                    raise LookupError(f"grid {grid_id} has no lot {item.lot_id}")
                lot_row.ladder_epoch = item.epoch
                lot_row.rung_index = item.index
            await session.flush()
            return _runtime_from_row(runtime)

    async def record_funding(
        self, grid_id: int, entry: GridFundingEntry, now: datetime
    ) -> FundingStored:
        """One ``grid_funding`` row and the runtime total it adds to, exactly once per (grid,
        time). Returns the stored totals in BOTH cases: when the time was recorded before
        (``recorded=False``, e.g. a retry of a write whose commit landed but reported an error)
        the runner still copies them, so its memory never stays behind the database."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            runtime = await session.get(GridRuntimeRow, grid_id)
            if runtime is None:
                raise GridRuntimeMissing(grid_id)
            existing = await session.get(GridFundingRow, (grid_id, entry.funding_time))
            if existing is not None:
                return FundingStored(False, runtime.funding_usd, runtime.funding_estimate_usd)
            session.add(
                GridFundingRow(
                    grid_id=grid_id,
                    funding_time=entry.funding_time,
                    symbol=entry.symbol,
                    rate=entry.rate,
                    mark=entry.mark,
                    qty=entry.qty,
                    amount=entry.amount,
                    simulated=entry.simulated,
                    created_at=now,
                )
            )
            if entry.simulated:
                runtime.funding_usd = runtime.funding_usd + entry.amount
            else:
                runtime.funding_estimate_usd = runtime.funding_estimate_usd + entry.amount
            runtime.updated_at = now
            return FundingStored(True, runtime.funding_usd, runtime.funding_estimate_usd)

    async def reset_inventory(self, grid_id: int, now: datetime) -> ResetDone:
        """Paper reset (§9.13): delete the grid's lots, rung rows and funding; zero its
        counters; clear its stop state. The ladder epoch, ``grid_epochs`` and the applied-fill
        markers stay (old fills are never applied again).

        Every owned fill WITHOUT a marker gets one in the same transaction (Phase 4 review,
        round 2): a sell held back because its lot was missing could never fit once the lots
        are gone, so it kept its rung SETTLING and the grid paused by ``fills_missing`` for
        ever, across restarts too. The reset starts the grid from nothing; fills from before it
        belong to the inventory it deleted. The marked fills are returned so the runner's
        applied map follows."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            for table in (GridLotRow, GridRungRow, GridFundingRow):
                await session.execute(delete(table).where(table.grid_id == grid_id))
            runtime = await session.get(GridRuntimeRow, grid_id)
            if runtime is None:
                return ResetDone(None)
            applied_ids = select(GridFillAppliedRow.fill_row_id).where(
                GridFillAppliedRow.grid_id == grid_id
            )
            unmarked = (
                await session.scalars(
                    select(FillRow)
                    .where(
                        FillRow.grid_id == grid_id,
                        FillRow.mode == self.mode.value,
                        FillRow.id.not_in(applied_ids),
                    )
                    .order_by(FillRow.id)
                )
            ).all()
            marked: list[MarkedFill] = []
            for row in unmarked:
                session.add(GridFillAppliedRow(grid_id=grid_id, fill_row_id=row.id, applied_at=now))
                marked.append(MarkedFill(int(row.id), row.order_row_id, row.size))
            runtime.cycles = 0
            runtime.realized_pnl = ZERO
            runtime.fees_paid = ZERO
            runtime.volume_usd = ZERO
            runtime.funding_usd = ZERO
            runtime.funding_estimate_usd = ZERO
            runtime.stop_state = "none"
            runtime.stop_price = None
            runtime.stop_hit_at = None
            runtime.updated_at = now
            await session.flush()
            return ResetDone(_runtime_from_row(runtime), tuple(marked))

    async def mark_applied(self, grid_id: int, fill_row_id: int, now: datetime) -> bool:
        """Mark one owned fill applied WITHOUT applying it (a late fill of an order the paper
        reset already settled); False when it was marked before."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            if await session.get(GridFillAppliedRow, (grid_id, fill_row_id)) is not None:
                return False
            session.add(
                GridFillAppliedRow(grid_id=grid_id, fill_row_id=fill_row_id, applied_at=now)
            )
            return True

    async def adopt(
        self,
        grid_id: int,
        *,
        new_lot: Lot | None,
        shrunk: Sequence[Lot],
        now: datetime,
        rung: RungFlags | None = None,
    ) -> int | None:
        """Adopt a position (§9.13) in one transaction: insert the adopted lot (and the spec
        row of the rung it joins, ``rung``), or shrink the given lots (no PnL). Returns the new
        lot's id."""
        async with self.busy.track(), self._sessionmaker() as session, session.begin():
            lot_id: int | None = None
            if new_lot is not None:
                row = _lot_row(grid_id, new_lot)
                session.add(row)
                await session.flush()
                lot_id = int(row.id)
            for lot in shrunk:
                await _update_lot(session, lot, closed_at=now if lot.qty_open == 0 else None)
            if rung is not None and not rung.is_default():
                await _upsert_rung(session, grid_id, rung, now)
            runtime = await session.get(GridRuntimeRow, grid_id)
            if runtime is not None:
                runtime.updated_at = now
            return lot_id

    async def others_traded(
        self,
        grid_id: int,
        *,
        venue: str,
        account: str,
        symbols: Sequence[str],
        since: datetime | None,
    ) -> bool:
        """Has any fill on (this mode, ``venue``, ``account``, one of ``symbols``) since
        ``since`` (the paper account's reset; None: ever) NOT been this grid's? Then the
        account's position history on that market is not this grid's alone (adoption cannot
        price a missing quantity exactly from the ledger, §9.13)."""
        if not symbols:
            return False
        async with self.busy.track(), self._sessionmaker() as session:
            query = select(FillRow.id).where(
                FillRow.mode == self.mode.value,
                FillRow.venue == venue,
                FillRow.account == account,
                FillRow.symbol.in_(list(symbols)),
                (FillRow.grid_id.is_(None)) | (FillRow.grid_id != grid_id),
            )
            if since is not None:
                query = query.where(FillRow.received_at >= since)
            return (await session.scalars(query.limit(1))).first() is not None

    async def traded_symbols(self, *, venue: str, account: str) -> list[str]:
        """Every symbol with a fill on (this mode, ``venue``, ``account``)."""
        async with self.busy.track(), self._sessionmaker() as session:
            rows = await session.scalars(
                select(FillRow.symbol)
                .where(
                    FillRow.mode == self.mode.value,
                    FillRow.venue == venue,
                    FillRow.account == account,
                )
                .distinct()
            )
            return [str(symbol) for symbol in rows.all()]


# --------------------------------------------------------------------------- helpers


def _exact_product(a: Decimal, b: Decimal) -> Decimal:
    return computed_notional(a, b)


async def _take_profit_completed(session: AsyncSession, grid_id: int, fill: FillRecord) -> bool:
    """True when the grid's applied fills of the fill's order now add up to the order's size
    for the FIRST time (this fill crossed it): a completed cycle, counted exactly once."""
    order = await session.get(OrderRow, fill.order_row_id)
    if order is None:
        return False
    sizes = (
        await session.scalars(
            select(FillRow.size)
            .join(
                GridFillAppliedRow,
                (GridFillAppliedRow.fill_row_id == FillRow.id)
                & (GridFillAppliedRow.grid_id == grid_id),
            )
            .where(FillRow.order_row_id == order.id)
        )
    ).all()
    total = ZERO
    for size in sizes:
        total = total + size
    before = total - fill.size
    return before < order.size <= total


async def _open_lots(session: AsyncSession, grid_id: int) -> list[Lot]:
    return [
        _lot_from_row(row)
        for row in (
            await session.scalars(
                select(GridLotRow)
                .where(GridLotRow.grid_id == grid_id, GridLotRow.closed_at.is_(None))
                .order_by(GridLotRow.id)
            )
        ).all()
        if row.qty_open is not None and row.qty_open > 0
    ]


async def _lot_origins(session: AsyncSession, lots: Sequence[Lot]) -> dict[int, int | None]:
    """Lot id -> the ladder epoch of the bid fill that bought it (its owner columns, which
    never change); None for an adopted lot. A lot whose fill row is missing keeps the epoch it
    is tagged on (fail safe: the old behaviour)."""
    fill_ids = [lot.fill_row_id for lot in lots if lot.fill_row_id is not None]
    epochs: dict[int, int | None] = {}
    if fill_ids:
        rows = (
            await session.execute(
                select(FillRow.id, FillRow.ladder_epoch).where(FillRow.id.in_(fill_ids))
            )
        ).all()
        epochs = {int(row.id): row.ladder_epoch for row in rows}
    origins: dict[int, int | None] = {}
    for lot in lots:
        if lot.fill_row_id is None:
            origins[lot.id] = None
            continue
        epoch = epochs.get(lot.fill_row_id)
        origins[lot.id] = int(epoch) if epoch is not None else lot.ladder_epoch
    return origins


def _lot_from_row(row: GridLotRow) -> Lot:
    return Lot(
        id=int(row.id),
        ladder_epoch=int(row.ladder_epoch),
        rung_index=int(row.rung_index),
        fill_row_id=row.fill_row_id,
        adopted=bool(row.adopted),
        qty=row.qty if row.qty is not None else ZERO,
        qty_open=row.qty_open if row.qty_open is not None else ZERO,
        price=row.price if row.price is not None else ZERO,
        fee=row.fee if row.fee is not None else ZERO,
        fee_open=row.fee_open if row.fee_open is not None else ZERO,
        opened_at=row.opened_at,  # type: ignore[arg-type]
    )


def _lot_row(grid_id: int, lot: Lot) -> GridLotRow:
    return GridLotRow(
        grid_id=grid_id,
        ladder_epoch=lot.ladder_epoch,
        rung_index=lot.rung_index,
        fill_row_id=lot.fill_row_id,
        adopted=lot.adopted,
        qty=lot.qty,
        qty_open=lot.qty_open,
        price=lot.price,
        fee=lot.fee,
        fee_open=lot.fee_open,
        opened_at=lot.opened_at,
        closed_at=None,
    )


async def _update_lot(session: AsyncSession, lot: Lot, *, closed_at: datetime | None) -> None:
    row = await session.get(GridLotRow, lot.id)
    if row is None:
        raise LookupError(f"lot {lot.id} not found")
    row.qty_open = lot.qty_open
    row.fee_open = lot.fee_open
    row.ladder_epoch = lot.ladder_epoch
    row.rung_index = lot.rung_index
    if closed_at is not None:
        row.closed_at = closed_at


def _epoch_row(grid_id: int, info: EpochInfo) -> GridEpochRow:
    return GridEpochRow(
        grid_id=grid_id,
        ladder_epoch=info.epoch,
        config_revision=info.config_revision,
        range_min=info.range_min,
        range_max=info.range_max,
        lowest_rung_price=info.lowest_rung_price,
        created_at=info.created_at,
    )


def _rung_row(grid_id: int, flags: RungFlags, now: datetime) -> GridRungRow:
    row = GridRungRow(grid_id=grid_id, ladder_epoch=flags.epoch, rung_index=flags.index)
    _copy_rung(row, flags, now)
    return row


def _copy_rung(row: GridRungRow, flags: RungFlags, now: datetime) -> None:
    row.price = flags.price
    row.tp_price = flags.tp_price
    row.size = flags.size
    row.carry_over = flags.carry_over
    row.parked = flags.parked
    row.parked_at = flags.parked_at
    row.retry_after = flags.retry_after
    row.reject_streak = flags.reject_streak
    row.updated_at = now


async def _delete_rung(session: AsyncSession, grid_id: int, key: RungKey) -> None:
    await session.execute(
        delete(GridRungRow).where(
            GridRungRow.grid_id == grid_id,
            GridRungRow.ladder_epoch == key[0],
            GridRungRow.rung_index == key[1],
        )
    )


async def _upsert_rung(
    session: AsyncSession, grid_id: int, flags: RungFlags, now: datetime
) -> None:
    row = await session.get(GridRungRow, (grid_id, flags.epoch, flags.index))
    if row is None:
        session.add(_rung_row(grid_id, flags, now))
    else:
        _copy_rung(row, flags, now)
