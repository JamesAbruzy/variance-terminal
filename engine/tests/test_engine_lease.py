"""The trading lease (Phase 4 contract §10.2, D-134): one engine per database. SQLite file
locks in-process, the memory lease, the Postgres advisory lock with a fake connection, the
lease-guarded paper store, and the controller's lost / regained lease."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from control_fakes import build_control
from helpers import sqlite_url
from orders_fakes import intent
from sqlalchemy.ext.asyncio import create_async_engine

from app.engine.lease import (
    LEASE_KEY,
    EngineLease,
    LeaseGuardedPaperStore,
    TradingLeaseLost,
    lease_lock_path,
)
from app.engine.state import ArmRefused, ArmState


def make_engine(path: Path) -> Any:
    return create_async_engine(sqlite_url(path))


async def test_two_leases_on_one_sqlite_file_only_one_wins(tmp_path: Path) -> None:
    db = tmp_path / "one.db"
    engine = make_engine(db)
    first = EngineLease(sqlite_url(db), engine=engine)
    second = EngineLease(sqlite_url(db), engine=engine)
    try:
        assert first.kind == "sqlite_file"
        assert await first.acquire() is True
        assert first.held
        assert await second.acquire() is False
        assert not second.held
        assert await first.check() is True
        assert await second.check() is False
        assert (tmp_path / "one.db.lock").exists()
        # Released: the other one can take it now.
        await first.release()
        await first.release()  # idempotent
        assert not first.held
        assert await second.acquire() is True
    finally:
        await first.release()
        await second.release()
        await engine.dispose()


async def test_acquire_is_idempotent_for_the_holder(tmp_path: Path) -> None:
    db = tmp_path / "again.db"
    engine = make_engine(db)
    lease = EngineLease(sqlite_url(db), engine=engine)
    try:
        assert await lease.acquire()
        assert await lease.acquire()
    finally:
        await lease.release()
        await engine.dispose()


def test_the_lock_file_is_next_to_the_database(tmp_path: Path) -> None:
    db = tmp_path / "data" / "terminal.db"
    assert lease_lock_path(sqlite_url(db)) == tmp_path / "data" / "terminal.db.lock"
    assert lease_lock_path("sqlite+aiosqlite:///:memory:") is None
    assert lease_lock_path("postgresql+asyncpg://u:p@db:5432/t") is None


async def test_an_in_memory_database_always_holds() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    lease = EngineLease("sqlite+aiosqlite:///:memory:", engine=engine)
    try:
        assert lease.kind == "memory"
        assert await lease.acquire()
        assert await lease.check()
    finally:
        await lease.release()
        await engine.dispose()


class FakeResult:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar(self) -> Any:
        return self.value


class FakeConnection:
    def __init__(self, grant: bool) -> None:
        self.grant = grant
        self.statements: list[tuple[str, Any]] = []
        self.closed = False
        self.broken = False

    async def execute(self, statement: Any, params: Any = None) -> FakeResult:
        if self.broken:
            raise ConnectionError("server closed the connection")
        text = str(statement)
        self.statements.append((text, params))
        if "pg_try_advisory_lock" in text:
            return FakeResult(self.grant)
        return FakeResult(1)

    async def commit(self) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


class FakePgEngine:
    def __init__(self, grant: bool) -> None:
        self.connection = FakeConnection(grant)

    async def connect(self) -> FakeConnection:
        return self.connection


POSTGRES = "postgresql+asyncpg://terminal:pw@db:5432/terminal"


async def test_postgres_takes_an_advisory_lock_on_a_kept_connection() -> None:
    engine = FakePgEngine(grant=True)
    lease = EngineLease(POSTGRES, engine=engine)  # type: ignore[arg-type]
    assert lease.kind == "postgres_advisory"
    assert await lease.acquire() is True
    first = engine.connection.statements[0]
    assert "pg_try_advisory_lock" in first[0]
    assert first[1] == {"key": LEASE_KEY}
    assert not engine.connection.closed  # kept open for the life of the process
    assert await lease.check() is True
    await lease.release()
    assert any("pg_advisory_unlock" in s for s, _ in engine.connection.statements)
    assert engine.connection.closed


async def test_postgres_lease_refused_when_another_engine_has_it() -> None:
    engine = FakePgEngine(grant=False)
    lease = EngineLease(POSTGRES, engine=engine)  # type: ignore[arg-type]
    assert await lease.acquire() is False
    assert engine.connection.closed


async def test_postgres_lease_is_lost_with_its_connection() -> None:
    engine = FakePgEngine(grant=True)
    lease = EngineLease(POSTGRES, engine=engine)  # type: ignore[arg-type]
    assert await lease.acquire()
    engine.connection.broken = True
    assert await lease.check() is False
    assert not lease.held


async def test_an_error_while_acquiring_means_not_held() -> None:
    class Broken:
        async def connect(self) -> Any:
            raise ConnectionError("refused")

    lease = EngineLease(POSTGRES, engine=Broken())  # type: ignore[arg-type]
    assert await lease.acquire() is False


# --------------------------------------------------------------------------- the paper store


class FakeStore:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def load(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append("load")
        return "loaded"

    async def commit(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("commit")

    async def reset(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("reset")

    async def find_order(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("find_order")

    async def fills(self, *args: Any, **kwargs: Any) -> list[Any]:
        self.calls.append("fills")
        return []


async def test_the_guarded_paper_store_refuses_writes_without_the_lease() -> None:
    inner = FakeStore()
    held = [True]
    store = LeaseGuardedPaperStore(inner, lambda: held[0])
    assert await store.load() == "loaded"
    await store.commit()
    held[0] = False
    for method in ("load", "commit", "reset"):
        with pytest.raises(TradingLeaseLost):
            await getattr(store, method)()
    await store.find_order()  # reads change nothing: still allowed
    await store.fills()
    assert inner.calls == ["load", "commit", "find_order", "fills"]


# --------------------------------------------------------------------------- lost and regained


async def test_a_lost_lease_disarms_and_arming_waits_for_a_reconciliation(
    tmp_path: Path,
) -> None:
    env = await build_control(tmp_path / "lost.db")
    try:
        await env.controller.arm("ARM", by="operator")
        await env.om.place(intent())
        env.lease.check_result = False
        env.lease.acquire_result = False
        await env.controller.check_lease()
        assert env.state.lease_held is False
        assert env.state.armed is False
        assert "lease_lost" in env.alerts.kinds()
        await env.until(lambda: env.state.arm_state == ArmState.DISARMED)
        with pytest.raises(ArmRefused) as refused:
            env.controller.arm_now("ARM", by="operator")
        assert refused.value.code == "no_trading_lease"
        status = env.controller.status()
        assert status.lease.held is False
        assert status.lease.message is not None
        # It comes back: reconciled again before arming is possible.
        env.lease.acquire_result = True
        env.lease.check_result = True
        await env.controller.check_lease()
        assert env.state.lease_held is True
        assert "lease_regained" in env.alerts.kinds()
        assert env.controller.lease_reconciled is True
        await env.controller.arm("ARM", by="operator")
        assert env.state.armed is True
    finally:
        await env.close()


async def test_arming_after_a_regained_lease_needs_a_good_reconciliation(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "regain.db")
    try:
        env.lease.check_result = False
        env.lease.acquire_result = False
        await env.controller.check_lease()
        env.adapter.read_errors["get_open_orders"] = ConnectionError("still down")
        env.lease.acquire_result = True
        env.lease.check_result = True
        await env.controller.check_lease()
        assert env.controller.lease_reconciled is False
        with pytest.raises(ArmRefused) as refused:
            env.controller.arm_now("ARM", by="operator")
        assert refused.value.code == "reconciliation_pending"
        env.adapter.read_errors.clear()
        await env.controller.reconcile_after_lease()
        assert env.controller.lease_reconciled is True
    finally:
        await env.close()


async def test_an_engine_that_never_held_the_lease_does_not_grab_it_later(
    tmp_path: Path,
) -> None:
    env = await build_control(tmp_path / "never.db", lease_held=False)
    try:
        await env.controller.check_lease()
        assert env.state.lease_held is False
        assert "lease_regained" not in env.alerts.kinds()
    finally:
        await env.close()
