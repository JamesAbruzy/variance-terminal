"""Database helpers: UTCDateTime, ensure_sqlite_dir, sessions helpers and log_event."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from helpers import START_TIME, TEST_PASSWORD_HASH, create_schema, query_db, sqlite_url
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.sessions import (
    create_session,
    delete_session,
    get_valid_session,
    hash_token,
    password_fingerprint,
    purge_expired_sessions,
)
from app.db.event_log import log_event
from app.db.models import EventLogRow, SessionRow
from app.db.session import _stop_once, ensure_sqlite_dir, make_engine, make_sessionmaker

IDLE = timedelta(minutes=60)
TTL = timedelta(hours=12)
FP = password_fingerprint(TEST_PASSWORD_HASH)  # the configured password's tag
assert FP is not None


@pytest.fixture
async def sessionmaker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    db_path = tmp_path / "db.sqlite3"
    create_schema(db_path)
    engine = make_engine(sqlite_url(db_path))
    yield make_sessionmaker(engine)
    await engine.dispose()


# --------------------------------------------------------------------------- UTCDateTime


async def test_datetimes_come_back_aware_utc(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    plus_five = timezone(timedelta(hours=5))
    local = datetime(2026, 10, 9, 17, 0, 0, tzinfo=plus_five)  # = 12:00 UTC
    async with sessionmaker() as db:
        db.add(EventLogRow(ts=local, level="info", source="engine", message="m"))
        await db.commit()
    async with sessionmaker() as db:
        row = (await db.execute(select(EventLogRow))).scalar_one()
    assert row.ts == datetime(2026, 10, 9, 12, 0, 0, tzinfo=UTC)
    assert row.ts.tzinfo is not None
    assert row.ts.utcoffset() == timedelta(0)


async def test_naive_datetime_is_refused(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as db:
        db.add(EventLogRow(ts=datetime(2026, 10, 9, 12), level="info", source="x", message="m"))
        with pytest.raises(StatementError, match="naive datetime"):
            await db.commit()


# --------------------------------------------------------------------------- hidden parameters


async def test_database_errors_hide_query_values(tmp_path: Path) -> None:
    # Database error texts end up in logged tracebacks; with the values hidden, a failing
    # session lookup cannot write the token hash into the log (SECURITY.md section 4).
    engine = make_engine(sqlite_url(tmp_path / "no-tables.db"))  # nothing migrated
    try:
        assert engine.sync_engine.hide_parameters is True
        token_hash = hash_token("known-test-token")
        async with make_sessionmaker(engine)() as db:
            with pytest.raises(OperationalError) as exc:
                await db.execute(select(SessionRow).where(SessionRow.token_hash == token_hash))
        assert token_hash not in str(exc.value)
        assert "SQL parameters hidden" in str(exc.value)
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------- aiosqlite stop/close
# SQLAlchemy terminates a connection whose call was cancelled (the kill switch's 2 s intent
# timeout cancels a write waiting on SQLite's lock): a shielded close() plus, being cancelled
# itself, a stop() that ends the connection's worker thread. aiosqlite 0.22.1's close() then
# queued a SECOND stop behind the first and awaited it for ever, so the event loop's shutdown
# hung (the flaky teardown hang of test_api_engine's kill-under-lock test).


async def _aiosqlite_connection(path: Path) -> Any:
    import aiosqlite

    inner = await aiosqlite.connect(path)
    _stop_once(SimpleNamespace(_connection=inner))  # as the engine's connect hook does
    return inner


async def _finishes(task: asyncio.Task[Any], timeout_s: float = 5.0) -> bool:
    """Did ``task`` finish within ``timeout_s``? Cancelled again when not, so a regression fails
    this test instead of hanging the test session's event loop."""
    done, _ = await asyncio.wait({task}, timeout=timeout_s)
    if task not in done:
        task.cancel()
        await asyncio.wait({task}, timeout=timeout_s)
        return False
    return True


async def test_a_close_cancelled_after_a_force_close_never_hangs(tmp_path: Path) -> None:
    inner = await _aiosqlite_connection(tmp_path / "x.sqlite3")
    busy = threading.Event()
    inner._tx.put_nowait((None, busy.wait))  # the worker thread is busy (a write on a lock)
    closing = asyncio.create_task(inner.close())  # SQLAlchemy's shielded graceful close
    await asyncio.sleep(0)  # its close() is queued behind the busy call
    inner.stop()  # SQLAlchemy's force close: the sentinel that ends the worker thread
    closing.cancel()  # the event loop's shutdown cancels every task once
    await asyncio.sleep(0)
    busy.set()
    assert await _finishes(closing), "close() waited for a stop the worker thread never runs"
    assert closing.cancelled()


async def test_a_close_after_a_force_close_returns(tmp_path: Path) -> None:
    inner = await _aiosqlite_connection(tmp_path / "x.sqlite3")
    inner.stop()  # the force close came first
    assert await _finishes(asyncio.create_task(inner.close()))
    assert inner.stop() is None  # nothing left to wait for


async def test_a_normal_close_still_closes(tmp_path: Path) -> None:
    inner = await _aiosqlite_connection(tmp_path / "x.sqlite3")
    await inner.execute("CREATE TABLE t (x INTEGER)")
    assert await _finishes(asyncio.create_task(inner.close()))
    assert inner._connection is None


async def test_the_engines_sqlite_connections_stop_once(tmp_path: Path) -> None:
    engine = make_engine(sqlite_url(tmp_path / "db.sqlite3"))
    try:
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            assert type(raw.driver_connection).__name__ == "StopOnceConnection"
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------- ensure_sqlite_dir


def test_ensure_sqlite_dir_creates_parent(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "terminal.db"
    ensure_sqlite_dir(sqlite_url(target))
    assert target.parent.is_dir()
    assert not target.exists()  # only the folder; SQLite creates the file


def test_ensure_sqlite_dir_ignores_other_databases(tmp_path: Path) -> None:
    ensure_sqlite_dir("postgresql+asyncpg://u:p@db:5432/terminal")
    ensure_sqlite_dir("sqlite+aiosqlite:///:memory:")
    ensure_sqlite_dir("sqlite+aiosqlite://")


# --------------------------------------------------------------------------- sessions


async def test_session_lifecycle(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as db:
        token, row = await create_session(
            db,
            now=START_TIME,
            ttl=TTL,
            client_ip="127.0.0.1",
            user_agent="u" * 400,
            pw_fingerprint=FP,
        )
        await db.commit()
    assert row.token_hash == hash_token(token)
    assert row.user_agent == "u" * 255  # truncated to the column size
    assert row.expires_at == START_TIME + TTL

    async with sessionmaker() as db:
        found = await get_valid_session(
            db,
            token,
            now=START_TIME + timedelta(minutes=30),
            idle=IDLE,
            touch=True,
            pw_fingerprint=FP,
        )
        await db.commit()
    assert found is not None
    assert found.last_seen_at == START_TIME + timedelta(minutes=30)

    async with sessionmaker() as db:
        assert (
            await get_valid_session(
                db, None, now=START_TIME, idle=IDLE, touch=True, pw_fingerprint=FP
            )
            is None
        )
        assert (
            await get_valid_session(
                db, "nope", now=START_TIME, idle=IDLE, touch=True, pw_fingerprint=FP
            )
            is None
        )
        assert await delete_session(db, token) is True
        assert await delete_session(db, token) is False
        assert await delete_session(db, None) is False
        await db.commit()


async def test_touch_false_keeps_last_seen(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as db:
        token, _ = await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        await db.commit()
    async with sessionmaker() as db:
        later = START_TIME + timedelta(minutes=10)
        found = await get_valid_session(
            db, token, now=later, idle=IDLE, touch=False, pw_fingerprint=FP
        )
        await db.commit()
    assert found is not None
    assert found.last_seen_at == START_TIME


async def test_expired_session_is_deleted_on_discovery(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with sessionmaker() as db:
        token, _ = await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        await db.commit()
    async with sessionmaker() as db:
        idle_out = START_TIME + IDLE  # exactly 60 minutes idle is already too long
        assert (
            await get_valid_session(
                db, token, now=idle_out, idle=IDLE, touch=True, pw_fingerprint=FP
            )
            is None
        )
        await db.commit()
    async with sessionmaker() as db:
        assert (await db.execute(select(SessionRow))).first() is None


async def test_purge_expired_sessions(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as db:
        await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        fresh_time = START_TIME + timedelta(minutes=50)
        await create_session(
            db, now=fresh_time, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        await db.commit()
    async with sessionmaker() as db:
        now = START_TIME + timedelta(minutes=70)  # first is idle (70 min), second is not (20)
        assert await purge_expired_sessions(db, now=now, idle=IDLE, pw_fingerprint=FP) == 1
        await db.commit()
    async with sessionmaker() as db:
        rows = (await db.execute(select(SessionRow))).scalars().all()
    assert [row.created_at for row in rows] == [START_TIME + timedelta(minutes=50)]


# --------------------------------------------------------------------------- event log


async def test_log_event_writes_row(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    await log_event(
        sessionmaker, "WARNING", "auth", "Login failed", {"client_ip": "1.2.3.4"}, now=START_TIME
    )
    await log_event(sessionmaker, "shouting", "engine", "odd level", now=START_TIME)
    async with sessionmaker() as db:
        rows = (await db.execute(select(EventLogRow).order_by(EventLogRow.id))).scalars().all()
    assert [(r.level, r.source, r.message, r.data) for r in rows] == [
        ("warning", "auth", "Login failed", {"client_ip": "1.2.3.4"}),
        ("info", "engine", "odd level", None),
    ]
    assert rows[0].ts == START_TIME


async def test_log_event_never_raises(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    db_path = tmp_path / "no-tables.db"  # schema never created
    engine = make_engine(sqlite_url(db_path))
    try:
        with caplog.at_level(logging.ERROR, logger="app"):
            await log_event(make_sessionmaker(engine), "info", "engine", "hello")
    finally:
        await engine.dispose()
    assert "Could not write event log entry (OperationalError)" in caplog.text
    assert query_db(db_path, "SELECT name FROM sqlite_master") == []


async def test_log_event_stores_decimal_and_datetime_as_strings(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    data = {"price": Decimal("110.30"), "tiny": Decimal("1E-8"), "at": START_TIME, "n": [1, "x"]}
    await log_event(sessionmaker, "info", "grid:1", "fill", data, now=START_TIME)
    async with sessionmaker() as db:
        row = (await db.execute(select(EventLogRow))).scalar_one()
    # Exact money, never a float; timestamps in the API's UTC "Z" format.
    assert row.data == {
        "price": "110.30",
        "tiny": "0.00000001",
        "at": "2026-10-09T12:00:00.000Z",
        "n": [1, "x"],
    }


async def test_log_event_mirror_line_uses_plain_decimals(
    sessionmaker: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    # The log line is what the owner reads in `docker compose logs`: plain numbers, as in the
    # JSON column, never Python's repr (Decimal('6.123E-7')).
    data = {"fee": Decimal("6.123E-7"), "price": Decimal("1.1E+2"), "at": START_TIME}
    with caplog.at_level(logging.INFO, logger="app"):
        await log_event(sessionmaker, "info", "grid:1", "fill", data, now=START_TIME)
        await log_event(sessionmaker, "info", "engine", "no data", now=START_TIME)
        await log_event(sessionmaker, "info", "engine", "empty data", {}, now=START_TIME)
    lines = [record.getMessage() for record in caplog.records if record.name == "app.db.event_log"]
    assert lines == [
        '[grid:1] fill {"fee": "0.0000006123", "price": "110", "at": "2026-10-09T12:00:00.000Z"}',
        "[engine] no data",
        "[engine] empty data",
    ]
    assert "Decimal(" not in caplog.text


async def test_log_event_mirror_line_shows_the_placeholder_for_odd_data(
    sessionmaker: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="app"):
        await log_event(sessionmaker, "info", "engine", "odd", {"x": object()}, now=START_TIME)
    assert '[engine] odd {"unserialisable_data": "TypeError"}' in caplog.text
    assert "object at 0x" not in caplog.text


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ({"x": object()}, "TypeError"),
        ({"at": datetime(2026, 10, 9, 12)}, "TypeError"),  # naive: never guess a timezone
        ({"nan": float("nan")}, "ValueError"),  # not valid JSON; Postgres would refuse it
    ],
)
async def test_log_event_keeps_the_entry_when_data_cannot_be_stored(
    sessionmaker: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
    data: dict[str, object],
    error: str,
) -> None:
    with caplog.at_level(logging.ERROR, logger="app"):
        await log_event(sessionmaker, "warning", "engine", "odd data", data, now=START_TIME)
    async with sessionmaker() as db:
        row = (await db.execute(select(EventLogRow))).scalar_one()
    assert (row.level, row.source, row.message) == ("warning", "engine", "odd data")
    assert row.data == {"unserialisable_data": error}
    assert f"could not be stored ({error})" in caplog.text


# --------------------------------------------------------------------------- password fingerprint


def test_password_fingerprint() -> None:
    assert password_fingerprint(None) is None
    assert password_fingerprint("") is None
    assert FP is not None
    assert len(FP) == 16
    assert int(FP, 16) >= 0  # hex
    assert password_fingerprint(TEST_PASSWORD_HASH) == FP  # stable across restarts
    assert password_fingerprint(TEST_PASSWORD_HASH + "x") != FP
    assert TEST_PASSWORD_HASH not in FP


async def test_session_from_another_password_is_deleted(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with sessionmaker() as db:
        token, _ = await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        await db.commit()
    async with sessionmaker() as db:
        other = "0123456789abcdef"
        found = await get_valid_session(
            db, token, now=START_TIME, idle=IDLE, touch=True, pw_fingerprint=other
        )
        await db.commit()
    assert found is None
    async with sessionmaker() as db:
        assert (await db.execute(select(SessionRow))).first() is None
    # No password configured at all: no session is valid either.
    async with sessionmaker() as db:
        token, _ = await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        await db.commit()
    async with sessionmaker() as db:
        none = await get_valid_session(
            db, token, now=START_TIME, idle=IDLE, touch=True, pw_fingerprint=None
        )
    assert none is None


async def test_purge_removes_sessions_of_other_passwords(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with sessionmaker() as db:
        await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint="old"
        )
        legacy, _ = await create_session(
            db, now=START_TIME, ttl=TTL, client_ip=None, user_agent=None, pw_fingerprint=FP
        )
        await db.commit()
    # A row from before migration 0002 has no fingerprint at all.
    async with sessionmaker() as db:
        row = (
            await db.execute(select(SessionRow).where(SessionRow.token_hash == hash_token(legacy)))
        ).scalar_one()
        row.pw_fingerprint = None
        await db.commit()
    async with sessionmaker() as db:
        assert await purge_expired_sessions(db, now=START_TIME, idle=IDLE, pw_fingerprint=FP) == 2
        await db.commit()
    async with sessionmaker() as db:
        rows = (await db.execute(select(SessionRow))).scalars().all()
    assert [row.pw_fingerprint for row in rows] == [FP]
