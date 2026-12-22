"""Engine runs (Phase 4 contract §10.6, D-132): one row per start, the previous lease-holding
run, intent writes guarded by the arm generation, and the engine settings store."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from helpers import create_schema, query_db, sqlite_url
from orders_fakes import T0

from app.core.config import Settings
from app.db.models import EngineSettingRow
from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import MarketType, TradingMode, VenueId
from app.engine.rearm import RearmCheck, RearmDecision
from app.engine.runs import EngineRuns, RunNotBegun
from app.engine.settings_store import EngineAccountFees, EngineSettingsStore

URL = "https://discord.com/api/webhooks/123456789012/abcdefghijklmnopqrstuvwxyz_-0123k9Zq"


@pytest.fixture
async def sessionmaker(tmp_path: Path) -> Any:
    db = tmp_path / "runs.db"
    create_schema(db)
    engine = make_engine(sqlite_url(db))
    sm = make_sessionmaker(engine)
    sm.db_path = db  # type: ignore[attr-defined]
    yield sm
    await engine.dispose()


def rows(sm: Any) -> list[tuple[Any, ...]]:
    return query_db(
        sm.db_path,
        "SELECT id, lease_held, armed, arm_generation, disarm_pending, kill_pending, "
        "clean_shutdown, ended_at FROM engine_runs ORDER BY id",
    )


async def test_begin_returns_the_latest_earlier_lease_holding_run(sessionmaker: Any) -> None:
    first = EngineRuns(sessionmaker)
    assert await first.begin(T0, lease_held=True, version="0.1.0", mode=TradingMode.PAPER) is None
    await first.write_arm(1, T0)
    await first.end(
        T0 + timedelta(minutes=5),
        clean=True,
        disarmed=False,
        kill_started_at=None,
        disarm_pending=False,
    )
    # A run without the lease never counts as "the previous run".
    other = EngineRuns(sessionmaker)
    await other.begin(T0, lease_held=False, version="0.1.0", mode=TradingMode.PAPER)
    third = EngineRuns(sessionmaker)
    previous = await third.begin(
        T0 + timedelta(minutes=6), lease_held=True, version="0.1.0", mode=TradingMode.PAPER
    )
    assert previous is not None
    assert previous.id == first.run_id
    assert previous.armed is True
    assert previous.clean_shutdown is True
    assert previous.ended_at == T0 + timedelta(minutes=5)
    # The new run starts DISARMED, nothing pending.
    assert rows(sessionmaker)[-1][1:7] == (1, 0, 0, 0, 0, 0)


async def test_intent_writes_and_the_generation_guard(sessionmaker: Any) -> None:
    runs = EngineRuns(sessionmaker)
    await runs.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    assert await runs.write_arm(1, T0) is True
    assert rows(sessionmaker)[0][2:4] == (1, 1)
    assert await runs.write_kill(3, T0) is True
    assert rows(sessionmaker)[0][2:6] == (0, 3, 0, 1)
    # An older arm (generation 2) lands after the kill: dropped.
    assert await runs.write_arm(2, T0) is False
    assert rows(sessionmaker)[0][2] == 0
    # A disarm with an older generation is dropped too.
    assert await runs.write_disarm(2, T0, "x") is False
    assert await runs.write_disarm(4, T0, "operator") is True
    assert rows(sessionmaker)[0][4] == 1
    await runs.clear_disarm_pending()
    await runs.finish_kill(T0)
    assert rows(sessionmaker)[0][4:6] == (0, 0)


async def test_a_late_end_of_kill_never_clears_a_newer_kill(sessionmaker: Any) -> None:
    # The kill switch no longer waits for its end-of-kill write (a hung database must not
    # hold it up), so that write can land after the NEXT kill started: it must not clear the
    # newer kill's pending flag, or a crash would forget to resume it.
    runs = EngineRuns(sessionmaker)
    await runs.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    first = T0 + timedelta(seconds=1)
    second = T0 + timedelta(seconds=5)
    assert await runs.write_kill(1, first) is True
    assert await runs.write_kill(2, second) is True  # a second kill, before the first's end
    await runs.finish_kill(T0 + timedelta(seconds=6), started_at=first)  # late: ignored
    assert rows(sessionmaker)[0][5] == 1
    await runs.finish_kill(T0 + timedelta(seconds=7), started_at=second)
    assert rows(sessionmaker)[0][5] == 0


async def test_alive_end_and_lease_starts(sessionmaker: Any) -> None:
    for minutes in (20, 10, 5):
        runs = EngineRuns(sessionmaker)
        await runs.begin(
            T0 - timedelta(minutes=minutes), lease_held=True, version="t", mode=TradingMode.PAPER
        )
    current = EngineRuns(sessionmaker)
    await current.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    assert await current.lease_starts_since(T0 - timedelta(minutes=15)) == 2
    await current.alive(T0 + timedelta(seconds=10))
    await current.end(
        T0 + timedelta(seconds=20),
        clean=True,
        disarmed=True,
        kill_started_at=None,
        disarm_pending=False,
    )
    assert rows(sessionmaker)[-1][6] == 1


async def test_store_rearm(sessionmaker: Any) -> None:
    runs = EngineRuns(sessionmaker)
    await runs.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    decision = RearmDecision(
        rearm=False,
        checks=(RearmCheck("setting", False, "Re-arm after a restart is off."),),
        reasons=("Re-arm after a restart is off.",),
    )
    await runs.store_rearm(decision)
    stored = query_db(sessionmaker.db_path, "SELECT rearm FROM engine_runs")[0][0]
    assert "Re-arm after a restart is off." in stored


class _BrokenSessions:
    """A sessionmaker whose every session fails (the database is down)."""

    def __call__(self) -> Any:
        from sqlalchemy.exc import OperationalError

        raise OperationalError("INSERT INTO engine_runs", {}, Exception("database is locked"))


async def _begin_that_fails(runs: EngineRuns, real: Any) -> None:
    runs._sessionmaker = _BrokenSessions()  # type: ignore[assignment]
    try:
        with pytest.raises(Exception, match="database is locked"):
            await runs.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    finally:
        runs._sessionmaker = real
    assert runs.run_id is None and runs.previous_read is False


async def test_a_write_without_a_row_inserts_it_first(sessionmaker: Any) -> None:
    # Review fix, round 2: begin() failed at start, so this run had no row, and every write
    # returned False, which the controller took for "written": a kill was silently lost and
    # the next start read the run before it (armed) as "the previous run".
    earlier = EngineRuns(sessionmaker)
    await earlier.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    await earlier.write_arm(1, T0)  # armed, then a crash
    runs = EngineRuns(sessionmaker)
    await _begin_that_fails(runs, sessionmaker)
    kill_at = T0 + timedelta(minutes=2)
    assert await runs.write_kill(3, kill_at) is True  # inserted, then the guarded update
    assert runs.run_id is not None and runs.run_id != earlier.run_id
    # The row: this run's start time, lease, DISARMED, the kill pending, generation 3.
    sql = (
        "SELECT started_at, lease_held, armed, arm_generation, kill_pending, kill_started_at "
        "FROM engine_runs WHERE id = {}"
    )
    row = query_db(sessionmaker.db_path, sql.format(int(runs.run_id)))[0]
    assert row[1:5] == (1, 0, 3, 1) and row[5] is not None
    # Its start time is the one begin() was given (both runs started at T0).
    assert row[0] == query_db(sessionmaker.db_path, sql.format(int(earlier.run_id or 0)))[0][0]
    # The generation guard still works on the inserted row.
    assert await runs.write_arm(2, T0) is False
    # The next start reads THIS run, not the armed one before it.
    nxt = EngineRuns(sessionmaker)
    previous = await nxt.begin(
        T0 + timedelta(minutes=3), lease_held=True, version="t", mode=TradingMode.PAPER
    )
    assert previous is not None
    assert previous.id == runs.run_id
    assert (previous.armed, previous.kill_pending) == (False, True)
    assert previous.kill_started_at is not None


async def test_a_write_without_a_row_raises_when_the_insert_fails(sessionmaker: Any) -> None:
    runs = EngineRuns(sessionmaker)
    await _begin_that_fails(runs, sessionmaker)
    runs._sessionmaker = _BrokenSessions()  # type: ignore[assignment]
    for write in (
        runs.write_kill(2, T0),
        runs.write_disarm(2, T0, "operator"),
        runs.write_arm(1, T0),
        runs.alive(T0),
    ):
        with pytest.raises(Exception, match="database is locked"):
            await write
    # Never begun at all: nothing to insert the row from, so it raises too (never False).
    with pytest.raises(RunNotBegun):
        await EngineRuns(sessionmaker).write_kill(1, T0)


async def test_read_previous_after_a_failed_begin(sessionmaker: Any) -> None:
    earlier = EngineRuns(sessionmaker)
    await earlier.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    await earlier.write_kill(1, T0)  # an unfinished kill
    runs = EngineRuns(sessionmaker)
    await _begin_that_fails(runs, sessionmaker)
    previous = await runs.read_previous()
    assert runs.previous_read is True
    assert previous is not None and previous.id == earlier.run_id and previous.kill_pending


async def test_end_records_the_final_arm_and_kill_facts(sessionmaker: Any) -> None:
    runs = EngineRuns(sessionmaker)
    await runs.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    await runs.write_arm(1, T0)
    kill_at = T0 + timedelta(seconds=30)
    assert await runs.end(
        T0 + timedelta(minutes=1),
        clean=False,
        disarmed=True,
        kill_started_at=kill_at,
        disarm_pending=True,
    )
    row = rows(sessionmaker)[0]
    # armed 0, generation untouched, disarm and kill pending, not a clean shutdown.
    assert row[2:7] == (0, 1, 1, 1, 0)
    assert query_db(sessionmaker.db_path, "SELECT kill_started_at FROM engine_runs")[0][0]


async def test_end_never_sets_armed(sessionmaker: Any) -> None:
    # A disarmed row stays disarmed whatever end() is given: only write_arm, under the
    # generation guard, records an arm.
    runs = EngineRuns(sessionmaker)
    await runs.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
    await runs.end(T0, clean=True, disarmed=False, kill_started_at=None, disarm_pending=False)
    assert rows(sessionmaker)[0][2] == 0
    # An armed row keeps "armed" only while the engine is still ARMED at the end.
    await runs.write_arm(1, T0)
    await runs.end(T0, clean=True, disarmed=False, kill_started_at=None, disarm_pending=False)
    assert rows(sessionmaker)[0][2] == 1
    await runs.end(T0, clean=True, disarmed=True, kill_started_at=None, disarm_pending=False)
    assert rows(sessionmaker)[0][2] == 0
    # Without a kill or a disarm to record, end() leaves their flags alone.
    assert rows(sessionmaker)[0][4:6] == (0, 0)


# --------------------------------------------------------------------------- settings store


async def test_settings_store_defaults_and_round_trip(sessionmaker: Any) -> None:
    store = EngineSettingsStore(sessionmaker, lambda: T0)
    await store.load()
    assert (store.auto_rearm, store.park_far_exits_bps, store.discord_webhook_url) == (
        False,
        Decimal("0"),
        None,
    )
    await store.set_auto_rearm(True)
    await store.set_park_far_exits_bps(Decimal("800.50"))
    await store.set_discord_webhook_url(URL)
    again = EngineSettingsStore(sessionmaker, lambda: T0)
    await again.load()
    assert again.auto_rearm is True
    assert again.park_far_exits_bps == Decimal("800.5")
    assert again.discord_webhook_url == URL
    stored = dict(query_db(sessionmaker.db_path, "SELECT key, value FROM engine_settings"))
    assert stored["park_far_exits_bps"] == "800.5"  # canonical
    assert stored["auto_rearm"] == "true"
    await again.set_discord_webhook_url(None)
    assert "discord_webhook_url" not in dict(
        query_db(sessionmaker.db_path, "SELECT key, value FROM engine_settings")
    )


@pytest.mark.parametrize("value", ["-1", "10000.01", "1.234"])
async def test_settings_store_refuses_bad_bps(sessionmaker: Any, value: str) -> None:
    store = EngineSettingsStore(sessionmaker, lambda: T0)
    with pytest.raises(ValueError):
        await store.set_park_far_exits_bps(Decimal(value))
    with pytest.raises(ValueError):
        await store.set_discord_webhook_url("https://evil.example/api/webhooks/1/x")


async def test_corrupt_stored_values_mean_the_safe_defaults(sessionmaker: Any) -> None:
    async with sessionmaker() as session:
        session.add(EngineSettingRow(key="auto_rearm", value="yes please", updated_at=T0))
        session.add(EngineSettingRow(key="park_far_exits_bps", value="NaN", updated_at=T0))
        session.add(
            EngineSettingRow(key="discord_webhook_url", value="http://x.test/hook", updated_at=T0)
        )
        await session.commit()
    store = EngineSettingsStore(sessionmaker, lambda: T0)
    await store.load()
    assert store.auto_rearm is False  # fail closed: re-arm OFF
    assert store.park_far_exits_bps == Decimal("0")
    assert store.discord_webhook_url is None


async def test_a_missing_table_keeps_the_defaults(tmp_path: Path) -> None:
    engine = make_engine(sqlite_url(tmp_path / "empty.db"))
    try:
        store = EngineSettingsStore(make_sessionmaker(engine), lambda: T0)
        await store.load()
        assert store.loaded is False
        assert store.auto_rearm is False
    finally:
        await engine.dispose()


def test_account_fees_for_the_runner(tmp_path: Path) -> None:
    settings = Settings(_env_file=None)
    store = EngineSettingsStore(None, lambda: T0)  # type: ignore[arg-type]
    fees = EngineAccountFees(settings, store)
    assert fees.maker_fee(VenueId.HYPERLIQUID, MarketType.SPOT) == Decimal("0.0004")
    assert fees.maker_fee(VenueId.LIGHTER, MarketType.PERP) == Decimal("0")
    assert fees.maker_fee(VenueId.OKX, MarketType.PERP) is None
    assert fees.venue_order_cap(VenueId.LIGHTER) == 30
    assert fees.venue_order_cap(VenueId.BINANCE) is None
    assert fees.park_far_exits_default_bps() == Decimal("0")
