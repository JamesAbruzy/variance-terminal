"""Re-arm after restart (Phase 4 contract §10.10, D-121): every check of the pure decision,
and the controller's task end to end, including a restart loop, a kill or a disarm during the
60 s wait, live mode, a long downtime and a price that moved while the engine was down."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from control_fakes import ControlEnv, FakeSummary, book, build_control, candle, previous_run
from grid_helpers import grid_config
from orders_fakes import T0

from app.db.models import EngineRunRow, GridRuntimeRow
from app.domain.enums import MarketType, TradingMode, VenueId
from app.engine.rearm import (
    CHECK_ORDER,
    AccountReconcileFacts,
    GridRearmFacts,
    RearmInputs,
    decide_rearm,
    downtime_extremes,
    expected_amount,
    setting_off_decision,
)
from app.engine.state import ArmState, KillState
from app.grid.store import create_grid, set_enabled

D = Decimal
LIGHTER = VenueId.LIGHTER


def grid_facts(**changes: Any) -> GridRearmFacts:
    base = GridRearmFacts(
        grid_id=3,
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        position_key="SOL-PERP",
        market_ready=True,
        has_orders_or_inventory=True,
        has_exposure=True,
        last_ref_price=D("100"),
        stop_state="none",
        stop_price=D("90"),
        venue_position=D("0.4"),
        expected_position=D("0.4"),
        downtime_high=D("101"),
        downtime_low=D("99"),
        current_price=D("100"),
    )
    return replace(base, **changes)


def inputs(**changes: Any) -> RearmInputs:
    base = RearmInputs(
        now=T0,
        setting_on=True,
        mode=TradingMode.PAPER,
        lease_held=True,
        previous=previous_run(),
        rearm_cancelled_reason=None,
        earlier_starts=0,
        accounts=(AccountReconcileFacts(LIGHTER, "main", True, None),),
        problems=(),
        fills_in_transit=False,
        grids=(grid_facts(),),
    )
    return replace(base, **changes)


def failed(**changes: Any) -> dict[str, str]:
    decision = decide_rearm(inputs(**changes))
    assert decision.rearm is False
    return {c.name: c.detail for c in decision.checks if not c.ok}


# --------------------------------------------------------------------------- the decision


def test_every_check_passes() -> None:
    decision = decide_rearm(inputs())
    assert decision.rearm is True
    assert decision.reasons == ()
    assert [c.name for c in decision.checks] == list(CHECK_ORDER)
    assert all(c.ok for c in decision.checks)


def test_every_check_runs_even_when_the_first_fails() -> None:
    decision = decide_rearm(inputs(setting_on=False, mode=TradingMode.LIVE))
    assert [c.name for c in decision.checks] == list(CHECK_ORDER)
    assert decision.reasons == (
        "Re-arm after a restart is off.",
        "TRADING_MODE=live: live trading arrives in Phase 5.",
    )


def test_setting_mode_and_lease() -> None:
    assert failed(setting_on=False) == {"setting": "Re-arm after a restart is off."}
    assert failed(mode=TradingMode.LIVE) == {
        "mode": "TRADING_MODE=live: live trading arrives in Phase 5."
    }
    assert failed(lease_held=False) == {"lease": "This engine does not hold the trading lease."}


def test_was_armed() -> None:
    assert failed(previous=previous_run(armed=False)) == {
        "was_armed": "The engine was not armed when it stopped."
    }


def test_no_previous_run_fails_closed() -> None:
    result = failed(previous=None)
    assert result["was_armed"] == "The engine was not armed when it stopped."
    assert result["clean_stop"] == "There is no record of a previous run."
    assert result["downtime"] == "There is no record of a previous run."


def test_clean_stop() -> None:
    assert failed(previous=previous_run(kill_pending=True)) == {
        "clean_stop": "A disarm or kill had not finished when it stopped."
    }
    assert failed(previous=previous_run(disarm_pending=True)) == {
        "clean_stop": "A disarm or kill had not finished when it stopped."
    }
    # A finished kill after the last arm: stopped by the kill switch.
    killed = previous_run(kill_started_at=T0 - timedelta(minutes=5))
    assert failed(previous=killed) == {"clean_stop": "The engine was stopped by the kill switch."}
    # A kill BEFORE the last arm does not count: the operator armed again afterwards.
    rearmed = previous_run(
        kill_started_at=T0 - timedelta(hours=2), last_arm_at=T0 - timedelta(hours=1)
    )
    assert decide_rearm(inputs(previous=rearmed)).rearm is True


def test_operator_action() -> None:
    assert failed(rearm_cancelled_reason="The operator armed the engine after the start.") == {
        "operator_action": "The operator armed the engine after the start."
    }


def test_downtime() -> None:
    assert decide_rearm(inputs(previous=previous_run(ended_ago_s=29 * 60 + 59))).rearm
    assert failed(previous=previous_run(ended_ago_s=30 * 60)) == {
        "downtime": "It was down 30 min (at most 30)."
    }
    # A crash (no ended_at): measured from last_alive_at.
    crashed = previous_run(ended_ago_s=45 * 60, clean=False)
    assert failed(previous=crashed)["downtime"] == "It was down 45 min (at most 30)."


def test_restart_loop() -> None:
    assert decide_rearm(inputs(earlier_starts=2)).rearm is True
    assert failed(earlier_starts=3) == {"restart_loop": "It restarted 3 times in 15 minutes."}


def test_market_ready() -> None:
    assert failed(grids=(grid_facts(market_ready=False),)) == {
        "market_ready": "Lighter SOL-PERP had no live order book within 60 s."
    }


def test_reconciled() -> None:
    accounts = (AccountReconcileFacts(LIGHTER, "main", False, "ConnectionError"),)
    assert failed(accounts=accounts) == {
        "reconciled": "Orders could not be read back from Lighter: ConnectionError."
    }
    assert failed(problems=("A foreign order rests on SOL-PERP.", "Another one.")) == {
        "reconciled": "2 reconciliation problems: A foreign order rests on SOL-PERP."
    }


def test_positions_match_exactly() -> None:
    assert failed(grids=(grid_facts(venue_position=D("0.5")),)) == {
        "positions_match": "Grid 3: the account holds 0.5, the grids expect 0.4."
    }
    assert failed(fills_in_transit=True) == {
        "positions_match": "Fills are still being applied to the grids."
    }
    assert failed(grids=(grid_facts(expected_position=None),)) == {
        "positions_match": "Grid 3: fills are still being applied."
    }
    assert failed(grids=(grid_facts(venue_position=None),)) == {
        "positions_match": "Grid 3: the account's position could not be read."
    }
    # Trailing zeros do not matter, the value does.
    assert decide_rearm(inputs(grids=(grid_facts(venue_position=D("0.40")),))).rearm


def test_price_move_under_3_percent() -> None:
    assert decide_rearm(inputs(grids=(grid_facts(downtime_high=D("102.99")),))).rearm
    assert failed(grids=(grid_facts(downtime_high=D("103")),)) == {
        "price_move": "SOL-PERP on Lighter moved 3.00% while the engine was down (at most 3%)."
    }
    assert failed(grids=(grid_facts(downtime_low=D("96.5")),)) == {
        "price_move": "SOL-PERP on Lighter moved 3.50% while the engine was down (at most 3%)."
    }


def test_price_move_fails_closed() -> None:
    assert failed(grids=(grid_facts(last_ref_price=None),)) == {
        "price_move": "Grid 3 has no price from before the restart."
    }
    unread = grid_facts(downtime_high=None, downtime_low=None)
    result = failed(grids=(unread,))
    assert result["price_move"] == "Could not read SOL-PERP's prices for the downtime."
    # A grid with no orders and no inventory needs no price.
    idle = grid_facts(has_orders_or_inventory=False, has_exposure=False, last_ref_price=None)
    assert decide_rearm(inputs(grids=(idle,))).rearm


def test_stop_loss() -> None:
    assert failed(grids=(grid_facts(stop_state="exiting"),)) == {
        "stop_loss": "Grid 3's stop loss has already fired."
    }
    assert failed(grids=(grid_facts(stop_state="hit"),)) == {
        "stop_loss": "Grid 3's stop loss has already fired."
    }
    touched = grid_facts(stop_price=D("99"))  # the downtime low was 99
    assert failed(grids=(touched,)) == {
        "stop_loss": "Grid 3's stop loss (99) would have fired while the engine was down."
    }
    no_prices = grid_facts(
        downtime_low=None,
        downtime_high=None,
        current_price=None,
        has_orders_or_inventory=False,
    )
    assert failed(grids=(no_prices,)) == {
        "stop_loss": "Grid 3's stop loss (90) could not be checked: no prices for the downtime."
    }
    no_exposure = grid_facts(stop_price=D("99.5"), has_exposure=False)
    assert decide_rearm(inputs(grids=(no_exposure,))).rearm


def test_setting_off_decision_shows_only_the_setting() -> None:
    decision = setting_off_decision()
    assert decision.rearm is False
    assert [c.name for c in decision.checks] == ["setting"]
    assert decision.reasons == ("Re-arm after a restart is off.",)


def minutes(first: int, last: int, *, high: str = "101", low: str = "99") -> list[Any]:
    """One 1-minute candle per minute from ``T0 + first`` to ``T0 + last`` minutes."""
    return [candle(T0 + timedelta(minutes=m), high=high, low=low) for m in range(first, last + 1)]


def test_downtime_extremes() -> None:
    since = T0 - timedelta(minutes=10)
    now = T0
    candles = [
        candle(T0 - timedelta(minutes=12), high="150", low="50"),  # before the downtime
        candle(T0 - timedelta(minutes=10), high="100.5", low="99.5"),
        candle(T0 - timedelta(minutes=9), high="102", low="98"),
        candle(T0 - timedelta(minutes=8), high="101", low="97.5"),
        *minutes(-7, -1, high="100.5", low="99.5"),
    ]
    extremes = downtime_extremes(candles, D("100"), since=since, now=now)
    assert extremes == (D("102"), D("97.5"))
    assert downtime_extremes(candles, D("105"), since=since, now=now) == (D("105"), D("97.5"))
    assert downtime_extremes(candles, None, since=since, now=now) == (None, None)


def test_downtime_extremes_fail_closed_without_full_coverage() -> None:
    # Fail closed: only a minute-by-minute record of the whole downtime can prove the price
    # stayed inside 3 % and no stop would have fired (D-121). The current price alone never does.
    since = T0 - timedelta(minutes=10)
    now = T0 + timedelta(seconds=20)
    full = minutes(-10, 0)
    assert downtime_extremes(full, D("100"), since=since, now=now) == (D("101"), D("99"))
    # An empty answer (a thin market, or a venue that sent nothing).
    assert downtime_extremes([], D("100"), since=since, now=now) == (None, None)
    # Only the last 3 minutes: the start of the downtime is not covered.
    assert downtime_extremes(minutes(-2, 0), D("100"), since=since, now=now) == (None, None)
    # Only old candles (before the downtime): nothing covers it.
    old = minutes(-30, -11)
    assert downtime_extremes(old, D("100"), since=since, now=now) == (None, None)
    # A gap in the middle: a missing minute could have hidden a 5 % spike.
    gap = [c for c in full if c.open_time != T0 - timedelta(minutes=5)]
    assert downtime_extremes(gap, D("100"), since=since, now=now) == (None, None)
    # A stale newest candle: the last minutes are not covered.
    stale = minutes(-10, -3)
    assert downtime_extremes(stale, D("100"), since=since, now=now) == (None, None)
    # A repeated minute is not a clean record either.
    doubled = [*full, candle(T0 - timedelta(minutes=4), high="101", low="99")]
    assert downtime_extremes(doubled, D("100"), since=since, now=now) == (None, None)
    # The current minute's candle may not exist yet: the previous minute is enough.
    assert downtime_extremes(minutes(-10, -1), D("100"), since=since, now=now) == (
        D("101"),
        D("99"),
    )
    # The first candle may open up to 1 minute after the start (since is not minute-aligned).
    late_since = T0 - timedelta(minutes=10, seconds=30)
    assert downtime_extremes(full, D("100"), since=late_since, now=now) == (D("101"), D("99"))
    # Order does not matter.
    assert downtime_extremes(list(reversed(full)), D("100"), since=since, now=now) == (
        D("101"),
        D("99"),
    )


def test_expected_amount() -> None:
    assert expected_amount({}, "SOL-PERP") == D("0")
    assert expected_amount({"SOL-PERP": D("1.5")}, "SOL-PERP") == D("1.5")
    assert expected_amount({"SOL-PERP": None}, "SOL-PERP") is None


# --------------------------------------------------------------------------- the task


async def started(env: ControlEnv) -> None:
    await env.controller.load_boot_facts()
    env.controller.after_order_manager_start()
    await env.controller.start()
    await env.settle()


async def decided(env: ControlEnv, seconds: float = 90) -> None:
    await env.until(lambda: env.controller.this_start.result != "pending", seconds=seconds)


async def add_grid(env: ControlEnv, *, last_ref: str | None = "100") -> int:
    record = await create_grid(env.orders.sessionmaker, grid_config(), T0)
    await set_enabled(env.orders.sessionmaker, record.id, True, T0)
    async with env.orders.sessionmaker() as session:
        session.add(
            GridRuntimeRow(
                grid_id=record.id,
                config_revision=1,
                last_ref_price=None if last_ref is None else D(last_ref),
                last_ref_at=T0 - timedelta(minutes=2),
            )
        )
        await session.commit()
    return record.id


async def test_setting_off(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "off.db", previous=previous_run())
    try:
        await started(env)
        assert env.controller.this_start.result == "off"
        assert env.state.armed is False
        status = env.controller.status()
        assert status.auto_rearm.this_start is not None
        assert status.auto_rearm.this_start.reasons == ["Re-arm after a restart is off."]
        assert "rearm" not in env.alerts.kinds()  # setting off: event log only
    finally:
        await env.close()


async def test_rearms_when_every_check_passes(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "ok.db", previous=previous_run(), auto_rearm=True)
    try:
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "rearmed"
        assert env.state.arm_state == ArmState.ARMED
        assert "rearm" in env.alerts.kinds()
        async with env.orders.sessionmaker() as session:
            row = await session.get(EngineRunRow, env.runs.run_id)
            assert row is not None
            assert row.rearm is not None and row.rearm["rearm"] is True
            assert row.armed is True
    finally:
        await env.close()


async def test_a_restart_loop_stays_disarmed(tmp_path: Path) -> None:
    db = tmp_path / "loop.db"
    env = await build_control(db, previous=previous_run(), auto_rearm=True, begin_run=False)
    try:
        for minutes in (12, 8, 4):
            async with env.orders.sessionmaker() as session:
                at = T0 - timedelta(minutes=minutes)
                session.add(
                    EngineRunRow(started_at=at, last_alive_at=at, lease_held=True, armed=True)
                )
                await session.commit()
        await env.runs.begin(T0, lease_held=True, version="t", mode=TradingMode.PAPER)
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert "It restarted 3 times in 15 minutes." in env.controller.this_start.reasons
        assert env.state.armed is False
    finally:
        await env.close()


async def test_a_kill_during_the_wait_keeps_the_engine_disarmed(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "kill.db", previous=previous_run(), auto_rearm=True)
    try:
        await add_grid(env)  # its market has no live book yet: the task waits
        await started(env)
        await env.advance(10)
        assert env.controller.this_start.result == "pending"
        await env.controller.kill(by="operator")
        env.market.books[(LIGHTER, "SOL-PERP")] = book()
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
        reasons = " ".join(env.controller.this_start.reasons)
        assert "The operator disarmed or used the kill switch after the start." in reasons
    finally:
        await env.close()


async def test_an_operator_disarm_during_the_wait_wins(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "disarm.db", previous=previous_run(), auto_rearm=True)
    try:
        await add_grid(env)
        await started(env)
        await env.advance(5)
        await env.controller.disarm("Disarmed by the operator", by="operator")
        env.market.books[(LIGHTER, "SOL-PERP")] = book()
        env.supervisor.expected[(LIGHTER, "main")] = {}
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
    finally:
        await env.close()


async def test_switching_rearm_off_during_the_wait_wins(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "off2.db", previous=previous_run(), auto_rearm=True)
    try:
        await add_grid(env)
        await started(env)
        env.controller.cancel_rearm_by_setting()
        env.market.books[(LIGHTER, "SOL-PERP")] = book()
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert "The operator switched re-arm off after the start." in (
            env.controller.this_start.reasons
        )
    finally:
        await env.close()


async def test_live_mode_never_rearms(tmp_path: Path) -> None:
    env = await build_control(
        tmp_path / "live.db", previous=previous_run(), auto_rearm=True, mode=TradingMode.LIVE
    )
    try:
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
    finally:
        await env.close()


async def test_a_long_downtime_stays_disarmed(tmp_path: Path) -> None:
    previous = previous_run(ended_ago_s=40 * 60)
    env = await build_control(tmp_path / "long.db", previous=previous, auto_rearm=True)
    try:
        await started(env)
        await decided(env)
        assert "It was down 40 min (at most 30)." in env.controller.this_start.reasons
    finally:
        await env.close()


async def test_a_price_move_while_down_stays_disarmed(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "move.db", previous=previous_run(), auto_rearm=True)
    try:
        grid_id = await add_grid(env, last_ref="100")
        env.market.books[(LIGHTER, "SOL-PERP")] = book(
            bids=(("99.9", "1"),), asks=(("100.1", "1"),)
        )
        # Every minute of the downtime (it stopped 1 minute ago; the window starts 1 minute
        # before that), one of them up to 104.
        env.market.candle_data[(LIGHTER, "SOL-PERP")] = [
            candle(T0 - timedelta(minutes=2), high="100.5", low="99.5"),
            candle(T0 - timedelta(minutes=1), high="104", low="100"),
            candle(T0, high="100.5", low="99.5"),
        ]
        env.supervisor.summary_map[grid_id] = FakeSummary(inventory_size=D("0.4"))
        env.supervisor.expected[(LIGHTER, "main")] = {"SOL-PERP": D("0.4")}
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        reasons = env.controller.this_start.reasons
        assert "SOL-PERP on Lighter moved 4.00% while the engine was down (at most 3%)." in reasons
    finally:
        await env.close()


async def test_unreadable_candles_fail_closed(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "nocandles.db", previous=previous_run(), auto_rearm=True)
    try:
        grid_id = await add_grid(env)
        env.market.books[(LIGHTER, "SOL-PERP")] = book()
        env.market.candle_data[(LIGHTER, "SOL-PERP")] = ConnectionError("down")
        env.supervisor.summary_map[grid_id] = FakeSummary(inventory_size=D("0.4"))
        await started(env)
        await decided(env)
        assert "Could not read SOL-PERP's prices for the downtime." in (
            env.controller.this_start.reasons
        )
        assert env.state.armed is False
    finally:
        await env.close()


async def test_the_arm_path_still_checks_at_the_end(tmp_path: Path) -> None:
    # Every re-arm check passes, but the arm itself refuses (no trading adapter): stays
    # disarmed with the arm's own reason.
    env = await build_control(
        tmp_path / "noadapter.db",
        previous=previous_run(),
        auto_rearm=True,
        market_data_enabled=False,
    )
    try:
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert any("MARKET_DATA_ENABLED=false" in r for r in env.controller.this_start.reasons)
        assert env.state.kill_state == KillState.IDLE
    finally:
        await env.close()


@pytest.mark.parametrize("result", ["off", "rearmed", "stayed_disarmed"])
def test_this_start_results_are_the_api_values(result: str) -> None:
    from app.api.schemas import RearmThisStartOut

    RearmThisStartOut(result=result, decided_at=None, reasons=[], checks=[])  # type: ignore[arg-type]


# --------------------------------------------------------------------------- fail-closed prices


@dataclass(frozen=True)
class _Position:
    symbol: str
    market_type: MarketType
    size: str


@dataclass(frozen=True)
class _AccountView:
    positions: tuple[_Position, ...]
    balances: tuple[Any, ...] = ()


class MatchingBroker:
    """A paper venue whose account holds exactly what the grid expects (positions_match)."""

    def __init__(self, size: str) -> None:
        self.size = size

    def account_view(self, venue: VenueId, account: str) -> _AccountView:
        return _AccountView((_Position("SOL-PERP", MarketType.PERP, self.size),))

    def halted(self) -> dict[VenueId, str]:
        return {}

    def halted_since(self, venue: VenueId) -> None:
        return None


def full_downtime() -> list[Any]:
    """Every minute from the window's start (stopped 1 min ago, minus 1 min) to now."""
    return [candle(T0 + timedelta(minutes=m), high="100.5", low="99.5") for m in range(-2, 1)]


async def holding_env(
    tmp_path: Path,
    name: str,
    *,
    candles: list[Any],
    previous: Any = None,
) -> tuple[ControlEnv, int]:
    """A grid holding 0.4 SOL with its stop at 98 and its last price 100, the book at
    99.9 / 100.1, the account matching: every check but the prices passes."""
    env = await build_control(tmp_path / name, previous=previous or previous_run(), auto_rearm=True)
    grid_id = await add_grid(env, last_ref="100")
    env.market.books[(LIGHTER, "SOL-PERP")] = book(bids=(("99.9", "1"),), asks=(("100.1", "1"),))
    env.market.candle_data[(LIGHTER, "SOL-PERP")] = candles
    env.supervisor.summary_map[grid_id] = FakeSummary(inventory_size=D("0.4"), stop_price=D("98"))
    env.supervisor.expected[(LIGHTER, "main")] = {"SOL-PERP": D("0.4")}
    env.controller.broker = MatchingBroker("0.4")
    return env, grid_id


def failed_checks(env: ControlEnv) -> dict[str, str]:
    return {c.name: c.detail for c in env.controller.this_start.checks if not c.ok}


async def test_full_candle_coverage_rearms(tmp_path: Path) -> None:
    # The control case for the two below: with every minute of the downtime, it re-arms.
    env, _grid = await holding_env(tmp_path, "covered.db", candles=full_downtime())
    try:
        await started(env)
        await decided(env)
        assert failed_checks(env) == {}
        assert env.controller.this_start.result == "rearmed"
        assert env.state.arm_state == ArmState.ARMED
    finally:
        await env.close()


async def test_no_candles_stays_disarmed(tmp_path: Path) -> None:
    # An empty answer (a thin market): the current price alone must not pass price_move or
    # stop_loss.
    env, grid_id = await holding_env(tmp_path, "empty.db", candles=[])
    try:
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
        assert failed_checks(env) == {
            "price_move": "Could not read SOL-PERP's prices for the downtime.",
            "stop_loss": (
                f"Grid {grid_id}'s stop loss (98) could not be checked: no prices for the downtime."
            ),
        }
    finally:
        await env.close()


async def test_candles_covering_part_of_the_downtime_stay_disarmed(tmp_path: Path) -> None:
    # Down 10 minutes, but the venue sent only the last 3: the first 7 are unknown.
    last_three = [candle(T0 + timedelta(minutes=m), high="100.5", low="99.5") for m in range(-2, 1)]
    env, _grid = await holding_env(
        tmp_path,
        "partial.db",
        candles=last_three,
        previous=previous_run(ended_ago_s=600),
    )
    try:
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert set(failed_checks(env)) == {"price_move", "stop_loss"}
        assert "Could not read SOL-PERP's prices for the downtime." in (
            env.controller.this_start.reasons
        )
    finally:
        await env.close()


# --------------------------------------------------------------------------- switching re-arm off

MSG_REARM_OFF = "The operator switched re-arm off after the start."


def api_request(env: ControlEnv) -> Any:
    """What ``app.api.engine.update_settings`` reads from its request."""
    state = SimpleNamespace(
        engine_control=env.controller,
        sessionmaker=env.orders.sessionmaker,
        clock=env.scheduler.now,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def live_book() -> Any:
    return book(bids=(("99.9", "1"),), asks=(("100.1", "1"),))


async def test_switching_rearm_off_stops_the_rearm_even_when_the_write_fails(
    tmp_path: Path,
) -> None:
    from app.api.engine import update_settings
    from app.api.schemas import EngineSettingsUpdate

    env, _grid = await holding_env(tmp_path, "off-fails.db", candles=full_downtime())
    try:
        del env.market.books[(LIGHTER, "SOL-PERP")]  # no book yet: the re-arm task waits
        await started(env)
        await env.advance(3)
        assert env.controller.this_start.result == "pending"

        async def broken(key: str, value: str | None) -> None:
            raise OSError("database is locked")

        env.store._write = broken  # type: ignore[method-assign]
        with pytest.raises(OSError):
            await update_settings(api_request(env), EngineSettingsUpdate(auto_rearm=False))
        # This start's re-arm is cancelled although the write failed; the stored setting still
        # says ON (a restart would read ON), and so does the status.
        assert env.controller.rearm_cancelled_reason == MSG_REARM_OFF
        assert env.store.auto_rearm is True
        env.market.books[(LIGHTER, "SOL-PERP")] = live_book()
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
        assert failed_checks(env) == {"operator_action": MSG_REARM_OFF}
    finally:
        await env.close()


async def test_switching_rearm_off_stops_the_rearm_while_the_write_is_slow(
    tmp_path: Path,
) -> None:
    from app.api.engine import update_settings
    from app.api.schemas import EngineSettingsUpdate

    env, _grid = await holding_env(tmp_path, "off-slow.db", candles=full_downtime())
    try:
        del env.market.books[(LIGHTER, "SOL-PERP")]
        await started(env)
        await env.advance(3)
        release = asyncio.Event()
        original = env.store._write

        async def slow(key: str, value: str | None) -> None:
            await release.wait()
            await original(key, value)

        env.store._write = slow  # type: ignore[method-assign]
        answer = asyncio.create_task(
            update_settings(api_request(env), EngineSettingsUpdate(auto_rearm=False))
        )
        await asyncio.sleep(0)  # the handler runs up to its write
        # The re-arm decides while the write is still on its way: it must not arm.
        env.market.books[(LIGHTER, "SOL-PERP")] = live_book()
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
        release.set()
        status = await answer
        assert status.auto_rearm.enabled is False
        assert env.state.armed is False
    finally:
        await env.close()


async def test_the_final_check_reads_the_setting_again(tmp_path: Path) -> None:
    # Belt and braces: a setting that went OFF between the decision and the arm (without the
    # API's cancel) still keeps the engine disarmed.
    env, _grid = await holding_env(tmp_path, "final.db", candles=full_downtime())
    try:
        gather = env.controller.gather_rearm_inputs

        async def gather_then_switch_off() -> Any:
            inputs = await gather()
            env.store._auto_rearm = False
            return inputs

        env.controller.gather_rearm_inputs = gather_then_switch_off  # type: ignore[method-assign]
        await started(env)
        await decided(env)
        assert env.controller.this_start.result == "stayed_disarmed"
        assert env.state.armed is False
        assert failed_checks(env) == {"operator_action": MSG_REARM_OFF}
    finally:
        await env.close()
