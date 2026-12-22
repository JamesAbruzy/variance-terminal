"""The trading lease: exactly one engine trades a database (contract §10.2, DECISIONS D-134).

Two engines on one database would match every print twice against the same paper orders,
overwrite each other's reconciliation and hand out the same client ids (and in Phase 5, run
two grids on one real account). The README documents how easily a second engine starts by
accident on Windows. So before any trading component starts, the engine takes an exclusive
lease; without it, it serves market data only and refuses to arm.

- **Postgres**: ``pg_try_advisory_lock(LEASE_KEY)`` on a dedicated connection kept open for
  the life of the process (an advisory lock belongs to its connection: if that connection
  dies, the lock is gone, which ``check()`` notices with ``SELECT 1``).
- **SQLite file**: an OS lock on ``<database file>.lock``, opened and kept open:
  ``msvcrt.locking`` on Windows, ``fcntl.flock`` elsewhere. Both are released by the OS when
  the process dies, so a crash never leaves a stale lease.
- **SQLite ``:memory:``** (tests only): always held.

``acquire()`` never blocks: it either gets the lease now or reports that someone else has it.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

logger = logging.getLogger(__name__)

__all__ = [
    "LEASE_KEY",
    "MSG_LEASE_NOT_HELD",
    "EngineLease",
    "LeaseGuardedPaperStore",
    "LeaseKind",
    "TradingLeaseLost",
    "lease_lock_path",
]

LEASE_KEY = 7301946201  # the Postgres advisory-lock key (a bigint)
MSG_LEASE_NOT_HELD = "Another engine holds the trading lease: this engine serves market data only."

LeaseKind = Literal["postgres_advisory", "sqlite_file", "memory"]


def _kind_and_path(database_url: str) -> tuple[LeaseKind, Path | None]:
    url = make_url(database_url)
    if url.get_backend_name() == "postgresql":
        return "postgres_advisory", None
    database = url.database or ""
    if database in ("", ":memory:") or url.query.get("mode") == "memory":
        return "memory", None
    return "sqlite_file", Path(database)


def lease_lock_path(database_url: str) -> Path | None:
    """``<database file>.lock`` for a SQLite file database, else None."""
    kind, path = _kind_and_path(database_url)
    if kind != "sqlite_file" or path is None:
        return None
    return path.with_name(path.name + ".lock")


def _lock_file(path: Path) -> int | None:
    """Open ``path`` (created if missing) and take an exclusive, non-blocking OS lock on it.
    The open descriptor IS the lease. None when another holder has it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)  # lock the first byte, whatever the file holds
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _unlock_file(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            with contextlib.suppress(OSError):
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)  # closing also releases flock on Linux and macOS


class EngineLease:
    def __init__(self, database_url: str, *, engine: AsyncEngine) -> None:
        self._engine = engine
        self._kind, path = _kind_and_path(database_url)
        self._lock_path = lease_lock_path(database_url) if path is not None else None
        self._fd: int | None = None
        self._conn: AsyncConnection | None = None
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    @property
    def kind(self) -> LeaseKind:
        return self._kind

    async def acquire(self) -> bool:
        """Take the lease if nobody has it. Never blocks; True when held (also when it already
        was). Any error counts as "not held" (fail closed)."""
        if self._held:
            return True
        try:
            if self._kind == "memory":
                self._held = True
            elif self._kind == "sqlite_file":
                self._held = self._acquire_file()
            else:
                self._held = await self._acquire_postgres()
        except Exception as exc:
            logger.error("Could not take the trading lease (%s)", type(exc).__name__)
            self._held = False
        return self._held

    def _acquire_file(self) -> bool:
        assert self._lock_path is not None  # noqa: S101 - set for every sqlite_file lease
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = _lock_file(self._lock_path)
        if fd is None:
            return False
        self._fd = fd
        return True

    async def _acquire_postgres(self) -> bool:
        conn = await self._engine.connect()
        try:
            got: Any = (
                await conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": LEASE_KEY})
            ).scalar()
            # An advisory lock is not transactional, but SQLAlchemy opened a transaction for
            # the SELECT: commit it so the connection is not left "idle in transaction".
            await conn.commit()
        except Exception:
            with contextlib.suppress(Exception):
                await conn.close()
            raise
        if got is not True:
            await conn.close()
            return False
        self._conn = conn
        return True

    async def check(self) -> bool:
        """False when the lease was lost (Postgres: the lease's connection no longer answers).
        A SQLite file lease holds while its file stays open; ``memory`` always holds."""
        if not self._held:
            return False
        if self._kind != "postgres_advisory":
            return True
        conn = self._conn
        if conn is None:
            self._held = False
            return False
        try:
            await conn.execute(text("SELECT 1"))
            await conn.commit()
        except Exception as exc:
            logger.error("The trading lease's database connection failed (%s)", type(exc).__name__)
            self._held = False
            self._conn = None
            with contextlib.suppress(Exception):
                await conn.close()
            return False
        return True

    async def release(self) -> None:
        """Give the lease back (shutdown). Idempotent; never raises."""
        self._held = False
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                _unlock_file(fd)
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LEASE_KEY})
                await conn.commit()
            with contextlib.suppress(Exception):
                await conn.close()


class TradingLeaseLost(Exception):
    """Raised by ``LeaseGuardedPaperStore`` while this engine does not hold the lease."""


class LeaseGuardedPaperStore:
    """The paper venue's store, refusing every write and every (re)load while this engine does
    not hold the trading lease (§10.2: a lost lease halts the paper venues).

    The paper venue halts on its first failed commit and emits nothing for that step (D-109);
    its reload attempts then fail too, so it stays halted, retrying every 30 s. Once the lease
    is back, the next reload succeeds, the venue resumes, and the order manager reconciles.
    So another engine that took the database over can never see this one's writes interleave
    with its own. Reads of stored orders and fills pass through (they change nothing)."""

    def __init__(self, inner: Any, lease_held: Callable[[], bool]) -> None:
        self._inner = inner
        self._lease_held = lease_held

    def _require_lease(self) -> None:
        if not self._lease_held():
            raise TradingLeaseLost("this engine does not hold the trading lease")

    async def load(self, *args: Any, **kwargs: Any) -> Any:
        self._require_lease()
        return await self._inner.load(*args, **kwargs)

    async def commit(self, *args: Any, **kwargs: Any) -> Any:
        self._require_lease()
        return await self._inner.commit(*args, **kwargs)

    async def reset(self, *args: Any, **kwargs: Any) -> Any:
        self._require_lease()
        return await self._inner.reset(*args, **kwargs)

    async def find_order(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.find_order(*args, **kwargs)

    async def fills(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.fills(*args, **kwargs)
