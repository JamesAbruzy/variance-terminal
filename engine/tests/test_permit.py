"""The paper trading permit (Phase 4 contract §10.3, D-104): its nine rules in order, the
late binding, fail-closed errors, and that it is useless on a real adapter."""

from __future__ import annotations

import contextvars
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from orders_fakes import FakeTradingAdapter, fake_meta, owner

from app.core.config import Settings
from app.domain.enums import OrderType, Side, TimeInForce, TradingMode, VenueId
from app.domain.models import OrderRequest
from app.engine.permit import (
    MSG_CALL_NOT_ACTIVE,
    MSG_CHECK_FAILED,
    MSG_DISARMED,
    MSG_KILL_RUNNING,
    MSG_LIVE_MODE,
    MSG_NO_LEASE,
    MSG_NOT_GRID_ORDER,
    MSG_OUTSIDE_ORDER_MANAGER,
    MSG_STARTING,
    LateBound,
    make_paper_permit,
)
from app.engine.state import EngineState
from app.orders.context import order_context
from app.orders.types import OrderPurpose
from app.venues.base import (
    MSG_PAPER_PERMIT_ON_REAL_ADAPTER,
    OrderRejectedLocally,
    PaperPermit,
)
from app.venues.stubs import STUB_CLASSES

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
GRID = owner(1, OrderPurpose.BID, 0, 3)


def armed_state(mode: TradingMode = TradingMode.PAPER) -> EngineState:
    state = EngineState.create(mode, NOW)
    state.set_lease(True)
    state.complete_arm(state.begin_arm("ARM"), NOW)
    return state


def permit_for(
    state: EngineState,
    *,
    lease: bool = True,
    active: bool = True,
    gate: str | None = None,
) -> PaperPermit:
    return make_paper_permit(
        state,
        lease_held=lambda: lease,
        active_call=lambda call_id: active,
        grid_gate=lambda o: gate,
    )


def test_allowed_inside_an_active_grid_call() -> None:
    permit = permit_for(armed_state())
    with order_context(GRID, 1):
        assert permit() is True


def test_rule_1_kill_running_wins_over_everything() -> None:
    state = armed_state()
    state.begin_kill(NOW)
    with order_context(GRID, 1):
        assert permit_for(state)() == MSG_KILL_RUNNING


def test_rule_2_disarmed() -> None:
    state = EngineState.create(TradingMode.PAPER, NOW)
    state.set_lease(True)
    with order_context(GRID, 1):
        assert permit_for(state)() == MSG_DISARMED


def test_rule_2_arming_is_not_armed() -> None:
    state = EngineState.create(TradingMode.PAPER, NOW)
    state.set_lease(True)
    state.begin_arm("ARM")  # not completed
    with order_context(GRID, 1):
        assert permit_for(state)() == MSG_DISARMED


def test_rule_2_disarming_refuses_at_once() -> None:
    state = armed_state()
    state.begin_disarm("operator")
    with order_context(GRID, 1):
        assert permit_for(state)() == MSG_DISARMED


def test_rule_3_live_mode() -> None:
    # An armed live engine cannot exist through the controller; the permit refuses anyway.
    state = armed_state(TradingMode.LIVE)
    with order_context(GRID, 1):
        assert permit_for(state)() == MSG_LIVE_MODE


def test_rule_4_no_lease() -> None:
    with order_context(GRID, 1):
        assert permit_for(armed_state(), lease=False)() == MSG_NO_LEASE
    state = armed_state()
    state.set_lease(False)  # the controller noticed a lost lease
    with order_context(GRID, 1):
        assert permit_for(state)() == MSG_NO_LEASE


def test_rule_5_outside_the_order_manager() -> None:
    assert permit_for(armed_state())() == MSG_OUTSIDE_ORDER_MANAGER


def test_rule_6_a_call_that_is_no_longer_active() -> None:
    with order_context(GRID, 1):
        assert permit_for(armed_state(), active=False)() == MSG_CALL_NOT_ACTIVE


def test_rule_6_a_stray_task_that_copied_the_context_is_refused() -> None:
    # A context copied into a timer or task keeps the order context, but the call id is not
    # active any more once the order manager's call returned.
    active: set[int] = {7}
    permit = make_paper_permit(
        armed_state(),
        lease_held=lambda: True,
        active_call=lambda call_id: call_id in active,
        grid_gate=lambda o: None,
    )
    with order_context(GRID, 7):
        copied = contextvars.copy_context()
    assert copied.run(permit) is True
    active.clear()
    assert copied.run(permit) == MSG_CALL_NOT_ACTIVE


def test_rule_7_only_grid_orders() -> None:
    with order_context(owner(None, OrderPurpose.BID, None, None), 1):
        assert permit_for(armed_state())() == MSG_NOT_GRID_ORDER


def test_rule_8_the_grid_gate() -> None:
    reason = "Grid 1 cannot place bids now (observe)."
    with order_context(GRID, 1):
        assert permit_for(armed_state(), gate=reason)() == reason
    with order_context(GRID, 1):
        # A blank reason still refuses (fail closed).
        assert permit_for(armed_state(), gate="")() == MSG_CHECK_FAILED


def test_the_gate_sees_the_owner_and_its_epoch() -> None:
    seen: list[object] = []

    def gate(o: object) -> str | None:
        seen.append(o)
        return None

    permit = make_paper_permit(
        armed_state(), lease_held=lambda: True, active_call=lambda c: True, grid_gate=gate
    )
    with order_context(GRID, 1):
        assert permit() is True
    assert seen == [GRID]


def test_late_bound_callables_refuse_until_bound() -> None:
    active: LateBound[bool] = LateBound("active_call")
    gate: LateBound[str | None] = LateBound("grid_gate")
    permit = make_paper_permit(
        armed_state(), lease_held=lambda: True, active_call=active, grid_gate=gate
    )
    with order_context(GRID, 1):
        assert permit() == MSG_STARTING
    active.bind(lambda call_id: True)
    with order_context(GRID, 1):
        assert permit() == MSG_STARTING  # the gate is still unbound
    gate.bind(lambda o: None)
    with order_context(GRID, 1):
        assert permit() is True
    assert active.bound and gate.bound


def test_an_error_in_a_check_refuses() -> None:
    def broken(o: object) -> str | None:
        raise RuntimeError("bug")

    permit = make_paper_permit(
        armed_state(), lease_held=lambda: True, active_call=lambda c: True, grid_gate=broken
    )
    with order_context(GRID, 1):
        assert permit() == MSG_CHECK_FAILED


def test_a_non_true_answer_from_active_call_refuses() -> None:
    permit = make_paper_permit(
        armed_state(),
        lease_held=lambda: True,
        active_call=lambda c: 1,  # type: ignore[arg-type,return-value]
        grid_gate=lambda o: None,
    )
    with order_context(GRID, 1):
        assert permit() == MSG_CALL_NOT_ACTIVE


def test_it_is_a_paper_permit() -> None:
    permit = permit_for(armed_state())
    assert isinstance(permit, PaperPermit)
    assert permit.paper_only is True


# --------------------------------------------------------------------------- real adapters


def test_a_real_adapter_refuses_the_engine_permit_in_its_constructor() -> None:
    settings = Settings(_env_file=None)
    with pytest.raises(TypeError):
        STUB_CLASSES[VenueId.OKX](settings, trading_permit=permit_for(armed_state()))


async def test_a_real_adapter_given_the_permit_anyway_refuses_every_order() -> None:
    # Bypass the constructor check: the base-class gate still refuses before anything else.
    settings = Settings(_env_file=None)
    adapter = STUB_CLASSES[VenueId.OKX](settings)
    adapter._trading_permit = permit_for(armed_state())  # type: ignore[attr-defined]
    request = OrderRequest(
        venue=VenueId.OKX,
        account="main",
        symbol="SOL-PERP",
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.POST_ONLY,
        price=Decimal("100"),
        size=Decimal("1"),
        post_only=True,
        client_id="5",
    )
    with order_context(GRID, 1), pytest.raises(OrderRejectedLocally) as refused:
        await adapter.place_order(request)
    assert MSG_PAPER_PERMIT_ON_REAL_ADAPTER in refused.value.errors


async def test_a_paper_adapter_with_the_permit_sends_only_inside_an_active_call() -> None:
    state = armed_state()
    active: set[int] = set()
    permit = make_paper_permit(
        state,
        lease_held=lambda: True,
        active_call=lambda c: c in active,
        grid_gate=lambda o: None,
    )
    adapter = FakeTradingAdapter.for_venue(VenueId.LIGHTER)(
        trading_permit=permit, metas=[fake_meta()]
    )
    request = OrderRequest(
        venue=VenueId.LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.POST_ONLY,
        price=Decimal("100.00"),
        size=Decimal("0.200"),
        post_only=True,
        client_id="9",
    )
    with pytest.raises(OrderRejectedLocally):
        await adapter.place_order(request)  # no order context
    with order_context(GRID, 3), pytest.raises(OrderRejectedLocally):
        await adapter.place_order(request)  # not an active call
    active.add(3)
    with order_context(GRID, 3):
        order = await adapter.place_order(request)
    assert order.client_id == "9"
    assert adapter.submitted == [request]
