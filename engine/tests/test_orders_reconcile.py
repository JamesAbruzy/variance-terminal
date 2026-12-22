"""Reconciliation (Part 5 §6.9, D-117): the venue is the truth, with guards against reading its
lag as truth."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from helpers import query_db
from orders_fakes import (
    OrderEnv,
    build_order_manager,
    intent,
    wait_for,
)

from app.db.models import ClientIdCounterRow, GridLotRow, GridRow
from app.domain.enums import Liquidity, OrderState, VenueId
from app.domain.models import Balance, Fill, Order, Position
from app.orders.manager import OrderManagerConfig
from app.orders.reconcile import Mismatch
from app.orders.records import ManagedOrder

D = Decimal
LIGHTER = VenueId.LIGHTER
QUIET = OrderManagerConfig(reconcile_interval_s=100_000)  # runs only when a test asks


@pytest.fixture
async def env(tmp_path: Path) -> OrderEnv:
    env = await build_order_manager(tmp_path / "reconcile.db", config=QUIET)
    yield env  # type: ignore[misc]
    await env.close()


def _record(env: OrderEnv, client_id: str = "1") -> ManagedOrder:
    record = env.om.order(LIGHTER, "main", client_id)
    assert record is not None
    return record


def _kinds(mismatches: tuple[Mismatch, ...] | list[Mismatch]) -> list[str]:
    return sorted(m.kind for m in mismatches)


async def _run(env: OrderEnv, trigger: str = "manual") -> Any:
    return await env.om.reconcile(LIGHTER, "main", trigger)


async def _add_grid(
    env: OrderEnv,
    grid_id: int,
    symbol: str = "SOL-PERP",
    *,
    enabled: bool = True,
    lots: list[str] = (),  # type: ignore[assignment]
) -> None:
    now = env.scheduler.now()
    async with env.sessionmaker() as session:
        session.add(
            GridRow(
                id=grid_id,
                venue="lighter",
                account="main",
                symbol=symbol,
                market_type="spot" if "/" in symbol else "perp",
                grid_type="static",
                status="stopped",
                enabled=enabled,
                config={},
                config_version=1,
                revision=1,
                created_at=now,
                updated_at=now,
            )
        )
        for qty in lots:
            session.add(
                GridLotRow(
                    grid_id=grid_id,
                    ladder_epoch=0,
                    rung_index=0,
                    qty=D(qty),
                    qty_open=D(qty),
                    price=D("100"),
                    fee=D("0"),
                    fee_open=D("0"),
                    opened_at=now,
                )
            )
        await session.commit()


def _position(size: str, symbol: str = "SOL-PERP") -> Position:
    return Position(
        venue=LIGHTER,
        account="main",
        symbol=symbol,
        size=D(size),
        entry_price=D("100"),
        updated_at=datetime(2026, 10, 11, tzinfo=UTC),
    )


def _balance(asset: str, total: str) -> Balance:
    return Balance(
        venue=LIGHTER,
        account="main",
        asset=asset,
        total=D(total),
        available=D(total),
        updated_at=datetime(2026, 10, 11, tzinfo=UTC),
    )


# --------------------------------------------------------------------------- runs


async def test_the_boot_run_finishes_and_stores_snapshots(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "boot.db", config=QUIET, start_manager=False)
    try:
        env.adapter.positions = [_position("0.5")]
        env.adapter.balances = [_balance("USDC", "1000")]
        await env.om.start()
        await wait_for(lambda: env.om.boot_reconciled, env)
        assert env.om.boot_reconciled_ok(LIGHTER, "main")
        runs = query_db(env.db_path, "SELECT trigger, ok, mismatch_count FROM reconcile_runs")
        assert runs[0][0] == "boot" and runs[0][1] == 1
        assert query_db(env.db_path, "SELECT symbol, size FROM position_snapshots") == [
            ("SOL-PERP", "0.5")
        ]
        assert query_db(env.db_path, "SELECT asset, total FROM balance_snapshots") == [
            ("USDC", "1000")
        ]
    finally:
        await env.close()


async def test_a_failed_read_applies_nothing_and_three_alert(env: OrderEnv) -> None:
    await env.om.place(intent())
    await env.advance(1)
    env.adapter.venue_orders["1"] = env.adapter.venue_orders["1"].evolve(state="cancelled")
    env.adapter.read_errors["get_positions"] = TimeoutError("venue timeout")
    for attempt in range(3):
        report = await _run(env)
        assert report.ok is False
        assert report.error is not None and "TimeoutError" in report.error
        assert _record(env).state == OrderState.RESTING  # nothing applied
        assert ("reconcile_failed" in env.alerts.kinds()) == (attempt == 2)
    runs = query_db(env.db_path, "SELECT ok, error FROM reconcile_runs WHERE trigger='manual'")
    assert all(ok == 0 and "TimeoutError" in error for ok, error in runs)
    del env.adapter.read_errors["get_positions"]
    report = await _run(env)
    assert report.ok is True


async def test_listeners_get_every_report(env: OrderEnv) -> None:
    report = await _run(env)
    assert env.listener.reports[-1] == report
    assert report.trigger == "manual" and report.venue == LIGHTER


async def test_an_invalid_venue_item_is_skipped_and_reported(env: OrderEnv) -> None:
    await env.om.place(intent())
    broken = Order.model_construct(
        **{**dict(env.adapter.venue_orders["1"]), "filled_size": D("5"), "client_id": "77"}
    )
    env.adapter.foreign_orders.append(broken)
    report = await _run(env)
    assert report.ok
    invalid = [m for m in report.mismatches if m.kind == "invalid_venue_item"]
    assert len(invalid) == 1 and invalid[0].severity == "warning"
    assert "could not be read" in invalid[0].message


# --------------------------------------------------------------------------- fills


async def test_a_missed_fill_is_stored_attributed_and_notified(env: OrderEnv) -> None:
    placed = await env.om.place(intent(grid_id=3))
    await env.adapter.fill(placed.client_id, D("0.200"), emit=False)  # the stream lost both
    await env.advance(1)  # (a record created at the snapshot's instant is not judged)
    report = await _run(env)
    assert "missed_fill" in _kinds(report.mismatches)
    assert len(env.listener.fills) == 1 and env.listener.fills[0].owner is not None
    assert _record(env).state == OrderState.FILLED  # the open-orders list no longer has it
    report = await _run(env)
    assert "missed_fill" not in _kinds(report.mismatches)  # stored now


async def test_ownerless_fills_older_than_30_s_are_foreign(env: OrderEnv) -> None:
    foreign = Fill(
        fill_id="manual-1",
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side="buy",  # type: ignore[arg-type]
        price=D("100"),
        size=D("1"),
        fee=D("0"),
        fee_asset="USDC",
        liquidity=Liquidity.TAKER,
        venue_order_id="hand",
        ts=env.scheduler.now(),
    )
    await env.adapter.emit_fill(foreign)
    await env.settle()
    report = await _run(env)
    assert "foreign_fill" not in _kinds(report.mismatches)  # too recent: may be attributed
    await env.advance(31)
    report = await _run(env)
    (mismatch,) = [m for m in report.mismatches if m.kind == "foreign_fill"]
    assert mismatch.severity == "info" and mismatch.key == "fill:manual-1"


# --------------------------------------------------------------------------- open orders


async def test_foreign_and_unknown_own_orders_are_never_touched(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "foreign.db", config=QUIET, start_manager=False)
    try:
        # An earlier run of this engine had reserved ids up to 64.
        async with env.sessionmaker() as session:
            session.add(
                ClientIdCounterRow(
                    mode="paper",
                    venue="lighter",
                    account="main",
                    reserved_until=64,
                    updated_at=env.scheduler.now(),
                )
            )
            await session.commit()
        await env.om.start()
        await env.settle()
        placed = await env.om.place(intent())
        assert placed.client_id == "65"
        template = env.adapter.venue_orders[placed.client_id]
        hand = template.evolve(client_id=None, venue_client_id="web-1", venue_order_id="h1")
        restored = template.evolve(client_id=None, venue_client_id="500", venue_order_id="h2")
        small = template.evolve(client_id=None, venue_client_id="7", venue_order_id="h3")
        env.adapter.foreign_orders.extend([hand, restored, small])
        await env.advance(1)
        report = await _run(env)
        unknown = [m for m in report.mismatches if m.kind == "unknown_own_order"]
        assert [(m.key, m.severity) for m in unknown] == [("unknown_own_order:500", "error")]
        foreign = [m for m in report.mismatches if m.kind == "foreign_order"]
        assert sorted(m.key for m in foreign) == ["foreign_order:h1", "foreign_order:h3"]
        assert all(m.severity == "warning" for m in foreign)
        assert env.adapter.cancel_calls == []  # never touched
        assert env.om.foreign_open_count(LIGHTER, "main") == 3
        kinds = frozenset({"unknown_own_order"})
        assert [m.kind for m in env.om.open_mismatches(kinds=kinds)] == ["unknown_own_order"]
        # The counter moved above the restored id: no order of ours can ever collide with it.
        second = await env.om.place(intent(rung=1))
        assert int(second.client_id) > 500
    finally:
        await env.close()


async def test_a_pending_order_the_venue_lists_is_resolved(env: OrderEnv) -> None:
    env.adapter.script_place("pending_rests")
    await env.om.place(intent())
    await env.advance(0.5)
    report = await _run(env)
    assert "pending_resolved" in _kinds(report.mismatches)
    assert _record(env).state == OrderState.RESTING


@pytest.mark.parametrize(
    ("changes", "severity", "fields"),
    [
        ({"state": "partially_filled", "filled_size": D("0.050")}, "info", "filled size, state"),
        ({"price": D("99.00")}, "error", "price"),
    ],
)
async def test_field_differences_take_the_venues_version(
    env: OrderEnv, changes: dict[str, object], severity: str, fields: str
) -> None:
    placed = await env.om.place(intent(grid_id=4))
    await env.advance(1)
    env.adapter.venue_orders["1"] = env.adapter.venue_orders["1"].evolve(**changes)
    report = await _run(env)
    (mismatch,) = [m for m in report.mismatches if m.kind == "order_field_mismatch"]
    assert mismatch.severity == severity
    assert fields in mismatch.message
    assert mismatch.grid_ids == (4,)
    record = _record(env)
    for name, value in changes.items():
        assert getattr(record, name) == value
    assert placed.client_id == record.client_id


async def test_a_record_that_changed_after_the_snapshot_began_is_skipped(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    await env.advance(1)
    stale_list = await env.adapter.get_open_orders()
    original = env.adapter.get_open_orders

    async def lagging(symbol: str | None = None) -> list[Order]:
        # While the venue's list is on its way, the stream reports a fill: the list is older
        # than our record and must not undo it.
        await env.adapter.fill(placed.client_id, D("0.050"), emit=True)
        await wait_for(lambda: _record(env).state == OrderState.PARTIALLY_FILLED, env)
        return stale_list

    env.adapter.get_open_orders = lagging  # type: ignore[method-assign]
    report = await _run(env)
    env.adapter.get_open_orders = original  # type: ignore[method-assign]
    assert "order_field_mismatch" not in _kinds(report.mismatches)
    assert _record(env).state == OrderState.PARTIALLY_FILLED
    assert _record(env).filled_size == D("0.050")


async def test_a_missed_close_is_looked_up(env: OrderEnv) -> None:
    await env.om.place(intent())
    await env.advance(1)
    env.adapter.venue_orders["1"] = env.adapter.venue_orders["1"].evolve(state="cancelled")
    report = await _run(env)
    assert "missed_close" in _kinds(report.mismatches)
    assert _record(env).state == OrderState.CANCELLED


async def test_an_open_lookup_answer_is_no_mismatch(env: OrderEnv) -> None:
    await env.om.place(intent())
    await env.advance(1)
    original = env.adapter.get_open_orders

    async def lagging(symbol: str | None = None) -> list[Order]:
        return []  # the list lags; the lookup shows the order open

    env.adapter.get_open_orders = lagging  # type: ignore[method-assign]
    report = await _run(env)
    env.adapter.get_open_orders = original  # type: ignore[method-assign]
    assert report.mismatches == ()
    assert _record(env).state == OrderState.RESTING


async def test_a_vanished_order_needs_two_runs_10_s_apart(env: OrderEnv) -> None:
    await env.om.place(intent())
    del env.adapter.venue_orders["1"]  # gone, no trace (lookups answer None)
    report = await _run(env)
    assert report.mismatches == ()  # acknowledged too recently (inside the 30 s grace)
    await env.advance(31)
    report = await _run(env)
    assert report.mismatches == ()  # a candidate, not yet a vanish
    await env.advance(5)
    report = await _run(env)
    assert report.mismatches == ()  # the second run is too soon
    assert _record(env).state == OrderState.RESTING
    await env.advance(6)
    report = await _run(env)
    (mismatch,) = report.mismatches
    assert (mismatch.kind, mismatch.severity) == ("vanished_order", "warning")
    assert _record(env).state == OrderState.CANCELLED
    assert _record(env).filled_size == 0


async def test_a_partly_filled_vanished_order_keeps_its_filled_size(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    await env.adapter.fill(placed.client_id, D("0.050"), emit=True)
    await env.settle()
    assert _record(env).state == OrderState.PARTIALLY_FILLED
    del env.adapter.venue_orders["1"]
    await env.advance(31)
    await _run(env)
    await env.advance(10)
    report = await _run(env)
    assert _kinds(report.mismatches) == ["vanished_order"]
    record = _record(env)
    assert record.state == OrderState.CANCELLED  # not fully filled: cancelled, never "filled"
    assert record.filled_size == D("0.050")


async def test_an_order_with_no_absent_grace_never_vanishes(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "nograce.db", config=QUIET, absent_grace_s=None)
    try:
        await env.om.place(intent())
        del env.adapter.venue_orders["1"]
        for _ in range(4):
            await env.advance(31)
            report = await _run(env)
            assert report.mismatches == ()
        assert _record(env).state == OrderState.RESTING
    finally:
        await env.close()


# --------------------------------------------------------------------------- positions


async def test_a_position_mismatch_needs_two_runs_and_names_every_grid(env: OrderEnv) -> None:
    await _add_grid(env, 5, enabled=True)
    await _add_grid(env, 6, enabled=False, lots=["0.1"])
    await _add_grid(env, 7, enabled=False)  # off, holds nothing: not concerned
    env.om.set_position_expectation(lambda venue, account: {"SOL-PERP": D("0.3")})
    env.adapter.positions = [_position("0.5")]
    first = await _run(env)
    assert "position_mismatch" not in _kinds(first.mismatches)
    await env.advance(10)
    second = await _run(env)
    (mismatch,) = [m for m in second.mismatches if m.kind == "position_mismatch"]
    assert mismatch.severity == "error"
    assert mismatch.key == "position:SOL-PERP"
    assert mismatch.grid_ids == (5, 6)
    assert mismatch.detail["diff"] == "0.2"
    assert [m.kind for m in env.om.open_mismatches(grid_id=5)] == ["position_mismatch"]
    assert env.om.open_mismatches(grid_id=7) == []
    # A third run that still disagrees, with a different difference, keeps it open (and the
    # alert repeats because the difference changed).
    env.adapter.positions = [_position("0.6")]
    await env.advance(10)
    await _run(env)
    alerts = [a for a in env.alerts.alerts if a.kind == "reconcile_mismatch"]
    assert len(alerts) == 2
    # Fixed: the next successful run resolves it.
    env.adapter.positions = [_position("0.3")]
    await env.advance(10)
    await _run(env)
    assert env.om.open_mismatches(grid_id=5) == []
    resolved = query_db(
        env.db_path,
        "SELECT resolved_at IS NOT NULL FROM reconcile_mismatches WHERE kind='position_mismatch'",
    )
    assert resolved == [(1,)]


async def test_fills_in_transit_skip_the_key_and_restart_its_counter(env: OrderEnv) -> None:
    await _add_grid(env, 5)
    expected: dict[str, Decimal | None] = {"SOL-PERP": D("0")}
    env.om.set_position_expectation(lambda venue, account: expected)
    env.adapter.positions = [_position("0.2")]
    await _run(env)  # candidate
    expected["SOL-PERP"] = None  # a grid has unsettled fills: no judgement
    await env.advance(10)
    report = await _run(env)
    assert "position_mismatch" not in _kinds(report.mismatches)
    expected["SOL-PERP"] = D("0")
    await env.advance(10)
    report = await _run(env)
    assert "position_mismatch" not in _kinds(report.mismatches)  # the counter restarted
    await env.advance(10)
    report = await _run(env)
    assert "position_mismatch" in _kinds(report.mismatches)


async def test_a_position_no_grid_holds_or_trades_is_unowned(env: OrderEnv) -> None:
    env.adapter.positions = [_position("1", "BTC-PERP")]
    report = await _run(env)
    (mismatch,) = report.mismatches
    assert (mismatch.kind, mismatch.severity) == ("unowned_position", "warning")
    assert mismatch.grid_ids == ()


async def test_spot_positions_compare_the_base_asset_balance(env: OrderEnv) -> None:
    await _add_grid(env, 9, "SOL/USDC")
    env.om.set_position_expectation(lambda venue, account: {"spot:SOL": D("1.0")})
    env.adapter.balances = [_balance("USDC", "5000"), _balance("SOL", "1.5")]
    await _run(env)
    await env.advance(10)
    report = await _run(env)
    (mismatch,) = [m for m in report.mismatches if m.kind == "position_mismatch"]
    assert mismatch.key == "spot:SOL" and mismatch.grid_ids == (9,)
    assert "SOL spot balance on Lighter main" in mismatch.message
    # Collateral is never a "spot position".
    assert all("USDC" not in m.key for m in report.mismatches)


async def test_a_failing_expectation_fails_the_run_closed(env: OrderEnv) -> None:
    def broken(venue: VenueId, account: str) -> dict[str, Decimal | None]:
        raise RuntimeError("supervisor not ready")

    env.om.set_position_expectation(broken)
    report = await _run(env)
    assert report.ok is False


# --------------------------------------------------------------------------- reported mismatches


async def test_a_reported_mismatch_stays_open_until_resolved(env: OrderEnv) -> None:
    await _run(env)
    reported = Mismatch(
        kind="fills_missing",
        severity="error",
        key="fills_missing:grid:3",
        symbol="SOL-PERP",
        client_id="1",
        venue_order_id=None,
        grid_ids=(3,),
        message="Grid 3: fills of order 1 have not arrived for 30 s.",
        detail={},
    )
    env.om.report_mismatch(reported, venue=LIGHTER, account="main")
    env.om.report_mismatch(reported, venue=LIGHTER, account="main")  # deduped while open
    assert [m.kind for m in env.om.open_mismatches(grid_id=3)] == ["fills_missing"]
    await wait_for(
        lambda: query_db(env.db_path, "SELECT COUNT(*) FROM reconcile_mismatches")[0][0] == 1,
        env,
    )
    await env.advance(1)
    await _run(env)  # a reconciliation never resolves a reported mismatch
    assert [m.kind for m in env.om.open_mismatches(grid_id=3)] == ["fills_missing"]
    assert "reconcile_mismatch" in env.alerts.kinds()
    env.om.resolve_reported_mismatch("fills_missing:grid:3", venue=LIGHTER, account="main")
    assert env.om.open_mismatches(grid_id=3) == []
    await wait_for(
        lambda: (
            query_db(
                env.db_path, "SELECT COUNT(*) FROM reconcile_mismatches WHERE resolved_at IS NULL"
            )[0][0]
            == 0
        ),
        env,
    )


def _fills_missing(grid_id: int = 3) -> Mismatch:
    return Mismatch(
        kind="fills_missing",
        severity="error",
        key=f"fills_missing:grid:{grid_id}",
        symbol="SOL-PERP",
        client_id="1",
        venue_order_id=None,
        grid_ids=(grid_id,),
        message=f"Grid {grid_id}: fills of order 1 have not arrived for 30 s.",
        detail={},
    )


def _open_reported_rows(env: OrderEnv) -> int:
    return query_db(
        env.db_path,
        "SELECT COUNT(*) FROM reconcile_mismatches WHERE resolved_at IS NULL "
        "AND kind = 'fills_missing'",
    )[0][0]


def _hold_writes(env: OrderEnv, name: str) -> asyncio.Event:
    """Make the reconciler's ``name`` write (``_resolve_key`` or ``_persist_outside_run``) wait
    for the returned event before it touches the database."""
    gate = asyncio.Event()
    original = getattr(env.om.reconciler, name)

    async def held(*args: Any, **kwargs: Any) -> Any:
        await gate.wait()
        return await original(*args, **kwargs)

    setattr(env.om.reconciler, name, held)
    return gate


async def test_a_run_never_reopens_a_reported_mismatch_whose_resolve_is_being_stored(
    env: OrderEnv,
) -> None:
    """The run's last step rebuilds the in-memory list from the stored rows. A resolve still on
    its way to the database used to come back open there, pausing the grid's bids again."""
    await _run(env)
    env.om.report_mismatch(_fills_missing(), venue=LIGHTER, account="main")
    await wait_for(lambda: _open_reported_rows(env) == 1, env)
    gate = _hold_writes(env, "_resolve_key")
    env.om.resolve_reported_mismatch("fills_missing:grid:3", venue=LIGHTER, account="main")
    assert env.om.open_mismatches(grid_id=3) == []
    await env.advance(1)
    await _run(env)  # finishes while the resolve is not stored yet
    assert env.om.open_mismatches(grid_id=3) == []
    gate.set()
    await wait_for(lambda: _open_reported_rows(env) == 0, env)
    await env.advance(1)
    await _run(env)
    assert env.om.open_mismatches(grid_id=3) == []


async def test_a_run_never_drops_a_reported_mismatch_still_being_stored(env: OrderEnv) -> None:
    """The other direction: a report not stored yet must stay open (its grid's bids paused)."""
    await _run(env)
    gate = _hold_writes(env, "_persist_outside_run")
    env.om.report_mismatch(_fills_missing(), venue=LIGHTER, account="main")
    await env.advance(1)
    await _run(env)  # finishes before the report is stored
    assert [m.kind for m in env.om.open_mismatches(grid_id=3)] == ["fills_missing"]
    gate.set()
    await wait_for(lambda: _open_reported_rows(env) == 1, env)
    await env.advance(1)
    await _run(env)
    assert [m.kind for m in env.om.open_mismatches(grid_id=3)] == ["fills_missing"]


async def test_a_resolve_right_after_a_report_is_stored_after_it(env: OrderEnv) -> None:
    """Report, then resolve before the report is stored: the resolve waits for the report's
    write, so the stored row ends resolved (not open for ever behind a resolve that found
    nothing to resolve)."""
    await _run(env)
    gate = _hold_writes(env, "_persist_outside_run")
    env.om.report_mismatch(_fills_missing(), venue=LIGHTER, account="main")
    env.om.resolve_reported_mismatch("fills_missing:grid:3", venue=LIGHTER, account="main")
    assert env.om.open_mismatches(grid_id=3) == []
    gate.set()
    await wait_for(
        lambda: (
            query_db(
                env.db_path,
                "SELECT COUNT(*) FROM reconcile_mismatches WHERE kind = 'fills_missing' "
                "AND resolved_at IS NOT NULL",
            )[0][0]
            == 1
        ),
        env,
    )
    assert _open_reported_rows(env) == 0
    await env.advance(1)
    await _run(env)
    assert env.om.open_mismatches(grid_id=3) == []


async def test_a_report_whose_write_fails_stays_open_in_memory(env: OrderEnv) -> None:
    """Fail closed: a reported mismatch the database refused keeps its grid's bids paused
    across runs (it used to vanish from memory at the next run) until its owner resolves it."""
    await _run(env)

    async def failing(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("database is locked")

    env.om.reconciler._persist_outside_run = failing  # type: ignore[method-assign]
    env.om.report_mismatch(_fills_missing(), venue=LIGHTER, account="main")
    await env.advance(1)
    await _run(env)
    assert [m.kind for m in env.om.open_mismatches(grid_id=3)] == ["fills_missing"]
    env.om.resolve_reported_mismatch("fills_missing:grid:3", venue=LIGHTER, account="main")
    await env.advance(1)
    await _run(env)
    assert env.om.open_mismatches(grid_id=3) == []


async def test_warnings_and_errors_reach_the_event_log_and_alerts_once(env: OrderEnv) -> None:
    env.adapter.positions = [_position("1", "BTC-PERP")]
    await _run(env)
    await _run(env)
    lines = query_db(
        env.db_path, "SELECT level, source FROM event_log WHERE source = 'reconcile:lighter'"
    )
    assert lines == [("warning", "reconcile:lighter")]
    assert env.alerts.kinds().count("reconcile_mismatch") == 1
    await env.advance(601)  # after 10 minutes the alert may repeat
    await _run(env)
    assert env.alerts.kinds().count("reconcile_mismatch") == 2


# --------------------------------------------------------------------------- triggers


async def test_the_interval_follows_lighter_standards_minimum(tmp_path: Path) -> None:
    env = await build_order_manager(
        tmp_path / "interval.db", config=OrderManagerConfig(reconcile_interval_s=15)
    )
    try:
        await env.settle()
        assert env.om.reconciler.interval_s((LIGHTER, "main")) == 60.0
        before = query_db(env.db_path, "SELECT COUNT(*) FROM reconcile_runs")[0][0]
        await env.advance(59)
        assert query_db(env.db_path, "SELECT COUNT(*) FROM reconcile_runs")[0][0] == before
        await env.advance(2)
        await wait_for(
            lambda: (
                query_db(env.db_path, "SELECT COUNT(*) FROM reconcile_runs")[0][0] == before + 1
            ),
            env,
        )
    finally:
        await env.close()
    hl = await build_order_manager(
        tmp_path / "hl.db",
        venues=(VenueId.HYPERLIQUID,),
        config=OrderManagerConfig(reconcile_interval_s=15),
    )
    try:
        assert hl.om.reconciler.interval_s((VenueId.HYPERLIQUID, "main")) == 15.0
    finally:
        await hl.close()


async def test_anomaly_requests_are_throttled_and_reconnects_trigger_a_run(
    env: OrderEnv,
) -> None:
    def count(trigger: str) -> int:
        return query_db(
            env.db_path,
            f"SELECT COUNT(*) FROM reconcile_runs WHERE trigger = '{trigger}'",  # noqa: S608
        )[0][0]

    env.om.request_reconcile(LIGHTER, "main", "anomaly")
    await wait_for(lambda: count("anomaly") == 1, env)
    env.om.request_reconcile(LIGHTER, "main", "anomaly")
    await env.settle()
    await asyncio.sleep(0.05)
    assert count("anomaly") == 1  # within 5 s of the last one
    await env.advance(5)
    env.om.request_reconcile(LIGHTER, "main", "anomaly")
    await wait_for(lambda: count("anomaly") == 2, env)
    env.adapter.simulate_reconnect()
    await wait_for(lambda: count("reconnect") == 1, env)


async def test_boot_moves_the_counter_above_ids_seen_in_fills(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "counter.db", config=QUIET, start_manager=False)
    try:
        old = Fill(
            fill_id="old",
            venue=LIGHTER,
            account="main",
            symbol="SOL-PERP",
            side="buy",  # type: ignore[arg-type]
            price=D("100"),
            size=D("1"),
            fee=D("0"),
            fee_asset="USDC",
            liquidity=Liquidity.MAKER,
            venue_client_id="900",
            venue_order_id="x",
            ts=env.scheduler.now(),
        )
        env.adapter.venue_fills.append(old)
        await env.om.start()
        await wait_for(lambda: env.om.boot_reconciled, env)
        placed = await env.om.place(intent())
        assert int(placed.client_id) > 900
    finally:
        await env.close()


async def test_a_crashing_boot_run_completes_failed_then_a_later_run_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await build_order_manager(tmp_path / "crash.db", config=QUIET, start_manager=False)
    try:
        store = env.om.store((LIGHTER, "main"))
        original = store.insert_run
        calls = {"n": 0}

        async def broken_once(*args: Any, **kwargs: Any) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database is locked")
            return await original(*args, **kwargs)

        monkeypatch.setattr(store, "insert_run", broken_once)
        await env.om.start()
        await wait_for(lambda: env.om.boot_reconciled, env)
        assert env.om.boot_reconciled_ok(LIGHTER, "main") is False  # fail closed
        assert env.listener.reports[-1].ok is False
        report = await _run(env)
        assert report.ok is True
        assert env.om.boot_reconciled_ok(LIGHTER, "main") is True
    finally:
        await env.close()


async def test_ownerless_fills_are_attributed_once_their_client_id_has_a_row(
    env: OrderEnv,
) -> None:
    # A fill that carried a decodable client id arrived before any order of ours had that id
    # (a restored database, say). Once the row exists, a reconciliation attributes it.
    early = Fill(
        fill_id="before-the-row",
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side="buy",  # type: ignore[arg-type]
        price=D("100"),
        size=D("0.1"),
        fee=D("0"),
        fee_asset="USDC",
        liquidity=Liquidity.MAKER,
        venue_client_id="1",
        venue_order_id="elsewhere",
        ts=env.scheduler.now(),
    )
    await env.adapter.emit_fill(early)
    await env.settle()
    assert env.listener.fills == []
    placed = await env.om.place(intent(grid_id=7))
    assert placed.client_id == "1"
    await env.advance(1)
    await _run(env)
    (attributed,) = env.listener.fills
    assert attributed.fill_id == "before-the-row"
    assert attributed.owner is not None and attributed.owner.grid_id == 7
    assert attributed.order_row_id == placed.row_id
