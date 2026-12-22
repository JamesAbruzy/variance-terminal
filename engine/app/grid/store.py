"""The grids repository: create, read, update and delete saved grids (Phase 3 contract §9.4,
Phase 4 contract §9.13).

Saving a grid here only writes a row. It never places, amends or cancels an order: the grid
runner (``app.strategies.grid``) does that, and only for a grid switched on in an armed
engine. A new grid is stored ``stopped`` and switched off.

Phase 4 adds the runner's writes that must change ``grids`` and ``grid_runtime`` TOGETHER, each
in one transaction (so a crash can never leave one without the other):

- ``set_enabled``: the ON switch (switching on also clears a finished stop loss and an error);
- ``set_status``: the status column, written only when it changes;
- ``finish_stop_loss``: the stop exit is done: ``stop_state = hit``, switched off, status
  ``stop_loss_hit``;
- ``abort_stop_exit``: switched off during a stop exit: ``stop_state = hit``, switched off.

``delete_grid`` also deletes the grid's runtime rows (lots, rungs, epochs, applied-fill markers,
funding); its order and fill history stays.

Rules (DECISIONS D-085):

- ``config`` holds ``GridConfig.model_dump(mode="json")``: every decimal a string, so it
  reads back exactly ("110.30" stays "110.30").
- The identity columns (venue, account, symbol, market type, grid type) are written from the
  same validated config, in ``_identity`` only, so they can never disagree with it.
- An update names the revision it was based on. ``update_grid`` runs ONE
  ``UPDATE ... WHERE id = :id AND revision = :revision``: if another tab saved first, nothing
  is written and ``GridConflict`` says which revision the grid is at now.
- A grid's venue, account, symbol and market type never change (``GridIdentityChanged``).
- A row whose config no longer validates raises ``GridRowInvalid`` (the API answers 500 and
  logs the grid id); it is never silently skipped or "repaired".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    GridEpochRow,
    GridFillAppliedRow,
    GridFundingRow,
    GridLotRow,
    GridRow,
    GridRungRow,
    GridRuntimeRow,
)
from app.grid.config import SCHEMA_VERSION, GridConfig
from app.grid.status import GridStatus

__all__ = [
    "GridConflict",
    "GridIdentityChanged",
    "GridNotFound",
    "GridRecord",
    "GridRowInvalid",
    "abort_stop_exit",
    "count_grids",
    "create_grid",
    "delete_grid",
    "finish_stop_loss",
    "get_grid",
    "grid_label",
    "list_grids",
    "set_enabled",
    "set_status",
    "update_grid",
]

# The grid runner's tables, keyed by grid id (Phase 4 contract §7): deleted with the grid.
_RUNTIME_TABLES = (
    GridRuntimeRow,
    GridEpochRow,
    GridRungRow,
    GridLotRow,
    GridFillAppliedRow,
    GridFundingRow,
)

Sessionmaker = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class GridRecord:
    """A saved grid, as the API returns it."""

    id: int
    revision: int
    status: GridStatus
    enabled: bool
    created_at: datetime
    updated_at: datetime
    config: GridConfig


class GridNotFound(LookupError):
    def __init__(self, grid_id: int) -> None:
        super().__init__(f"Grid {grid_id} does not exist.")
        self.grid_id = grid_id


class GridConflict(Exception):
    """The grid was saved by someone else (another tab) since the caller read it."""

    def __init__(self, grid_id: int, current_revision: int) -> None:
        super().__init__(
            f"Grid {grid_id} was changed in another tab or window (it is now at revision "
            f"{current_revision}). Reload it before saving."
        )
        self.grid_id = grid_id
        self.current_revision = current_revision


class GridIdentityChanged(ValueError):
    """An update tried to change the grid's venue, account, symbol or market type."""

    def __init__(self) -> None:
        super().__init__(
            "A grid's venue, account, symbol and market type cannot change. Create a new grid "
            "instead."
        )


class GridRowInvalid(Exception):
    """A stored row no longer validates (a hand-edited database, or a schema bug)."""

    def __init__(self, grid_id: int, reason: str) -> None:
        super().__init__(f"Grid {grid_id} has a stored configuration that is not valid: {reason}")
        self.grid_id = grid_id


def _identity(config: GridConfig) -> dict[str, Any]:
    """The identity columns, from the validated config: the ONE place they are written."""
    return {
        "venue": config.venue.value,
        "account": config.account,
        "symbol": config.symbol,
        "market_type": config.market_type.value,
        "grid_type": config.grid_type,
    }


def _identity_key(config: GridConfig) -> tuple[str, str, str, str]:
    """What may never change on update (the grid type may: static <-> dynamic <-> bin)."""
    return (config.venue.value, config.account, config.symbol, config.market_type.value)


def _record(row: GridRow) -> GridRecord:
    try:
        config = GridConfig.model_validate(row.config)
    except ValidationError as exc:
        # Pydantic's messages can quote the stored values: keep only the error count.
        raise GridRowInvalid(row.id, f"{exc.error_count()} validation error(s)") from None
    try:
        status = GridStatus(row.status)
    except ValueError:
        raise GridRowInvalid(row.id, f"unknown status {row.status!r}") from None
    if _identity(config) != {
        "venue": row.venue,
        "account": row.account,
        "symbol": row.symbol,
        "market_type": row.market_type,
        "grid_type": row.grid_type,
    }:
        raise GridRowInvalid(row.id, "the identity columns disagree with the config")
    return GridRecord(
        id=row.id,
        revision=row.revision,
        status=status,
        enabled=row.enabled,
        created_at=row.created_at,
        updated_at=row.updated_at,
        config=config,
    )


async def list_grids(sessionmaker: Sessionmaker) -> list[GridRecord]:
    """Every saved grid, by id ascending."""
    async with sessionmaker() as session:
        rows = (await session.scalars(select(GridRow).order_by(GridRow.id))).all()
    return [_record(row) for row in rows]


async def get_grid(sessionmaker: Sessionmaker, grid_id: int) -> GridRecord:
    async with sessionmaker() as session:
        row = await session.get(GridRow, grid_id)
    if row is None:
        raise GridNotFound(grid_id)
    return _record(row)


async def grid_label(sessionmaker: Sessionmaker, grid_id: int) -> tuple[str, str]:
    """(venue, symbol) of a grid from its identity columns, without validating its config:
    enough to name it in a log line, even when its config no longer validates."""
    async with sessionmaker() as session:
        row = (
            await session.execute(
                select(GridRow.venue, GridRow.symbol).where(GridRow.id == grid_id)
            )
        ).first()
    if row is None:
        raise GridNotFound(grid_id)
    return str(row.venue), str(row.symbol)


async def create_grid(sessionmaker: Sessionmaker, config: GridConfig, now: datetime) -> GridRecord:
    """Store a new grid: revision 1, stopped, switched off."""
    row = GridRow(
        **_identity(config),
        status=GridStatus.STOPPED.value,
        enabled=False,
        config=config.model_dump(mode="json"),
        config_version=SCHEMA_VERSION,
        revision=1,
        created_at=now,
        updated_at=now,
    )
    async with sessionmaker() as session:
        session.add(row)
        await session.commit()
    return _record(row)


async def update_grid(
    sessionmaker: Sessionmaker, grid_id: int, revision: int, config: GridConfig, now: datetime
) -> GridRecord:
    """Replace a grid's config if it is still at ``revision``; the revision goes up by one.

    Raises GridNotFound, GridIdentityChanged (venue, account, symbol or market type differ)
    or GridConflict (someone saved first: nothing is written)."""
    async with sessionmaker() as session:
        current = await session.get(GridRow, grid_id)
        if current is None:
            raise GridNotFound(grid_id)
        if _identity_key(_record(current).config) != _identity_key(config):
            raise GridIdentityChanged()
        if current.revision != revision:
            raise GridConflict(grid_id, current.revision)
        # One conditional UPDATE: if another writer bumped the revision since the read above,
        # it matches no row and nothing is overwritten.
        result = await session.execute(
            update(GridRow)
            .where(GridRow.id == grid_id, GridRow.revision == revision)
            .values(
                **_identity(config),
                config=config.model_dump(mode="json"),
                config_version=SCHEMA_VERSION,
                revision=revision + 1,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            await session.rollback()
            latest = await session.get(GridRow, grid_id, populate_existing=True)
            if latest is None:
                raise GridNotFound(grid_id)
            raise GridConflict(grid_id, latest.revision)
        await session.commit()
    return await get_grid(sessionmaker, grid_id)


async def delete_grid(sessionmaker: Sessionmaker, grid_id: int) -> None:
    """Delete a grid and, in the same transaction, its runtime rows (``grid_runtime``,
    ``grid_epochs``, ``grid_rungs``, ``grid_lots``, ``grid_fills_applied``, ``grid_funding``).
    The order and fill history stays.

    Whether a grid may be deleted (switched off, no open orders, no unsettled fills, the
    inventory question) is the API's and the grid supervisor's job (``delete_check``); this
    only writes. No foreign key is relied on: every dependent row is deleted here (D-102)."""
    async with sessionmaker() as session:
        result = await session.execute(delete(GridRow).where(GridRow.id == grid_id))
        if result.rowcount != 1:  # type: ignore[attr-defined]
            await session.rollback()
            raise GridNotFound(grid_id)
        for table in _RUNTIME_TABLES:
            await session.execute(delete(table).where(table.grid_id == grid_id))
        await session.commit()


async def set_enabled(
    sessionmaker: Sessionmaker, grid_id: int, enabled: bool, now: datetime
) -> GridRecord:
    """Switch a grid on or off, in one transaction across ``grids`` and ``grid_runtime``.

    Switching ON is the operator's explicit restart: a finished stop loss (``stop_state =
    hit``) and a stored error are cleared in the same transaction, a dynamic grid's schedule
    restarts from now, and a rebalance-on-exit grid forgets when the price last left its range
    (a switched-off grid does not watch the price, so that time is stale). Switching OFF writes
    only the switch (the runner cancels the orders and writes the status). The config's
    revision and ``updated_at`` do not change."""
    async with sessionmaker() as session:
        result = await session.execute(
            update(GridRow)
            .where(GridRow.id == grid_id)
            .values(enabled=enabled)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            await session.rollback()
            raise GridNotFound(grid_id)
        if enabled:
            runtime = await session.get(GridRuntimeRow, grid_id)
            if runtime is not None:
                if runtime.stop_state == "hit":
                    runtime.stop_state = "none"
                runtime.error = None
                runtime.last_schedule_at = now
                runtime.outside_since = None
                runtime.updated_at = now
        await session.commit()
    return await get_grid(sessionmaker, grid_id)


async def set_status(
    sessionmaker: Sessionmaker, grid_id: int, status: GridStatus, now: datetime
) -> None:
    """Write the status column (the runner calls this only when the status changes)."""
    async with sessionmaker() as session:
        result = await session.execute(
            update(GridRow)
            .where(GridRow.id == grid_id)
            .values(status=GridStatus(status).value)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            await session.rollback()
            raise GridNotFound(grid_id)
        runtime = await session.get(GridRuntimeRow, grid_id)
        if runtime is not None:
            runtime.updated_at = now
        await session.commit()


async def finish_stop_loss(sessionmaker: Sessionmaker, grid_id: int, now: datetime) -> None:
    """The stop exit is done (§9.8): ``stop_state = hit``, the grid switched OFF and its status
    ``stop_loss_hit``, in ONE transaction, so a crash can never leave a grid switched on with
    a finished stop (it would bid again) or off with the exit still pending."""
    await _stop_and_switch_off(sessionmaker, grid_id, now, status=GridStatus.STOP_LOSS_HIT)


async def abort_stop_exit(sessionmaker: Sessionmaker, grid_id: int, now: datetime) -> None:
    """The grid was switched off during its stop exit: ``stop_state = hit`` and switched OFF in
    one transaction (what is left of the inventory stays on the account)."""
    await _stop_and_switch_off(sessionmaker, grid_id, now, status=None)


async def _stop_and_switch_off(
    sessionmaker: Sessionmaker, grid_id: int, now: datetime, *, status: GridStatus | None
) -> None:
    values: dict[str, Any] = {"enabled": False}
    if status is not None:
        values["status"] = status.value
    async with sessionmaker() as session:
        result = await session.execute(
            update(GridRow)
            .where(GridRow.id == grid_id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            await session.rollback()
            raise GridNotFound(grid_id)
        runtime = await session.get(GridRuntimeRow, grid_id)
        if runtime is None:
            await session.rollback()
            raise LookupError(f"Grid {grid_id} has no runtime row: it never ran.")
        runtime.stop_state = "hit"
        if runtime.stop_hit_at is None:
            runtime.stop_hit_at = now
        runtime.updated_at = now
        await session.commit()


async def count_grids(sessionmaker: Sessionmaker) -> int:
    async with sessionmaker() as session:
        return int(await session.scalar(select(func.count()).select_from(GridRow)) or 0)
