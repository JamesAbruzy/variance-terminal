"""The engine controller (Phase 4 contract §10.6 to §10.10, D-103, D-132): every arm refusal,
the synchronous arm, disarm with intent persisted first, the kill switch with orders in
flight, the boot resume of an unfinished kill or disarm, and failing closed. A real order
manager with the order manager's fake trading adapter, on a virtual clock; no network."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from control_fakes import (
    ControlEnv,
    FakeEnableResult,
    build_control,
    previous_run,
)
from orders_fakes import intent

from app.domain.enums import OrderState, TradingMode, VenueId
from app.engine.state import ArmRefused, ArmState, KillState
from app.orders.reconcile import Mismatch
from app.orders.types import CancelReason

LIGHTER = VenueId.LIGHTER


def engine_row(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM engine_runs ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row)
    finally:
        conn.close()


def events(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [r[0] for r in conn.execute("SELECT message FROM event_log ORDER BY id")]
    finally:
        conn.close()


@pytest.fixture
async def env(tmp_path: Path) -> Any:
    env = await build_control(tmp_path / "control.db")
    yield env
    await env.close()


def refused(env: ControlEnv, text: str = "ARM") -> ArmRefused:
    with pytest.raises(ArmRefused) as info:
        env.controller.arm_now(text, by="operator")
    return info.value


async def arm(env: ControlEnv) -> None:
    await env.controller.arm("ARM", by="operator")
    assert env.state.arm_state == ArmState.ARMED


# --------------------------------------------------------------------------- arm (§10.7)


async def test_arm_needs_exactly_ARM(env: ControlEnv) -> None:
    for text in ("arm", " ARM", "ARM\n", ""):
        error = refused(env, text)
        assert error.code == "arm_confirm_mismatch"
        assert error.message == "Type ARM (in capitals) to arm the engine."
    assert env.state.armed is False


async def test_arm_is_refused_in_live_mode(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "live.db", mode=TradingMode.LIVE)
    try:
        error = refused(env)
        assert error.code == "live_mode_not_supported"
        assert "Arming is refused while TRADING_MODE=live" in error.message
        assert env.state.armed is False
        assert env.supervisor.calls.count("armed") == 0
    finally:
        await env.close()


async def test_arm_is_refused_without_the_lease(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "nolease.db", lease_held=False)
    try:
        error = refused(env)
        assert error.code == "no_trading_lease"
        assert "another engine is running on this database" in error.message
    finally:
        await env.close()


async def test_arm_is_refused_while_the_kill_switch_runs(env: ControlEnv) -> None:
    env.state.begin_kill(env.scheduler.now())
    assert refused(env).code == "kill_in_progress"


async def test_arm_is_idempotent_when_armed(env: ControlEnv) -> None:
    await arm(env)
    generation = env.state.arm_generation
    assert env.controller.arm_now("ARM", by="operator") is None
    assert env.state.arm_generation == generation


async def test_arm_is_refused_while_arming_disarming_or_resuming(env: ControlEnv) -> None:
    env.state.begin_arm("ARM")
    assert refused(env).code == "engine_busy"
    env.state.abort_arm(env.state.arm_generation, "test")
    env.state.begin_disarm("x")
    error = refused(env)
    assert (error.code, error.message) == (
        "engine_busy",
        "The engine is disarming; try again in a moment.",
    )
    env.state.complete_disarm(env.state.arm_generation)
    env.controller.boot_resume_running = True
    assert "finishing a kill or disarm from before the restart" in refused(env).message


async def test_arm_is_refused_without_market_data_or_paper_accounts(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "nomd.db", market_data_enabled=False)
    try:
        error = refused(env)
        assert error.code == "market_data_disabled"
        assert "MARKET_DATA_ENABLED=false" in error.message
    finally:
        await env.close()


async def test_arm_waits_for_the_boot_reconciliation(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "pending.db", start_manager=False)
    try:
        assert refused(env).code == "reconciliation_pending"
    finally:
        await env.close()


async def test_arm_is_refused_when_the_boot_reconciliation_failed(tmp_path: Path) -> None:
    from orders_fakes import FakeTradingAdapter, build_order_manager

    adapter = FakeTradingAdapter.for_venue(LIGHTER)()
    adapter.read_errors["get_open_orders"] = ConnectionError("venue down")
    db = tmp_path / "failed.db"
    orders = await build_order_manager(db, adapters={LIGHTER: adapter}, start_manager=False)
    await orders.close()
    env = await build_control(db, start_manager=False)
    try:
        env.adapter.read_errors["get_open_orders"] = ConnectionError("venue down")
        await env.om.start()
        await env.settle()
        await env.until(lambda: bool(env.om.boot_reconciled))
        error = refused(env)
        assert error.code == "reconciliation_failed"
        assert "Lighter" in error.message
        assert error.reasons and error.reasons[0].startswith("Lighter main: ")
    finally:
        await env.close()


async def test_arm_is_refused_with_an_unknown_own_order_open(env: ControlEnv) -> None:
    env.om.report_mismatch(
        Mismatch(
            kind="unknown_own_order",
            severity="error",
            key="unknown_own_order:999",
            symbol="SOL-PERP",
            client_id=None,
            venue_order_id="x1",
            grid_ids=(),
            message="An order with client id 999 is open but has no record.",
            detail={},
        ),
        venue=LIGHTER,
        account="main",
    )
    error = refused(env)
    assert error.code == "unknown_own_orders"
    assert error.message.startswith("1 open orders carry this engine's client IDs")
    assert error.reasons == ("An order with client id 999 is open but has no record.",)


async def test_a_successful_arm_activates_the_grids_and_is_persisted(env: ControlEnv) -> None:
    env.supervisor.armed_report = {3: FakeEnableResult(ok=True, mode="active")}
    report = await env.controller.arm("ARM", by="operator")
    assert env.state.armed is True
    assert env.state.arm_state == ArmState.ARMED
    assert env.supervisor.calls.count("armed") == 1
    assert report == {3: FakeEnableResult(ok=True, mode="active")}
    row = engine_row(env.db_path)
    assert row["armed"] == 1
    assert row["last_arm_at"] is not None
    assert row["arm_generation"] == env.state.arm_generation
    assert "Engine ARMED (by operator)" in events(env.db_path)
    assert "engine_armed" in env.alerts.kinds()
    # An operator arm counts as an operator action for this start's re-arm.
    assert env.controller.rearm_cancelled_reason == (
        "The operator armed the engine after the start."
    )


async def test_the_arm_is_synchronous_a_kill_during_activation_wins(env: ControlEnv) -> None:
    # If anything awaited between the arm and the activation, a kill could land in between and
    # be undone. Here the supervisor sees the engine armed at activation (no await before it).
    seen: list[bool] = []
    env.supervisor.on_armed_hook = lambda: seen.append(env.state.armed)
    await env.controller.arm("ARM", by="operator")
    assert seen == [True]


async def test_a_stale_arm_write_never_overwrites_a_kill(env: ControlEnv) -> None:
    generation = env.controller.arm_now("ARM", by="operator")
    assert generation is not None
    await env.controller.kill(by="operator")  # writes kill_pending with a newer generation
    assert await env.runs.write_arm(generation, env.scheduler.now()) is False  # dropped
    row = engine_row(env.db_path)
    assert row["armed"] == 0
    assert row["kill_pending"] == 1 or row["kill_finished_at"] is not None


# --------------------------------------------------------------------------- disarm (§10.8)


async def test_disarm_cancels_the_grids_orders_and_keeps_positions(env: ControlEnv) -> None:
    await arm(env)
    await env.om.place(intent(rung=0))
    await env.om.place(intent(rung=1))
    assert len(env.om.open_orders()) == 2
    await env.controller.disarm("Disarmed by the operator", by="operator")
    assert env.state.armed is False  # refused from the first instant
    await env.until(lambda: env.state.arm_state == ArmState.DISARMED)
    await env.controller.wait_disarm()
    assert env.om.open_orders() == []
    assert {r.cancel_reason for r in env.om.owned(1, live_only=False)} == {CancelReason.DISARM}
    assert env.adapter.cancel_all_calls == 0  # only the grids' orders, never venue-wide
    row = engine_row(env.db_path)
    assert (row["armed"], row["disarm_pending"]) == (0, 0)
    assert "Engine DISARMED: Disarmed by the operator" in events(env.db_path)
    assert "engine_disarmed" in env.alerts.kinds()
    assert "disarm" in env.supervisor.calls


async def test_disarm_writes_its_intent_before_the_first_cancel(env: ControlEnv) -> None:
    await arm(env)
    await env.om.place(intent())
    seen: list[dict[str, Any]] = []
    original = env.adapter.cancel_order

    async def spy(symbol: str, **kwargs: Any) -> None:
        seen.append(engine_row(env.db_path))
        await original(symbol, **kwargs)

    env.adapter.cancel_order = spy  # type: ignore[method-assign]
    await env.controller.disarm("operator", by="operator")
    await env.until(lambda: env.state.arm_state == ArmState.DISARMED)
    assert seen, "no cancel was sent"
    assert (seen[0]["armed"], seen[0]["disarm_pending"]) == (0, 1)


async def test_disarm_completes_after_30_s_and_keeps_the_cancel_requests(
    env: ControlEnv,
) -> None:
    await arm(env)
    await env.om.place(intent())
    env.adapter.default_cancel = "ack_keep"  # the venue acknowledges but never cancels
    await env.controller.disarm("operator", by="operator")
    await env.advance(20)
    assert env.state.arm_state == ArmState.DISARMING
    await env.advance(11)
    assert env.state.arm_state == ArmState.DISARMED
    await env.controller.wait_disarm()
    live = env.om.open_orders()
    assert len(live) == 1 and live[0].cancel_wanted  # the request is kept and re-sent
    assert any("1 orders were still being cancelled" in e for e in events(env.db_path))
    # The alert (Discord, on a phone) says so too: never "cancelled" while one still rests.
    alert = next(a for a in env.alerts.alerts if a.kind == "engine_disarmed")
    assert alert.detail == (
        "operator. 1 grid orders are still being cancelled (they can still fill until then); "
        "positions stay open."
    )
    assert "orders are cancelled" not in alert.detail


async def test_the_disarm_alert_says_cancelled_only_when_nothing_rests(env: ControlEnv) -> None:
    await arm(env)
    await env.om.place(intent())
    await env.controller.disarm("operator", by="operator")
    await env.until(lambda: env.state.arm_state == ArmState.DISARMED)
    await env.controller.wait_disarm()
    alert = next(a for a in env.alerts.alerts if a.kind == "engine_disarmed")
    assert alert.detail == "operator. The grids' orders are cancelled; positions stay open."


async def test_disarm_when_disarmed_without_orders_is_idempotent(env: ControlEnv) -> None:
    generation = env.state.arm_generation
    await env.controller.disarm("operator", by="operator")
    assert env.state.arm_generation == generation
    # Still an operator action for this start's re-arm.
    assert env.controller.rearm_cancelled_reason is not None


async def test_disarm_from_disarmed_cancels_orders_left_from_before(env: ControlEnv) -> None:
    await arm(env)
    await env.om.place(intent())
    env.state.begin_disarm("x")  # pretend: disarmed some other way, the order still rests
    env.state.complete_disarm(env.state.arm_generation)
    await env.controller.disarm("operator", by="operator")
    await env.until(lambda: not env.om.open_orders())


async def test_a_failing_intent_write_still_cancels_and_alerts(env: ControlEnv) -> None:
    await arm(env)
    await env.om.place(intent())

    async def broken(*_args: Any, **_kwargs: Any) -> bool:
        raise OSError("disk full")

    env.runs.write_disarm = broken  # type: ignore[method-assign]
    await env.controller.disarm("operator", by="operator")
    await env.until(lambda: not env.om.open_orders())  # cancels were not delayed
    await env.until(lambda: "engine_state_unsaved" in env.alerts.kinds(), seconds=10)
    alert = next(a for a in env.alerts.alerts if a.kind == "engine_state_unsaved")
    assert "a restart might re-arm it" in alert.detail


async def test_a_kill_during_a_disarm_takes_over(env: ControlEnv) -> None:
    await arm(env)
    await env.om.place(intent())
    env.adapter.default_cancel = "ack_keep"
    await env.controller.disarm("operator", by="operator")
    await env.advance(2)
    env.adapter.default_cancel = "ack"
    await env.controller.kill(by="operator")
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    await env.advance(31)
    assert env.state.arm_state == ArmState.DISARMED
    assert env.state.armed is False


# --------------------------------------------------------------------------- kill (§10.9)


async def test_kill_cancels_everything_venue_wide_and_never_closes_positions(
    env: ControlEnv,
) -> None:
    await arm(env)
    await env.om.place(intent(rung=0))
    await env.om.place(intent(rung=1))
    foreign = env.adapter.venue_orders["1"].evolve(
        client_id=None, venue_client_id="hand", venue_order_id="hand-1"
    )
    env.adapter.foreign_orders.append(foreign)
    await env.controller.kill(by="operator")
    assert env.state.armed is False  # DISARMED at once
    assert env.state.kill_state == KillState.RUNNING
    assert "halt_for_kill" in env.supervisor.calls
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    await env.controller.wait_kill()
    assert env.adapter.foreign_orders == []
    assert env.om.open_orders() == []
    # Positions: nothing but cancels was sent (no exit order of any kind).
    assert len(env.adapter.submitted) == 2
    row = engine_row(env.db_path)
    assert (row["armed"], row["kill_pending"]) == (0, 0)
    assert row["kill_finished_at"] is not None
    assert any(
        e.startswith("Kill switch: done (2 orders cancelled on 1 accounts)")
        and "positions were NOT closed" in e
        for e in events(env.db_path)
    )
    assert env.alerts.kinds()[-2:] == ["kill_started", "kill_done"] or (
        "kill_done" in env.alerts.kinds()
    )
    status = env.controller.status()
    assert status.kill.state == "done"
    assert status.kill.accounts[0].state == "done"


async def test_kill_writes_its_intent_before_cancel_all(env: ControlEnv) -> None:
    await arm(env)
    seen: list[dict[str, Any]] = []
    original = env.adapter.cancel_all

    async def spy(symbol: str | None = None) -> int:
        seen.append(engine_row(env.db_path))
        return await original(symbol)

    env.adapter.cancel_all = spy  # type: ignore[method-assign]
    await env.controller.kill(by="operator")
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    assert (seen[0]["armed"], seen[0]["kill_pending"]) == (0, 1)


async def test_kill_waits_for_an_order_still_in_flight(env: ControlEnv) -> None:
    await arm(env)
    env.adapter.script_place("block")
    place = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    await env.controller.kill(by="operator")
    await env.advance(3)
    assert env.state.kill_state == KillState.RUNNING  # not done while the place is in flight
    progress = env.controller.status().kill.accounts
    assert progress[0].reason == "1 order(s) still in flight"
    env.adapter.release_block()  # the late order lands and rests
    await place
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    assert env.adapter.venue_state("1") == OrderState.CANCELLED


async def test_kill_is_slow_alerted_and_never_gives_up(env: ControlEnv) -> None:
    await arm(env)
    await env.om.place(intent())
    env.adapter.default_cancel = "ack_keep"
    env.adapter.cancel_all_errors.extend(ConnectionError("down") for _ in range(100))
    await env.controller.kill(by="operator")
    await env.advance(11)
    assert "kill_slow" in env.alerts.kinds()
    slow = next(a for a in env.alerts.alerts if a.kind == "kill_slow")
    assert slow.detail.startswith("Kill switch not complete after 10 s: Lighter main: ")
    assert env.state.kill_state == KillState.RUNNING
    env.adapter.cancel_all_errors.clear()
    env.adapter.default_cancel = "ack"
    await env.until(lambda: env.state.kill_state == KillState.DONE, seconds=60)


async def test_kill_is_idempotent_and_blocks_arming(env: ControlEnv) -> None:
    await arm(env)
    env.adapter.cancel_all_errors.extend(ConnectionError("down") for _ in range(3))
    await env.controller.kill(by="operator")
    generation = env.state.arm_generation
    await env.controller.kill(by="operator")
    assert env.state.arm_generation == generation
    assert refused(env).code == "kill_in_progress"
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    await arm(env)  # possible again once the kill finished


async def test_a_venue_without_a_trading_adapter_is_reported_done(env: ControlEnv) -> None:
    env.market.venues = [LIGHTER, VenueId.BINANCE]
    await env.controller.kill(by="operator")
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    accounts = {(a.venue, a.state, a.reason) for a in env.controller.status().kill.accounts}
    assert (VenueId.BINANCE, "done", "no trading adapter: nothing to cancel") in accounts


# --------------------------------------------------------------------------- boot resume (§10.10)


async def test_an_unfinished_kill_is_resumed_at_boot_and_stays_disarmed(tmp_path: Path) -> None:
    db = tmp_path / "resume-kill.db"
    first = await build_control(db)
    await first.controller.arm("ARM", by="operator")
    await first.om.place(intent())
    venue_truth = dict(first.adapter.venue_orders)
    await first.close()  # the order still rests at the venue
    previous = previous_run(armed=False, kill_pending=True)
    env = await build_control(db, previous=previous, auto_rearm=True)
    try:
        env.adapter.venue_orders.update(venue_truth)  # the same venue after the restart
        await env.controller.load_boot_facts()
        env.controller.after_order_manager_start()
        await env.controller.start()
        await env.settle()
        assert env.controller.boot_resumed == "kill"
        assert "kill_resumed" in env.alerts.kinds()
        assert env.state.kill_state in (KillState.RUNNING, KillState.DONE)
        await env.until(lambda: env.state.kill_state == KillState.DONE, seconds=120)
        await env.controller.wait_kill()
        assert env.adapter.venue_state("1") == OrderState.CANCELLED
        await env.until(lambda: env.controller.this_start.result != "pending")
        assert env.state.armed is False
        assert env.controller.this_start.result == "stayed_disarmed"
        assert engine_row(db)["kill_pending"] == 0
    finally:
        await env.close()


async def test_an_unfinished_disarm_is_resumed_at_boot(tmp_path: Path) -> None:
    db = tmp_path / "resume-disarm.db"
    first = await build_control(db)
    await first.controller.arm("ARM", by="operator")
    await first.om.place(intent())
    adapter = first.adapter
    await first.close()
    previous = previous_run(armed=False, disarm_pending=True)
    env = await build_control(db, previous=previous)
    try:
        # The restarted manager loaded the order as live (pending -> unknown or resting).
        env.adapter.venue_orders.update(adapter.venue_orders)
        await env.controller.load_boot_facts()
        env.controller.after_order_manager_start()
        await env.controller.start()
        await env.settle()
        assert env.controller.boot_resumed == "disarm"
        assert env.controller.boot_resume_running or env.state.arm_state == ArmState.DISARMED
        with pytest.raises(ArmRefused):
            env.controller.arm_now("ARM", by="operator")  # busy, or still reconciling
        await env.until(lambda: not env.controller.boot_resume_running)
        assert "disarm_resumed" in env.alerts.kinds()
        assert env.state.arm_state == ArmState.DISARMED
        assert env.om.open_orders() == []
    finally:
        await env.close()


async def test_no_resume_without_the_lease(tmp_path: Path) -> None:
    previous = previous_run(kill_pending=True)
    env = await build_control(
        tmp_path / "nolease.db", previous=previous, lease_held=False, start_controller=True
    )
    try:
        assert env.controller.boot_resumed is None
        assert env.state.kill_state == KillState.IDLE
    finally:
        await env.close()


# --------------------------------------------------------------------------- failing closed


async def test_a_startup_error_refuses_arming(env: ControlEnv) -> None:
    env.controller.startup_error = "OperationalError"
    error = refused(env)
    assert error.code == "engine_busy"
    assert "did not finish starting (OperationalError)" in error.message


async def test_an_activation_error_keeps_the_engine_safe(env: ControlEnv) -> None:
    def explode() -> None:
        raise RuntimeError("runner bug")

    env.supervisor.on_armed_hook = explode
    report = await env.controller.arm("ARM", by="operator")
    assert report == {}  # nothing reported as started; runners stay in OBSERVE


async def test_the_engine_gate_view_and_paper_accounts_view(env: ControlEnv) -> None:
    from app.engine.control import EngineGateView, PaperAccountsView

    gate = EngineGateView(env.state, lambda: True)
    assert (gate.is_armed(), gate.kill_running(), gate.lease_held()) == (False, False, True)
    await arm(env)
    assert gate.is_armed()
    env.state.set_lease(False)
    assert not gate.lease_held()
    assert PaperAccountsView(None).available(LIGHTER, "main", "USDC") is None


async def test_fills_are_batched_into_one_alert_per_grid(env: ControlEnv) -> None:
    from app.engine.control import EngineConfig

    assert EngineConfig().fill_alert_every_s == 30.0
    await arm(env)
    order = await env.om.place(intent())
    await env.adapter.fill(order.client_id, Decimal("0.1"))
    await env.adapter.fill(order.client_id, Decimal("0.1"))
    await env.advance(2)
    fills = [a for a in env.alerts.alerts if a.kind == "paper_fills"]
    assert len(fills) == 1
    assert fills[0].detail.startswith("2 fills: buy 0.1 @ 100.00, buy 0.1 @ 100.00")
    assert fills[0].grid_id == 1


async def test_venue_disconnect_alerts_after_30_s_and_reconnect(env: ControlEnv) -> None:
    env.controller.on_venue_connection(LIGHTER, False, "socket closed")
    await env.advance(20)
    assert "venue_disconnected" not in env.alerts.kinds()
    await env.advance(11)
    assert "venue_disconnected" in env.alerts.kinds()
    env.controller.on_venue_connection(LIGHTER, True, None)
    assert "venue_reconnected" in env.alerts.kinds()
    # A short blip raises nothing.
    env.controller.on_venue_connection(LIGHTER, False, "blip")
    env.controller.on_venue_connection(LIGHTER, True, None)
    await env.advance(31)
    assert env.alerts.kinds().count("venue_disconnected") == 1


# --------------------------------------------------------------------------- crash and restart


async def _restarted(db: Path, *, auto_rearm: bool) -> ControlEnv:
    """A new engine on the same database: the previous run is read from engine_runs."""
    env = await build_control(db, begin_run=False, auto_rearm=auto_rearm)
    env.controller.previous = await env.runs.begin(
        env.scheduler.now(), lease_held=True, version="t", mode=TradingMode.PAPER
    )
    return env


async def test_arm_kill_crash_boot_with_rearm_on_stays_disarmed(tmp_path: Path) -> None:
    db = tmp_path / "crash-kill.db"
    first = await build_control(db)
    await first.controller.arm("ARM", by="operator")
    await first.om.place(intent())
    first.adapter.cancel_all_errors.extend(ConnectionError("down") for _ in range(50))
    first.adapter.default_cancel = "ack_keep"  # nothing gets cancelled before the "crash"
    venue_truth = dict(first.adapter.venue_orders)
    await first.controller.kill(by="operator")
    await first.advance(2)  # the kill is still running when the process dies
    assert first.state.kill_state == KillState.RUNNING
    await first.close()  # no clean end: like a crash
    env = await _restarted(db, auto_rearm=True)
    try:
        previous = env.controller.previous
        assert previous is not None
        assert (previous.armed, previous.kill_pending) == (False, True)
        env.adapter.venue_orders.update(venue_truth)  # the order still rests at the venue
        await env.controller.load_boot_facts()
        env.controller.after_order_manager_start()
        await env.controller.start()
        await env.settle()
        assert env.controller.boot_resumed == "kill"
        await env.until(lambda: env.controller.this_start.result != "pending", seconds=90)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
    finally:
        await env.close()


async def test_an_interrupted_disarm_resumes_after_a_crash(tmp_path: Path) -> None:
    db = tmp_path / "crash-disarm.db"
    first = await build_control(db)
    await first.controller.arm("ARM", by="operator")
    await first.om.place(intent())
    first.adapter.default_cancel = "ack_keep"  # the cancel never completes
    await first.controller.disarm("operator", by="operator")
    await first.advance(5)  # inside the 30 s wait
    assert first.state.arm_state == ArmState.DISARMING
    venue_truth = dict(first.adapter.venue_orders)
    await first.close()
    env = await _restarted(db, auto_rearm=True)
    try:
        previous = env.controller.previous
        assert previous is not None
        assert (previous.armed, previous.disarm_pending) == (False, True)
        env.adapter.venue_orders.update(venue_truth)
        await env.controller.load_boot_facts()
        env.controller.after_order_manager_start()
        await env.controller.start()
        await env.settle()
        assert env.controller.boot_resumed == "disarm"
        await env.until(lambda: not env.controller.boot_resume_running, seconds=90)
        assert env.om.open_orders() == []
        assert env.state.arm_state == ArmState.DISARMED
        await env.until(lambda: env.controller.this_start.result != "pending", seconds=90)
        assert env.controller.this_start.result == "stayed_disarmed"
    finally:
        await env.close()


# --------------------------------------------------------------------------- a hung database
#
# These pump the event loop with asyncio.sleep (real time), never env.settle() / env.advance():
# the replay scheduler refuses to move virtual time while a tracked database write hangs.

HANG_CONFIG_TIMEOUT_S = 0.2


async def _hang(*_args: Any, **_kwargs: Any) -> Any:
    await asyncio.Event().wait()  # never set: a database that never answers


async def _pump_until(predicate: Any, seconds: float) -> bool:
    deadline = asyncio.get_running_loop().time() + seconds
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


async def _hung_env(tmp_path: Path) -> ControlEnv:
    from app.engine.control import EngineConfig

    config = EngineConfig(intent_write_timeout_s=HANG_CONFIG_TIMEOUT_S, intent_retry_s=1.0)
    env = await build_control(tmp_path / "hung.db", config=config)
    await arm(env)
    await env.om.place(intent())
    return env


async def test_the_kill_cancels_at_once_when_the_event_log_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await _hung_env(tmp_path)
    try:
        monkeypatch.setattr("app.engine.control.log_event", _hang)
        before = env.adapter.cancel_all_calls
        # kill() returns within the intent timeout (here the intent write itself works).
        await asyncio.wait_for(
            env.controller.kill(by="operator"), timeout=HANG_CONFIG_TIMEOUT_S + 0.5
        )
        assert env.state.armed is False
        assert await _pump_until(lambda: env.adapter.cancel_all_calls > before, 1.0), (
            "the venue-wide cancel never started while the event log hung"
        )
        assert "kill_started" in env.alerts.kinds()  # the alert does not wait for the log
    finally:
        await env.close()


async def test_the_kill_cancels_right_after_the_intent_timeout_when_every_write_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await _hung_env(tmp_path)
    try:
        monkeypatch.setattr("app.engine.control.log_event", _hang)
        env.runs.write_kill = _hang  # type: ignore[method-assign]
        env.runs.finish_kill = _hang  # type: ignore[method-assign]
        before = env.adapter.cancel_all_calls
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(
            env.controller.kill(by="operator"), timeout=HANG_CONFIG_TIMEOUT_S + 0.5
        )
        assert await _pump_until(lambda: env.adapter.cancel_all_calls > before, 1.0)
        assert loop.time() - started < HANG_CONFIG_TIMEOUT_S + 1.0
        # The kill finishes (its own end-of-kill writes are bounded, never awaited for ever).
        assert await _pump_until(lambda: env.state.kill_state == KillState.DONE, 5.0)
        await asyncio.wait_for(env.controller.wait_kill(), timeout=5.0)
        assert env.om.open_orders() == []
        assert "kill_done" in env.alerts.kinds()
    finally:
        await env.close()


async def test_the_kill_log_stays_in_order_on_a_healthy_database(env: ControlEnv) -> None:
    await arm(env)
    await env.controller.kill(by="operator")
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    await env.controller.wait_kill()
    kill_lines = [e for e in events(env.db_path) if e.startswith("Kill switch:")]
    assert kill_lines[0] == "Kill switch: started"
    assert kill_lines[-1].startswith("Kill switch: done")


async def test_a_lost_lease_disarms_at_once_when_the_event_log_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A lost lease often means a database in trouble: its event-log line must not hold back
    # the disarm and its cancels (it used to be awaited first, with no bound).
    env = await _hung_env(tmp_path)
    try:
        (order,) = env.om.open_orders()
        monkeypatch.setattr("app.engine.control.log_event", _hang)
        env.lease.check_result = False
        await asyncio.wait_for(env.controller.check_lease(), timeout=HANG_CONFIG_TIMEOUT_S + 1.0)
        assert env.controller.lease_lost is True
        assert env.state.armed is False
        assert env.state.arm_state in (ArmState.DISARMING, ArmState.DISARMED)

        def cancel_requested() -> bool:
            record = next((r for r in env.om.open_orders() if r.client_id == order.client_id), None)
            return record is None or record.cancel_reason == CancelReason.DISARM

        assert await _pump_until(cancel_requested, 1.0), "the disarm's cancel never started"
    finally:
        await env.close()


async def test_a_disarm_does_not_wait_behind_a_stuck_supervisor(tmp_path: Path) -> None:
    env = await _hung_env(tmp_path)
    try:
        env.supervisor.on_engine_disarm = _hang  # type: ignore[method-assign]
        await asyncio.wait_for(
            env.controller.disarm("operator", by="operator"), timeout=HANG_CONFIG_TIMEOUT_S + 1.0
        )
        await env.until(lambda: not env.om.open_orders())
        await env.until(lambda: env.state.arm_state == ArmState.DISARMED)
    finally:
        await env.close()


# --------------------------------------------------------------------------- the kill and the lease


async def test_an_engine_without_the_lease_refuses_the_kill(tmp_path: Path) -> None:
    from app.engine.control import MSG_NO_LEASE_KILL
    from app.engine.state import KillRefused

    env = await build_control(tmp_path / "nolease-kill.db", lease_held=False)
    try:
        generation = env.state.arm_generation
        with pytest.raises(KillRefused) as info:
            await env.controller.kill(by="operator")
        assert (info.value.code, info.value.message) == ("no_trading_lease", MSG_NO_LEASE_KILL)
        # Nothing happened: no state change, no intent, no event, no alert, no cancel.
        assert env.state.kill_state == KillState.IDLE
        assert env.state.arm_generation == generation
        assert env.controller.kill_progress == {}
        assert not any(e.startswith("Kill switch") for e in events(env.db_path))
        assert env.alerts.kinds() == []
        assert env.adapter.cancel_all_calls == 0
        assert engine_row(env.db_path)["kill_pending"] == 0
    finally:
        await env.close()


async def test_an_engine_whose_lease_was_lost_can_still_kill(env: ControlEnv) -> None:
    # Its own paper orders exist and must stay killable while it tries to get the lease back.
    await arm(env)
    await env.om.place(intent())
    env.lease.check_result = False
    await env.controller.check_lease()
    assert env.controller.lease_lost is True
    assert env.controller.lease_held() is False
    await env.controller.kill(by="operator")
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    assert env.om.open_orders() == []


async def test_a_kill_that_can_reach_nothing_says_so(tmp_path: Path) -> None:
    # Defence in depth: should a kill ever run on an engine that never held the lease (only a
    # boot resume could, and that needs the lease), it never reports "nothing to cancel".
    env = await build_control(tmp_path / "unreachable.db", lease_held=False)
    try:
        env.om.trading_adapters = lambda: {}  # type: ignore[method-assign]
        await env.controller.kill(by="resume")
        await env.until(lambda: env.state.kill_state == KillState.DONE)
        await env.controller.wait_kill()
        (account,) = env.controller.status().kill.accounts
        assert account.reason == (
            "this engine does not hold the trading lease: it cannot reach the trading "
            "engine's orders"
        )
        done = next(a for a in env.alerts.alerts if a.kind == "kill_done")
        assert "no order was reachable" in done.detail
        assert any("no order was reachable" in e for e in events(env.db_path))
    finally:
        await env.close()


async def test_no_paper_account_has_its_own_arm_refusal(env: ControlEnv) -> None:
    from app.engine.control import MSG_NO_PAPER_ACCOUNTS

    env.om.trading_adapters = lambda: {}  # type: ignore[method-assign]
    error = refused(env)
    assert (error.code, error.message) == ("market_data_disabled", MSG_NO_PAPER_ACCOUNTS)
    assert "MARKET_DATA_ENABLED" not in error.message


# ------------------------------------------------- regression check round 1 (cross-area items)


async def test_a_disarm_does_not_wait_behind_its_own_cancels(tmp_path: Path) -> None:
    # ``om.cancel`` returns only once its request is committed and its first attempt got a
    # rate-gate slot: with a database that refuses writes or Lighter's window full, awaiting it
    # held POST /api/engine/disarm (and a lost lease's disarm) for a minute or more. The sweep
    # is bounded like the supervisor hook; the requests carry on in the background.
    env = await _hung_env(tmp_path)
    try:
        calls: list[str] = []
        release = asyncio.Event()
        original = env.om.cancel

        async def slow_cancel(*args: Any, **kwargs: Any) -> Any:
            calls.append(args[2])
            await release.wait()
            return await original(*args, **kwargs)

        env.om.cancel = slow_cancel  # type: ignore[method-assign]
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(
            env.controller.disarm("operator", by="operator"), timeout=HANG_CONFIG_TIMEOUT_S * 3
        )
        assert loop.time() - started < HANG_CONFIG_TIMEOUT_S * 3
        assert env.state.armed is False
        assert env.state.arm_state == ArmState.DISARMING
        assert len(calls) == 1  # the sweep started its cancel, then the disarm answered
        release.set()
        await env.until(lambda: not env.om.open_orders())
        await env.until(lambda: env.state.arm_state == ArmState.DISARMED)
    finally:
        await env.close()


async def test_kill_slow_names_an_account_that_reported_nothing(env: ControlEnv) -> None:
    # Defence in depth: every trading account counts, also one with no KillProgress at all,
    # and an account that stops being done after the first check is alerted later (once).
    from app.orders.kill import KillProgress

    await arm(env)
    release = asyncio.Event()
    reporter: list[Any] = []

    async def silent_kill(*, on_progress: Any) -> None:
        reporter.append(on_progress)
        await release.wait()

    env.om.kill_cancel_all = silent_kill  # type: ignore[method-assign]
    await env.controller.kill(by="operator")
    await env.advance(10.5)
    slow = [a for a in env.alerts.alerts if a.kind == "kill_slow"]
    assert len(slow) == 1
    assert slow[0].detail == (
        "Kill switch not complete after 10 s: Lighter main: no progress reported yet"
    )
    # Re-checked while the kill runs, deduplicated per account: no second alert.
    await env.advance(5)
    assert len([a for a in env.alerts.alerts if a.kind == "kill_slow"]) == 1
    release.set()
    await env.until(lambda: env.state.kill_state == KillState.DONE)
    assert reporter  # the order manager's loop was given the progress callback

    # A second kill: the account is done at the first check, then reports cancelling again.
    await arm(env)
    second = asyncio.Event()

    async def flapping_kill(*, on_progress: Any) -> None:
        def report(state: str) -> None:
            on_progress(
                KillProgress(
                    venue=LIGHTER,
                    account="main",
                    state=state,  # type: ignore[arg-type]
                    open_orders=0 if state == "done" else 1,
                    in_flight=0,
                    unresolved=0,
                    last_error=None,
                    reason=None if state == "done" else "1 order(s) still open",
                )
            )

        report("done")
        # Report "cancelling" at 12 s on the VIRTUAL clock. A real-time poll (asyncio.sleep)
        # raced the virtual clock: on a fast machine (Linux, Python 3.12 in Docker) advance()
        # finished before the poll woke up, so the 14 s re-check never saw the report.
        env.scheduler.call_at(started_at + timedelta(seconds=12), lambda: report("cancelling"))
        await second.wait()

    env.om.kill_cancel_all = flapping_kill  # type: ignore[method-assign]
    before = len(env.alerts.alerts)
    started_at = env.scheduler.now()
    await env.controller.kill(by="operator")
    await env.advance(10.5)
    assert not [a for a in env.alerts.alerts[before:] if a.kind == "kill_slow"]
    await env.advance(4)
    later = [a for a in env.alerts.alerts[before:] if a.kind == "kill_slow"]
    assert [a.detail for a in later] == [
        "Kill switch not complete after more than 10 s: Lighter main: 1 order(s) still open"
    ]
    second.set()
    await env.until(lambda: env.state.kill_state == KillState.DONE)


async def test_the_status_says_whether_the_kill_can_reach_anything(tmp_path: Path) -> None:
    # The web disables the kill dialog's confirm button only on the engine's own answer.
    env = await build_control(tmp_path / "reach.db")
    try:
        status = env.controller.status()
        assert (status.lease.held, status.lease.lost, status.kill.kill_allowed) == (
            True,
            False,
            True,
        )
        env.lease.check_result = False
        await env.controller.check_lease()
        status = env.controller.status()
        assert (status.lease.held, status.lease.lost, status.kill.kill_allowed) == (
            False,
            True,
            True,
        )
        snapshot = env.state.snapshot()
        assert (snapshot.lease_held, snapshot.lease_lost, snapshot.kill_allowed) == (
            False,
            True,
            True,
        )
    finally:
        await env.close()
    second = await build_control(tmp_path / "never.db", lease_held=False)
    try:
        status = second.controller.status()
        assert (status.lease.held, status.lease.lost, status.kill.kill_allowed) == (
            False,
            False,
            False,
        )
    finally:
        await second.close()


# ------------------------------------------------------------- review fixes, round 2 (CONTROL)
#
# Shutdown fails closed (§10.6, §10.12): a kill or disarm whose intent write had not landed
# when the engine stopped is flushed once more, and the run's final record (record_run_end,
# right after controller.stop() in the lifespan) stores armed = false and the pending flag.
# A start whose engine_runs row could not be written refuses to arm, and every intent write
# inserts that row first or raises (retried and alerted), so the next start reads THIS run.


async def _shut_down(env: ControlEnv) -> None:
    """The lifespan's shutdown order (app.main): the controller stops (its final attempt at
    every unsaved intent), the engine run's final record, then everything else."""
    await env.controller.stop()
    await env.controller.record_run_end(env.scheduler.now())
    await env.orders.close()


async def _boot(env: ControlEnv) -> None:
    await env.controller.load_boot_facts()
    env.controller.after_order_manager_start()
    await env.controller.start()
    await env.settle()


async def _decided(env: ControlEnv) -> set[str]:
    """Wait for this start's re-arm decision; the names of the checks that failed."""
    await env.until(lambda: env.controller.this_start.result != "pending", seconds=90)
    return {check.name for check in env.controller.this_start.checks if not check.ok}


def _failing(real: Any, times: int) -> Any:
    """``real`` that raises "database is locked" for its first ``times`` calls."""
    calls = {"n": 0}

    async def write(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] <= times:
            raise OSError("database is locked")
        return await real(*args, **kwargs)

    return write


class _DatabaseDown(Exception):
    pass


class _BrokenSessions:
    def __call__(self) -> Any:
        from sqlalchemy.exc import OperationalError

        raise OperationalError("INSERT INTO engine_runs", {}, Exception("database is locked"))


async def _begin_that_fails(env: ControlEnv) -> None:
    """``runs.begin()`` failing at start, as in the lifespan when the database is down."""
    runs = env.runs
    real = runs._sessionmaker
    runs._sessionmaker = _BrokenSessions()  # type: ignore[assignment]
    try:
        with pytest.raises(Exception, match="database is locked"):
            await runs.begin(
                env.scheduler.now(), lease_held=True, version="t", mode=TradingMode.PAPER
            )
    finally:
        runs._sessionmaker = real
    assert runs.run_id is None
    env.controller.run_record_error = "engine_runs (OperationalError)"


@pytest.mark.parametrize("failures", [1, 1_000], ids=["fails_once", "keeps_failing"])
@pytest.mark.parametrize("what", ["kill", "disarm"])
async def test_a_kill_or_disarm_just_before_a_shutdown_is_never_forgotten(
    tmp_path: Path, what: str, failures: int
) -> None:
    # README: press the kill switch (or disarm) before stopping the engine. Its intent write
    # failed (once, or for good) and the engine stopped before the 1 s retry: the row still
    # said armed, nothing pending, and the next start re-armed itself.
    db = tmp_path / f"stop-{what}-{failures}.db"
    first = await build_control(db)
    await arm(first)
    await first.om.place(intent())
    if what == "kill":
        first.runs.write_kill = _failing(first.runs.write_kill, failures)  # type: ignore[method-assign]
        await first.controller.kill(by="operator")
    else:
        first.runs.write_disarm = _failing(first.runs.write_disarm, failures)  # type: ignore[method-assign]
        await first.controller.disarm("Disarmed by the operator", by="operator")
    await first.settle()  # no virtual time passes: the 1 s retry has not run yet
    assert first.state.armed is False
    assert engine_row(db)["armed"] == 1  # the intent has not landed
    await _shut_down(first)
    row = engine_row(db)
    assert row["armed"] == 0
    assert row["kill_pending" if what == "kill" else "disarm_pending"] == 1
    # Still unsaved after the final attempt: not a clean shutdown.
    assert row["clean_shutdown"] == (1 if failures == 1 else 0)
    second = await _restarted(db, auto_rearm=True)
    try:
        previous = second.controller.previous
        assert previous is not None and previous.armed is False
        await _boot(second)
        assert second.controller.boot_resumed == what
        failed = await _decided(second)
        assert second.controller.this_start.result == "stayed_disarmed"
        assert {"was_armed", "clean_stop"} <= failed
        assert second.state.armed is False
    finally:
        await second.close()


async def test_a_kill_whose_write_hangs_is_recorded_at_shutdown(tmp_path: Path) -> None:
    # A write that hangs past the timeout counts as a failure (the alert fires), and the
    # shutdown's final record stores the kill although its own write never answered.
    env = await _hung_env(tmp_path)
    db = env.db_path
    try:
        env.runs.write_kill = _hang  # type: ignore[method-assign]
        before = env.adapter.cancel_all_calls
        await asyncio.wait_for(
            env.controller.kill(by="operator"), timeout=HANG_CONFIG_TIMEOUT_S + 0.5
        )
        assert await _pump_until(lambda: env.adapter.cancel_all_calls > before, 1.0)
        assert await _pump_until(lambda: "engine_state_unsaved" in env.alerts.kinds(), 3.0), (
            "a hung intent write never raised the alert"
        )
        assert engine_row(db)["armed"] == 1
        loop = asyncio.get_running_loop()
        started = loop.time()
        await env.controller.stop()  # one final attempt, bounded: it hangs too
        assert loop.time() - started < HANG_CONFIG_TIMEOUT_S + 1.0
        assert await env.controller.record_run_end(env.scheduler.now()) is True
    finally:
        await env.orders.close()
    row = engine_row(db)
    assert (row["armed"], row["kill_pending"], row["clean_shutdown"]) == (0, 1, 0)
    assert row["kill_started_at"] is not None
    second = await _restarted(db, auto_rearm=True)
    try:
        await _boot(second)
        failed = await _decided(second)
        assert second.controller.this_start.result == "stayed_disarmed"
        assert {"was_armed", "clean_stop"} <= failed
    finally:
        await second.close()


async def test_final_run_facts(env: ControlEnv) -> None:
    facts = env.controller.final_run_facts()
    assert (facts.disarmed, facts.kill_started_at, facts.disarm_pending, facts.unsaved) == (
        True,
        None,
        False,
        False,
    )
    await arm(env)
    assert env.controller.final_run_facts().disarmed is False  # a clean stop while armed
    env.adapter.cancel_all_errors.extend(ConnectionError("down") for _ in range(50))
    await env.controller.kill(by="operator")
    facts = env.controller.final_run_facts()
    assert facts.disarmed is True and facts.kill_started_at == env.state.kill_started_at
    assert facts.unsaved is False  # its write landed


async def test_an_unsaved_intent_and_a_failed_final_record_alert_at_shutdown(
    env: ControlEnv,
) -> None:
    await arm(env)

    async def down(*_args: Any, **_kwargs: Any) -> bool:
        raise _DatabaseDown("down")

    env.runs.write_kill = down  # type: ignore[method-assign]
    env.runs.end = down  # type: ignore[method-assign]
    await env.controller.kill(by="operator")
    await env.settle()
    await env.controller.stop()
    assert await env.controller.record_run_end(env.scheduler.now()) is False
    alert = env.alerts.alerts[-1]
    assert (alert.kind, alert.title) == (
        "engine_state_unsaved",
        "Engine state not saved at shutdown",
    )
    assert "(kill not saved)" in alert.detail
    assert "Switch re-arm after restart off" in alert.detail


async def test_a_failed_final_record_with_nothing_unsaved_is_quiet(env: ControlEnv) -> None:
    await arm(env)
    await env.controller.disarm("operator", by="operator")
    await env.until(lambda: env.state.arm_state == ArmState.DISARMED)

    async def down(*_args: Any, **_kwargs: Any) -> bool:
        raise _DatabaseDown("down")

    env.runs.end = down  # type: ignore[method-assign]
    await env.controller.stop()
    assert await env.controller.record_run_end(env.scheduler.now()) is False
    assert "engine_state_unsaved" not in env.alerts.kinds()  # the disarm itself is stored


async def test_arming_is_refused_until_this_run_is_recorded(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "unrecorded.db", begin_run=False)
    try:
        await _begin_that_fails(env)
        error = refused(env)
        assert error.code == "engine_busy"
        assert error.message.startswith(
            "This engine run could not be recorded (engine_runs (OperationalError)), so a kill "
            "switch or a disarm could not be saved for the next start."
        )
        await env.controller.ensure_run_recorded()  # the engine loop, 10 s later
        assert env.runs.run_id is not None and env.runs.previous_read is True
        assert env.controller.run_record_error is None
        await arm(env)
    finally:
        await env.close()


async def test_with_the_database_down_a_kill_still_cancels_and_alerts(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "down.db", begin_run=False)
    try:
        await _begin_that_fails(env)

        async def down() -> int:
            raise _DatabaseDown("down")

        env.runs.ensure_row = down  # type: ignore[method-assign]
        before = env.adapter.cancel_all_calls
        await env.controller.kill(by="operator")
        await env.settle()
        assert env.adapter.cancel_all_calls > before  # the cancels start at once
        await env.until(lambda: "engine_state_unsaved" in env.alerts.kinds(), seconds=10)
        assert env.controller.final_run_facts().unsaved is True
    finally:
        await env.close()


async def test_a_kill_in_a_run_that_could_not_be_recorded_reaches_the_next_start(
    tmp_path: Path,
) -> None:
    # Run A armed and crashed. Run B's begin() failed; the operator's kill switch there was
    # silently "written" to no row, and run C read A (armed) and re-armed itself.
    db = tmp_path / "unrecorded-kill.db"
    first = await build_control(db)
    await arm(first)
    await first.close()  # a crash while armed
    second = await build_control(db, begin_run=False)
    await _begin_that_fails(second)
    assert refused(second).code == "engine_busy"
    await second.controller.kill(by="operator")
    await second.until(lambda: second.state.kill_state == KillState.DONE)
    assert "engine_state_unsaved" not in second.alerts.kinds()  # it landed on its own new row
    second_id = second.runs.run_id
    assert second_id is not None
    await second.close()  # a crash
    third = await _restarted(db, auto_rearm=True)
    try:
        previous = third.controller.previous
        assert previous is not None and previous.id == second_id
        assert previous.armed is False and previous.kill_started_at is not None
        await _boot(third)
        failed = await _decided(third)
        assert third.controller.this_start.result == "stayed_disarmed"
        assert {"was_armed", "clean_stop"} <= failed
        assert third.state.armed is False
    finally:
        await third.close()


async def test_a_disarm_in_a_run_that_could_not_be_recorded_reaches_the_next_start(
    tmp_path: Path,
) -> None:
    db = tmp_path / "unrecorded-disarm.db"
    first = await build_control(db)
    await arm(first)
    await first.om.place(intent())
    venue_truth = dict(first.adapter.venue_orders)
    await first.close()  # a crash while armed, the bid still resting
    second = await build_control(db, begin_run=False)
    second.adapter.venue_orders.update(venue_truth)
    await _begin_that_fails(second)
    await second.controller.disarm("Disarmed by the operator", by="operator")
    await second.until(lambda: second.state.arm_state == ArmState.DISARMED)
    await second.controller.wait_disarm()
    assert "engine_state_unsaved" not in second.alerts.kinds()
    second_id = second.runs.run_id
    await second.close()
    third = await _restarted(db, auto_rearm=True)
    try:
        previous = third.controller.previous
        assert previous is not None and previous.id == second_id and previous.armed is False
        await _boot(third)
        failed = await _decided(third)
        assert third.controller.this_start.result == "stayed_disarmed"
        assert "was_armed" in failed
    finally:
        await third.close()


async def test_an_unfinished_kill_the_start_could_not_resume_refuses_arming(
    tmp_path: Path,
) -> None:
    db = tmp_path / "unresumed.db"
    first = await build_control(db)
    await first.runs.write_kill(5, first.scheduler.now())  # a kill that never finished
    await first.close()
    env = await build_control(db, begin_run=False)
    try:
        await _begin_that_fails(env)  # so the start never saw it, and resumed nothing
        await env.controller.ensure_run_recorded()
        assert env.controller.previous_unfinished == "kill switch"
        error = refused(env)
        assert error.code == "engine_busy"
        assert error.message.startswith("The previous engine run's kill switch had not finished")
        assert any("could not be resumed at start" in e for e in events(db))
        await env.controller.kill(by="operator")  # a kill covers it
        await env.until(lambda: env.state.kill_state == KillState.DONE)
        assert env.controller.previous_unfinished is None
        await arm(env)
    finally:
        await env.close()


async def test_arming_is_refused_while_the_previous_run_is_unread(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "unread.db", begin_run=False)
    try:
        await _begin_that_fails(env)
        await env.runs.ensure_row()  # the row landed (an intent write), the read did not yet
        error = refused(env)
        assert error.code == "engine_busy"
        assert error.message.startswith("The previous engine run could not be read at start")
    finally:
        await env.close()
