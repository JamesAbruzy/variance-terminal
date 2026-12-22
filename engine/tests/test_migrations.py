"""Alembic: upgrade creates the schema, it matches the models, and downgrade removes it.

These tests are synchronous on purpose: alembic/env.py calls ``asyncio.run`` itself, which
cannot run inside an already-running event loop.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from helpers import ENGINE_DIR, TEST_PASSWORD_HASH, FakeClock, login, query_db, sqlite_url
from sqlalchemy import create_engine
from starlette.testclient import TestClient

from app.core.config import Settings
from app.db.base import Base
from app.main import create_app


def alembic_config(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    # env.py reads DATABASE_URL through Settings, exactly like a real run. It builds Settings
    # without _env_file=None, so it relies on conftest's autouse fixture having switched the
    # repo-root .env off (a bad value there must not fail these tests).
    assert Settings.model_config["env_file"] is None
    monkeypatch.setenv("DATABASE_URL", sqlite_url(db_path))
    config = Config(str(ENGINE_DIR / "alembic.ini"))
    config.set_main_option("script_location", (ENGINE_DIR / "alembic").as_posix())
    config.attributes["configure_logger"] = False  # keep pytest's log capture intact
    return config


# Every table migration 0004 creates (ARCHITECTURE Part 5 §7).
PHASE4_TABLES = (
    "client_id_counters",
    "orders",
    "fills",
    "position_snapshots",
    "balance_snapshots",
    "reconcile_runs",
    "reconcile_mismatches",
    "grid_runtime",
    "grid_epochs",
    "grid_rungs",
    "grid_lots",
    "grid_fills_applied",
    "grid_funding",
    "engine_runs",
    "engine_settings",
    "paper_accounts",
    "paper_balances",
    "paper_positions",
    "paper_orders",
    "paper_fills",
    "paper_funding",
    "paper_markets",
)
# The tables with an autoincrement id: SQLite must never reuse one (D-098).
AUTOINCREMENT_TABLES = (
    "orders",
    "fills",
    "reconcile_runs",
    "reconcile_mismatches",
    "grid_lots",
    "engine_runs",
    "paper_funding",
)


def column_names(db_path: Path, table: str) -> list[str]:
    return [row[1] for row in query_db(db_path, f"PRAGMA table_info({table})")]


def table_names(db_path: Path) -> set[str]:
    rows = query_db(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")
    return {row[0] for row in rows}


def index_names(db_path: Path) -> set[str]:
    rows = query_db(db_path, "SELECT name FROM sqlite_master WHERE type = 'index'")
    return {row[0] for row in rows if not row[0].startswith("sqlite_autoindex")}


def test_upgrade_then_downgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "nested" / "dir" / "migrate.db"  # env.py creates missing folders
    config = alembic_config(db_path, monkeypatch)

    command.upgrade(config, "head")
    assert {"sessions", "event_log", "grids", "alembic_version"} <= table_names(db_path)
    assert set(PHASE4_TABLES) <= table_names(db_path)
    assert query_db(db_path, "SELECT version_num FROM alembic_version") == [("0004",)]
    assert {"ix_sessions_expires_at", "ix_event_log_ts"} <= index_names(db_path)
    assert "pw_fingerprint" in column_names(db_path, "sessions")

    command.downgrade(config, "base")
    remaining = table_names(db_path)
    assert "sessions" not in remaining
    assert "event_log" not in remaining
    assert "grids" not in remaining
    assert not set(PHASE4_TABLES) & remaining
    assert query_db(db_path, "SELECT COUNT(*) FROM alembic_version") == [(0,)]


def test_0002_adds_fingerprint_and_signs_everyone_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "step.db"
    config = alembic_config(db_path, monkeypatch)
    command.upgrade(config, "0001")
    assert "pw_fingerprint" not in column_names(db_path, "sessions")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO sessions (token_hash, created_at, last_seen_at, expires_at) "
            "VALUES ('h', '2026-10-09 12:00:00', '2026-10-09 12:00:00', '2026-10-10 00:00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    command.upgrade(config, "0002")
    # Old sessions cannot be matched to a password, so the upgrade removes them.
    assert query_db(db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]
    assert "pw_fingerprint" in column_names(db_path, "sessions")
    assert {"ix_sessions_expires_at"} <= index_names(db_path)  # kept by the table copy

    command.downgrade(config, "0001")
    assert "pw_fingerprint" not in column_names(db_path, "sessions")
    assert query_db(db_path, "SELECT version_num FROM alembic_version") == [("0001",)]


def test_0003_adds_and_drops_the_grids_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "grids.db"
    config = alembic_config(db_path, monkeypatch)
    command.upgrade(config, "0002")
    assert "grids" not in table_names(db_path)
    command.upgrade(config, "0003")
    assert "grids" in table_names(db_path)
    assert column_names(db_path, "grids") == [
        "id",
        "venue",
        "account",
        "symbol",
        "market_type",
        "grid_type",
        "status",
        "enabled",
        "config",
        "config_version",
        "revision",
        "created_at",
        "updated_at",
    ]
    conn = sqlite3.connect(db_path)
    try:
        # The defaults the contract fixes: a new row is "stopped" and switched off.
        conn.execute(
            "INSERT INTO grids (venue, account, symbol, market_type, grid_type, config, "
            "config_version, revision, created_at, updated_at) VALUES ('lighter', 'main', "
            "'SOL-PERP', 'perp', 'static', '{}', 1, 1, '2026-10-11 09:00:00', "
            "'2026-10-11 09:00:00')"
        )
        conn.commit()
    finally:
        conn.close()
    assert query_db(db_path, "SELECT status, enabled FROM grids") == [("stopped", 0)]
    # Ids are never reused on SQLite either: AUTOINCREMENT, so a deleted grid's id (and its
    # draft, event log, orders and fills) never passes to a new grid.
    ddl = query_db(db_path, "SELECT sql FROM sqlite_master WHERE name = 'grids'")[0][0]
    assert "AUTOINCREMENT" in ddl
    conn = sqlite3.connect(db_path)
    try:
        insert = (
            "INSERT INTO grids (venue, account, symbol, market_type, grid_type, config, "
            "config_version, revision, created_at, updated_at) VALUES ('lighter', 'main', "
            "'SOL-PERP', 'perp', 'static', '{}', 1, 1, '2026-10-11 09:00:00', "
            "'2026-10-11 09:00:00')"
        )
        conn.execute("DELETE FROM grids")
        conn.execute(insert)
        conn.commit()
    finally:
        conn.close()
    assert query_db(db_path, "SELECT id FROM grids") == [(2,)]
    command.downgrade(config, "0002")
    assert "grids" not in table_names(db_path)
    assert {"sessions", "event_log"} <= table_names(db_path)
    assert query_db(db_path, "SELECT version_num FROM alembic_version") == [("0002",)]


def test_0004_adds_and_drops_every_phase4_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "phase4.db"
    config = alembic_config(db_path, monkeypatch)
    command.upgrade(config, "0003")
    assert not set(PHASE4_TABLES) & table_names(db_path)
    command.upgrade(config, "0004")
    assert set(PHASE4_TABLES) <= table_names(db_path)
    ddl = dict(query_db(db_path, "SELECT name, sql FROM sqlite_master WHERE type = 'table'"))
    for table in AUTOINCREMENT_TABLES:
        assert "AUTOINCREMENT" in ddl[table], table
    assert {
        "ix_orders_mode_venue_account_state",
        "ix_orders_grid_id",
        "ix_orders_mode_venue_account_venue_order_id",
        "ix_fills_grid_id",
        "ix_fills_ts",
        "ix_fills_mode_venue_account_venue_order_id",
        "ix_reconcile_runs_started_at",
        "ix_reconcile_mismatches_resolved_at",
        "ix_reconcile_mismatches_venue_account_key",
        "ix_grid_lots_grid_id_closed_at",
        "ix_engine_runs_started_at",
        "ix_paper_orders_venue_account_client_id",
        "ix_paper_orders_venue_account_state",
    } <= index_names(db_path)
    # Money columns are TEXT (D-004), and the defaults the contract fixes hold for a raw insert.
    columns = {row[1]: row[2] for row in query_db(db_path, "PRAGMA table_info(orders)")}
    assert columns["price"] == "TEXT" and columns["size"] == "TEXT"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO grid_runtime (grid_id, config_revision) VALUES (7, 1)")
        conn.commit()
    finally:
        conn.close()
    assert query_db(
        db_path,
        "SELECT ladder_epoch, cycles, realized_pnl, fees_paid, stop_state FROM grid_runtime",
    ) == [(0, 0, "0", "0", "none")]
    command.downgrade(config, "0003")
    assert not set(PHASE4_TABLES) & table_names(db_path)
    assert {"sessions", "event_log", "grids"} <= table_names(db_path)
    assert query_db(db_path, "SELECT version_num FROM alembic_version") == [("0003",)]


def test_migration_matches_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "compare.db"
    command.upgrade(alembic_config(db_path, monkeypatch), "head")
    engine = create_engine(sqlite_url(db_path, driver="pysqlite"))
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn, opts={"compare_type": True})
            diff = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()
    assert diff == []


def test_offline_sql_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command.upgrade(alembic_config(tmp_path / "unused.db", monkeypatch), "head", sql=True)
    sql = capsys.readouterr().out
    assert "CREATE TABLE sessions" in sql
    assert "CREATE TABLE event_log" in sql
    assert "CREATE TABLE grids" in sql
    for table in PHASE4_TABLES:
        assert f"CREATE TABLE {table} " in sql, table


def test_app_works_on_migrated_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "app.db"
    command.upgrade(alembic_config(db_path, monkeypatch), "head")
    settings = Settings(
        _env_file=None, database_url=sqlite_url(db_path), operator_password_hash=TEST_PASSWORD_HASH
    )
    with TestClient(create_app(settings, clock=FakeClock())) as client:
        assert login(client).status_code == 204
        assert client.get("/api/auth/me").status_code == 200
    rows = query_db(db_path, "SELECT message FROM event_log ORDER BY id")
    assert rows[0] == ("Engine started (DISARMED, mode=paper, version=0.1.0)",)
