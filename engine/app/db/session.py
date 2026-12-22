"""Database engine and session factory helpers."""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.domain.types import decimal_to_plain_str, iso_utc_ms


def ensure_sqlite_dir(url: str) -> None:
    """For a file-based SQLite URL, create the parent directory (e.g. ``engine/data/``).

    SQLite creates the database file itself but not missing folders. Relative paths resolve
    against the current working directory, which is ``engine/`` in dev. Other databases
    (Postgres) are left alone.
    """
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return
    database = parsed.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return
    Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _json_default(value: Any) -> str:
    # Money must stay exact in the audit trail: Decimals become plain-notation strings
    # ('110.30', never a float), and datetimes become '...Z' UTC strings, as on the API.
    if isinstance(value, Decimal):
        return decimal_to_plain_str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise TypeError("naive datetime in JSON data")  # never guess a timezone
        return iso_utc_ms(value)
    raise TypeError(f"{type(value).__name__} is not JSON serialisable")


def json_dumps(obj: Any) -> str:
    """The JSON encoder for every JSON column (``event_log.data``).

    ``allow_nan=False``: NaN/Infinity are not valid JSON, and Postgres would refuse them.
    """
    return json.dumps(obj, default=_json_default, allow_nan=False)


def make_engine(url: str) -> AsyncEngine:
    # pool_pre_ping replaces connections that died while idle (e.g. after a Postgres restart).
    # json_serializer: SQLAlchemy's default (plain json.dumps) cannot write a Decimal at all.
    # hide_parameters: otherwise every database error message (and so every logged traceback)
    # contains the query's values, such as session token hashes, which SECURITY.md says are
    # never logged. The SQL text itself stays visible for debugging.
    engine = create_async_engine(
        url, pool_pre_ping=True, json_serializer=json_dumps, hide_parameters=True
    )
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        _configure_sqlite(engine, file_database=_is_file_database(parsed.database))
    return engine


# SQLite settings (D-102). Phase 4 has several writers in one process (an order worker per
# account, the paper venue's worker, the grid runners):
# - busy_timeout: a writer that meets a lock WAITS up to 5 s instead of failing at once with
#   "database is locked" (which a fail-closed engine would turn into a halt);
# - WAL journal: readers no longer block the writer, nor the writer the readers. It is stored
#   in the database file itself, so it is set once per engine, and only for a file database
#   (an in-memory database has no journal file).
SQLITE_BUSY_TIMEOUT_MS = 5000


def _is_file_database(database: str | None) -> bool:
    return bool(database) and database != ":memory:" and "mode=memory" not in str(database)


@functools.cache
def _stop_once_class() -> type:
    """aiosqlite's ``Connection`` with a ``stop()`` that runs once (built lazily: only SQLite
    URLs need aiosqlite).

    The bug it closes (aiosqlite 0.22.1 with SQLAlchemy 2.0's terminate path): when a database
    call is cancelled (the kill switch's 2 s intent timeout cancels a write that waits on
    SQLite's lock), SQLAlchemy terminates the connection: it starts ``close()`` in a shielded
    task and, being cancelled itself, also calls ``stop()`` (the "force close"). ``stop()``
    queues a sentinel that ENDS the connection's worker thread. ``close()`` then calls
    ``stop()`` again in its ``finally`` and awaits that second sentinel's future, which the
    thread, already gone, never resolves: a task pending for ever, and the event loop's
    shutdown (``asyncio.run`` cancelling every task, then waiting for them) hangs with it. That
    was the flaky hang of ``test_the_kill_switch_answers_while_another_writer_holds_the_database``
    and, in production, an engine process that would not exit on ``docker compose stop``.

    Here a second ``stop()`` returns the FIRST one's future (it resolves when the thread
    reaches that sentinel), or None when it has nothing left to wait for, and ``close()`` after
    a stop only waits for that first sentinel (the thread closes the sqlite3 connection there)
    instead of queueing work behind it."""
    import aiosqlite

    not_stopped = object()

    class StopOnceConnection(aiosqlite.Connection):  # type: ignore[misc]
        def stop(self) -> Any:
            first = self.__dict__.get("_stop_future", not_stopped)
            if first is not_stopped:
                future = super().stop()
                self.__dict__["_stop_future"] = future
                return future
            if first is None or first.done():
                return None
            try:
                same_loop = first.get_loop() is asyncio.get_running_loop()
            except RuntimeError:  # no running loop (garbage collection): nothing to await
                same_loop = False
            return first if same_loop else None

        async def close(self) -> None:
            if "_stop_future" in self.__dict__:
                # Already stopped: the worker thread closes the connection at that sentinel
                # (``close_and_stop``) and ends; anything queued after it would never run.
                future = self.stop()
                if future is not None:
                    await future
                return
            await super().close()

    return StopOnceConnection


def _stop_once(dbapi_connection: Any) -> None:
    """Give a new aiosqlite connection the run-once ``stop()`` (see ``_stop_once_class``).
    Only an exact ``aiosqlite.Connection`` is changed: the subclass only overrides two methods
    (its one note, the first stop's future, lives in the instance's ``__dict__``)."""
    import aiosqlite

    inner = getattr(dbapi_connection, "_connection", None)
    if type(inner) is aiosqlite.Connection:
        inner.__class__ = _stop_once_class()


def _configure_sqlite(engine: AsyncEngine, *, file_database: bool) -> None:
    wal_done = False

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        nonlocal wal_done
        _stop_once(dbapi_connection)
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            if file_database and not wal_done:
                cursor.execute("PRAGMA journal_mode=WAL")
                wal_done = True
        finally:
            cursor.close()


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit, without another query.
    return async_sessionmaker(engine, expire_on_commit=False)
