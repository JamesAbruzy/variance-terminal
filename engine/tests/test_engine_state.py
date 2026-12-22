"""EngineState: always DISARMED at construction (spec safety rule 1), and the arm / disarm /
kill state machine with its generations (Phase 4 contract §10.5, D-132)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from helpers import START_TIME

from app.domain.enums import TradingMode
from app.engine.state import ArmRefused, ArmState, EngineState, KillState

LATER = START_TIME + timedelta(seconds=5)


def fresh() -> EngineState:
    return EngineState.create(TradingMode.PAPER, START_TIME)


def test_create_is_disarmed() -> None:
    state = fresh()
    assert state.armed is False
    assert state.armed_since is None
    assert state.arm_state == ArmState.DISARMED
    assert state.kill_state == KillState.IDLE
    assert state.arm_generation == 0
    assert state.lease_held is False
    assert state.started_at == START_TIME
    assert state.trading_mode == TradingMode.PAPER
    assert state.disarm_reason == "Engine started (every start is DISARMED)."


def test_live_mode_is_still_disarmed() -> None:
    assert EngineState.create(TradingMode.LIVE, START_TIME).armed is False


@pytest.mark.parametrize(
    "field",
    ["armed", "armed_since", "arm_state", "kill_state", "arm_generation", "lease_held"],
)
def test_no_arm_field_can_be_passed_to_the_constructor(field: str) -> None:
    value: object = {
        "armed": True,
        "armed_since": START_TIME,
        "arm_state": ArmState.ARMED,
        "kill_state": KillState.IDLE,
        "arm_generation": 7,
        "lease_held": True,
    }[field]
    with pytest.raises(TypeError):
        EngineState(trading_mode=TradingMode.PAPER, started_at=START_TIME, **{field: value})  # type: ignore[arg-type]


def test_naive_started_at_rejected() -> None:
    with pytest.raises(ValueError):
        EngineState.create(TradingMode.PAPER, datetime(2026, 10, 9, 12))


def test_snapshot_defaults() -> None:
    snapshot = fresh().snapshot()
    assert snapshot.model_dump(mode="json") == {
        "armed": False,
        "armed_since": None,
        "started_at": "2026-10-09T12:00:00.000Z",
        "auto_resume": False,
        "grids_running": 0,
        "grids_total": 0,
        "open_orders": 0,
        "parked_exits": 0,
        "rate_budget_remaining": None,
        "last_loop_at": None,
        "last_venue_read_at": None,
        "arm_state": "disarmed",
        "kill_state": "idle",
        "lease_held": False,
        "lease_lost": False,
        "kill_allowed": False,
    }


# --------------------------------------------------------------------------- arm


@pytest.mark.parametrize("text", ["arm", "Arm", " ARM", "ARM ", "", "ARMED", "ＡＲＭ"])
def test_arming_needs_exactly_ARM(text: str) -> None:
    state = fresh()
    with pytest.raises(ArmRefused) as refused:
        state.begin_arm(text)
    assert refused.value.code == "arm_confirm_mismatch"
    assert refused.value.message == "Type ARM (in capitals) to arm the engine."
    assert state.arm_state == ArmState.DISARMED
    assert state.arm_generation == 0


def test_arm_then_complete() -> None:
    state = fresh()
    generation = state.begin_arm("ARM")
    assert state.arm_state == ArmState.ARMING
    assert state.armed is False  # not armed until complete_arm
    assert state.complete_arm(generation, LATER) is True
    assert state.armed is True
    assert state.arm_state == ArmState.ARMED
    assert state.armed_since == LATER
    assert state.disarm_reason is None
    assert state.snapshot().arm_state == "armed"


def test_a_stale_complete_arm_is_a_no_op() -> None:
    state = fresh()
    generation = state.begin_arm("ARM")
    state.begin_kill(LATER)  # a kill lands while the arm is finishing
    assert state.complete_arm(generation, LATER) is False
    assert state.armed is False
    assert state.arm_state == ArmState.DISARMED
    assert state.kill_state == KillState.RUNNING


def test_abort_arm_goes_back_to_disarmed() -> None:
    state = fresh()
    generation = state.begin_arm("ARM")
    state.abort_arm(generation, "a check failed")
    assert state.arm_state == ArmState.DISARMED
    assert state.disarm_reason == "a check failed"
    state.abort_arm(generation, "again")  # no longer arming: nothing changes
    assert state.disarm_reason == "a check failed"


def test_arming_refused_while_a_kill_runs_or_not_disarmed() -> None:
    state = fresh()
    state.begin_kill(START_TIME)
    with pytest.raises(ArmRefused) as refused:
        state.begin_arm("ARM")
    assert refused.value.code == "kill_in_progress"
    state.finish_kill(0, LATER)
    generation = state.begin_arm("ARM")
    with pytest.raises(ArmRefused) as busy:
        state.begin_arm("ARM")
    assert busy.value.code == "engine_busy"
    assert state.complete_arm(generation, LATER)


# --------------------------------------------------------------------------- disarm


def test_disarm_clears_armed_at_once() -> None:
    state = fresh()
    state.complete_arm(state.begin_arm("ARM"), START_TIME)
    generation = state.begin_disarm("operator")
    assert state.armed is False  # the permit refuses from this instant
    assert state.armed_since is None
    assert state.arm_state == ArmState.DISARMING
    assert state.disarm_reason == "operator"
    assert state.complete_disarm(generation) is True
    assert state.arm_state == ArmState.DISARMED


def test_a_stale_complete_disarm_is_a_no_op() -> None:
    state = fresh()
    state.complete_arm(state.begin_arm("ARM"), START_TIME)
    generation = state.begin_disarm("operator")
    state.begin_kill(LATER)
    assert state.complete_disarm(generation) is False
    assert state.arm_state == ArmState.DISARMED
    assert state.kill_state == KillState.RUNNING


def test_every_begin_bumps_the_generation() -> None:
    state = fresh()
    a = state.begin_arm("ARM")
    state.complete_arm(a, START_TIME)
    d = state.begin_disarm("x")
    state.complete_disarm(d)
    k = state.begin_kill(LATER)
    assert (a, d, k) == (1, 2, 3)
    assert state.arm_generation == 3


# --------------------------------------------------------------------------- kill


def test_kill_from_armed_disarms_at_once() -> None:
    state = fresh()
    state.complete_arm(state.begin_arm("ARM"), START_TIME)
    generation = state.begin_kill(LATER)
    assert state.armed is False
    assert state.arm_state == ArmState.DISARMED
    assert state.kill_state == KillState.RUNNING
    assert state.kill_started_at == LATER
    state.finish_kill(generation, LATER + timedelta(seconds=3))
    assert state.kill_state == KillState.DONE
    assert state.kill_finished_at == LATER + timedelta(seconds=3)
    assert state.armed is False
    assert "Positions were NOT closed" in (state.disarm_reason or "")
    snapshot = state.snapshot()
    assert (snapshot.kill_state, snapshot.arm_state) == ("done", "disarmed")


def test_set_lease() -> None:
    state = fresh()
    state.set_lease(True)
    assert state.snapshot().lease_held is True
    assert (state.lease_lost, state.kill_allowed) == (False, True)
    state.set_lease(False)
    assert state.lease_held is False
    # Never held (or held and given up): the kill switch reaches nothing.
    assert (state.lease_lost, state.kill_allowed) == (False, False)


def test_a_lost_lease_keeps_the_kill_switch_reachable() -> None:
    state = fresh()
    state.set_lease(True)
    state.set_lease(False, lost=True)
    snapshot = state.snapshot()
    assert (snapshot.lease_held, snapshot.lease_lost, snapshot.kill_allowed) == (
        False,
        True,
        True,
    )
    state.set_lease(True)  # regained
    assert (state.lease_lost, state.kill_allowed) == (False, True)
    state.set_lease(True, lost=True)  # "lost" only means something without the lease
    assert state.lease_lost is False
