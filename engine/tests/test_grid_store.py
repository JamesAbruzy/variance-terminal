"""The grids repository (app/grid/store.py) on a scratch SQLite file (Phase 3 contract §9.4;
Phase 4 contract §9.13: the switch, the status, the stop loss's end, delete with its runtime
rows)."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from grid_helpers import bin_config, grid_config, grid_config_json
from helpers import START_TIME, create_schema, sqlite_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import make_engine, make_sessionmaker
from app.grid.config import GridConfig
from app.grid.status import GRID_STATUS_MEANINGS, GridStatus
from app.grid.store import (
    GridConflict,
    GridIdentityChanged,
    GridNotFound,
    GridRowInvalid,
    abort_stop_exit,
    count_grids,
    create_grid,
    delete_grid,
    finish_stop_loss,
    get_grid,
    grid_label,
    list_grids,
    set_enabled,
    set_status,
    update_grid,
)

LATER = START_TIME + timedelta(minutes=5)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "grids.db"
    create_schema(path)
    return path


@pytest.fixture
async def sessionmaker(db_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(sqlite_url(db_path))
    yield make_sessionmaker(engine)
    await engine.dispose()


def row(db_path: Path, grid_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute("SELECT * FROM grids WHERE id = ?", (grid_id,)).fetchone()
        return dict(found)
    finally:
        conn.close()


async def test_create_get_list_and_count(sessionmaker: Any, db_path: Path) -> None:
    assert await list_grids(sessionmaker) == []
    assert await count_grids(sessionmaker) == 0
    first = await create_grid(sessionmaker, grid_config(), START_TIME)
    second = await create_grid(sessionmaker, bin_config("110.3", 10, -5, 5), START_TIME)
    assert (first.id, first.revision, first.status, first.enabled) == (
        1,
        1,
        GridStatus.STOPPED,
        False,
    )
    assert first.created_at == first.updated_at == START_TIME
    assert await get_grid(sessionmaker, 1) == first
    assert [g.id for g in await list_grids(sessionmaker)] == [1, 2]
    assert await count_grids(sessionmaker) == 2
    assert await grid_label(sessionmaker, 2) == ("lighter", "SOL-PERP")
    stored = row(db_path, 2)
    assert (stored["status"], stored["enabled"], stored["config_version"], stored["revision"]) == (
        "stopped",
        0,
        1,
        1,
    )
    assert second.config.grid_type == "bin"


async def test_identity_columns_agree_with_the_config(sessionmaker: Any, db_path: Path) -> None:
    config = grid_config(symbol="LIT/USDC", market_type="spot", grid_type="static")
    record = await create_grid(sessionmaker, config, START_TIME)
    stored = row(db_path, record.id)
    assert (
        stored["venue"],
        stored["account"],
        stored["symbol"],
        stored["market_type"],
        stored["grid_type"],
    ) == (
        config.venue.value,
        config.account,
        config.symbol,
        config.market_type.value,
        config.grid_type,
    )


async def test_decimals_come_back_exactly(sessionmaker: Any, db_path: Path) -> None:
    # Money is a string inside the JSON column, never a float (D-004): "110.30" stays
    # "110.30" on SQLite, where a Numeric column would read back 110.2999999...
    data = grid_config_json(
        range={"min_price": "104.150", "max_price": "110.30"}, total_usd="500.00"
    )
    record = await create_grid(sessionmaker, GridConfig.model_validate(data), START_TIME)
    raw = row(db_path, record.id)["config"]
    assert '"110.30"' in raw and '"104.150"' in raw and '"500.00"' in raw
    again = await get_grid(sessionmaker, record.id)
    assert again.config.model_dump(mode="json") == data
    assert str(again.config.total_usd) == "500.00"


async def test_update_with_the_right_and_the_wrong_revision(sessionmaker: Any) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    changed = grid_config(
        take_profit_bps="12.5",
        grid_type="dynamic",
        dynamic={
            "mode": "trailing",
            "trailing_trigger_bps": "50",
            "exit_grace_seconds": 300,
            "schedule_minutes": 240,
            "schedule_min_move_bps": "100",
            "cooldown_seconds": 600,
            "max_rebalances_per_day": 12,
        },
    )
    updated = await update_grid(sessionmaker, record.id, 1, changed, LATER)
    assert (updated.revision, updated.updated_at, updated.created_at) == (2, LATER, START_TIME)
    assert updated.config == changed  # the grid type may change
    with pytest.raises(GridConflict) as conflict:
        await update_grid(sessionmaker, record.id, 1, grid_config(), LATER)
    assert conflict.value.current_revision == 2
    assert str(conflict.value) == (
        "Grid 1 was changed in another tab or window (it is now at revision 2). Reload it "
        "before saving."
    )
    assert (await get_grid(sessionmaker, record.id)).config == changed  # nothing overwritten
    with pytest.raises(GridNotFound, match=r"Grid 99 does not exist\."):
        await update_grid(sessionmaker, 99, 1, grid_config(), LATER)


@pytest.mark.parametrize(
    "changes",
    [
        {"venue": "hyperliquid"},
        {"symbol": "ETH-PERP"},
        {"symbol": "LIT/USDC", "market_type": "spot"},
    ],
)
async def test_identity_cannot_change(sessionmaker: Any, changes: dict[str, Any]) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    with pytest.raises(GridIdentityChanged):
        await update_grid(sessionmaker, record.id, 1, grid_config(**changes), LATER)
    assert (await get_grid(sessionmaker, record.id)).revision == 1


async def test_delete(sessionmaker: Any) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    await delete_grid(sessionmaker, record.id)
    assert await count_grids(sessionmaker) == 0
    with pytest.raises(GridNotFound):
        await delete_grid(sessionmaker, record.id)
    with pytest.raises(GridNotFound):
        await get_grid(sessionmaker, record.id)
    with pytest.raises(GridNotFound):
        await grid_label(sessionmaker, record.id)


async def test_a_deleted_grids_id_is_never_reused(sessionmaker: Any) -> None:
    # SQLite without AUTOINCREMENT hands out max(id) + 1, so deleting the newest grid and
    # creating another would reuse its id, and the new grid would inherit the deleted one's
    # browser draft, event log and (from Phase 4) orders and fills.
    first = await create_grid(sessionmaker, grid_config(), START_TIME)
    second = await create_grid(sessionmaker, grid_config(), START_TIME)
    await delete_grid(sessionmaker, second.id)
    third = await create_grid(sessionmaker, grid_config(), START_TIME)
    assert (first.id, second.id, third.id) == (1, 2, 3)
    await delete_grid(sessionmaker, third.id)
    await delete_grid(sessionmaker, first.id)
    assert (await create_grid(sessionmaker, grid_config(), START_TIME)).id == 4


async def test_a_row_that_no_longer_validates_is_refused(sessionmaker: Any, db_path: Path) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    conn = sqlite3.connect(db_path)
    try:
        bad = '{"schema_version": 1, "total_usd": 500.5}'  # a float, and most keys missing
        conn.execute("UPDATE grids SET config = ? WHERE id = ?", (bad, record.id))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(GridRowInvalid) as caught:
        await get_grid(sessionmaker, record.id)
    assert caught.value.grid_id == record.id
    assert "500.5" not in str(caught.value)  # never echo stored values
    with pytest.raises(GridRowInvalid):
        await list_grids(sessionmaker)
    # The identity columns are still readable, so the row can be named and deleted.
    assert await grid_label(sessionmaker, record.id) == ("lighter", "SOL-PERP")
    await delete_grid(sessionmaker, record.id)


async def test_identity_columns_that_disagree_are_refused(sessionmaker: Any, db_path: Path) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE grids SET symbol = 'ETH-PERP' WHERE id = ?", (record.id,))
        conn.execute("UPDATE grids SET status = 'running' WHERE id = ?", (record.id,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(GridRowInvalid, match="identity columns"):
        await get_grid(sessionmaker, record.id)


async def test_an_unknown_status_is_refused(sessionmaker: Any, db_path: Path) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE grids SET status = 'exploded' WHERE id = ?", (record.id,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(GridRowInvalid, match="unknown status"):
        await get_grid(sessionmaker, record.id)


# --------------------------------------------------------------------------- Phase 4 additions


def runtime_row(db_path: Path, grid_id: int) -> dict[str, Any] | None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute("SELECT * FROM grid_runtime WHERE grid_id = ?", (grid_id,)).fetchone()
        return dict(found) if found is not None else None
    finally:
        conn.close()


def add_runtime(db_path: Path, grid_id: int, **values: Any) -> None:
    columns = {"grid_id": grid_id, "config_revision": 1, **values}
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    conn = sqlite3.connect(db_path)
    try:
        sql = f"INSERT INTO grid_runtime ({names}) VALUES ({marks})"  # noqa: S608 - test names
        conn.execute(sql, tuple(columns.values()))
        conn.commit()
    finally:
        conn.close()


def test_the_stopped_sentence_no_longer_mentions_phase_4() -> None:
    assert GRID_STATUS_MEANINGS[GridStatus.STOPPED] == "Switched off: no orders."


async def test_set_enabled_switches_on_and_clears_a_finished_stop(
    sessionmaker: Any, db_path: Path
) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    add_runtime(
        db_path, record.id, stop_state="hit", error="boom", outside_since="2026-10-11 12:00:00"
    )
    switched = await set_enabled(sessionmaker, record.id, True, LATER)
    assert switched.enabled
    assert (switched.revision, switched.updated_at) == (1, START_TIME)  # not a config change
    runtime = runtime_row(db_path, record.id)
    assert runtime is not None
    assert (runtime["stop_state"], runtime["error"]) == ("none", None)
    assert runtime["last_schedule_at"] is not None
    # A switched-off grid did not watch the price: an exit seen before is forgotten (review,
    # round 2: a stale one moved a rebalance-on-exit range almost at once).
    assert runtime["outside_since"] is None
    off = await set_enabled(sessionmaker, record.id, False, LATER)
    assert not off.enabled
    with pytest.raises(GridNotFound):
        await set_enabled(sessionmaker, 99, True, LATER)


async def test_set_status(sessionmaker: Any) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    await set_status(sessionmaker, record.id, GridStatus.RUNNING, LATER)
    assert (await get_grid(sessionmaker, record.id)).status == GridStatus.RUNNING
    with pytest.raises(GridNotFound):
        await set_status(sessionmaker, 99, GridStatus.RUNNING, LATER)


async def test_finish_stop_loss_and_abort_stop_exit_are_one_transaction(
    sessionmaker: Any, db_path: Path
) -> None:
    record = await create_grid(sessionmaker, grid_config(), START_TIME)
    await set_enabled(sessionmaker, record.id, True, LATER)
    # A grid that never ran has no runtime row: nothing is written at all.
    with pytest.raises(LookupError):
        await finish_stop_loss(sessionmaker, record.id, LATER)
    assert (await get_grid(sessionmaker, record.id)).enabled
    add_runtime(db_path, record.id, stop_state="exiting")
    await finish_stop_loss(sessionmaker, record.id, LATER)
    done = await get_grid(sessionmaker, record.id)
    assert (done.enabled, done.status) == (False, GridStatus.STOP_LOSS_HIT)
    runtime = runtime_row(db_path, record.id)
    assert runtime is not None and runtime["stop_state"] == "hit"
    assert runtime["stop_hit_at"] is not None

    other = await create_grid(sessionmaker, grid_config(), START_TIME)
    await set_enabled(sessionmaker, other.id, True, LATER)
    add_runtime(db_path, other.id, stop_state="exiting")
    await abort_stop_exit(sessionmaker, other.id, LATER)
    aborted = await get_grid(sessionmaker, other.id)
    assert (aborted.enabled, aborted.status) == (False, GridStatus.STOPPED)  # status unchanged
    runtime = runtime_row(db_path, other.id)
    assert runtime is not None and runtime["stop_state"] == "hit"
    with pytest.raises(GridNotFound):
        await abort_stop_exit(sessionmaker, 99, LATER)


async def test_delete_also_deletes_the_grids_runtime_rows(sessionmaker: Any, db_path: Path) -> None:
    keep = await create_grid(sessionmaker, grid_config(), START_TIME)
    gone = await create_grid(sessionmaker, grid_config(), START_TIME)
    conn = sqlite3.connect(db_path)
    try:
        for grid_id in (keep.id, gone.id):
            conn.execute(
                "INSERT INTO grid_runtime (grid_id, config_revision) VALUES (?, 1)", (grid_id,)
            )
            conn.execute(
                "INSERT INTO grid_epochs (grid_id, ladder_epoch, config_revision, "
                "lowest_rung_price, created_at) VALUES (?, 0, 1, '100', '2026-10-11 12:00:00')",
                (grid_id,),
            )
            conn.execute(
                "INSERT INTO grid_rungs (grid_id, ladder_epoch, rung_index, carry_over, parked) "
                "VALUES (?, 0, 1, 1, 0)",
                (grid_id,),
            )
            conn.execute(
                "INSERT INTO grid_lots (grid_id, ladder_epoch, rung_index, adopted, qty, qty_open) "
                "VALUES (?, 0, 1, 0, '1', '1')",
                (grid_id,),
            )
            conn.execute(
                "INSERT INTO grid_fills_applied (grid_id, fill_row_id) VALUES (?, ?)",
                (grid_id, grid_id),
            )
            conn.execute(
                "INSERT INTO grid_funding (grid_id, funding_time, simulated) "
                "VALUES (?, '2026-10-11 12:00:00', 1)",
                (grid_id,),
            )
        conn.commit()
    finally:
        conn.close()
    await delete_grid(sessionmaker, gone.id)
    conn = sqlite3.connect(db_path)
    try:
        for table in (
            "grid_runtime",
            "grid_epochs",
            "grid_rungs",
            "grid_lots",
            "grid_fills_applied",
            "grid_funding",
        ):
            ids = [r[0] for r in conn.execute(f"SELECT grid_id FROM {table}").fetchall()]  # noqa: S608
            assert ids == [keep.id], table
    finally:
        conn.close()
