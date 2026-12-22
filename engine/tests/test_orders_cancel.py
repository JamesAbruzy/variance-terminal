"""Cancel: a persisted request kept until the order is terminal (Part 5 §6.5, D-130)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from helpers import query_db
from orders_fakes import (
    FakeTradingAdapter,
    OrderEnv,
    build_order_manager,
    crash_order_manager,
    intent,
    wait_for,
)

from app.domain.enums import OrderState, VenueId
from app.orders.reconcile import ReconcileReport
from app.orders.records import ManagedOrder
from app.orders.types import CancelReason, OrderPurpose, Priority, RequestKind

LIGHTER = VenueId.LIGHTER


@pytest.fixture
async def env(tmp_path: Path) -> OrderEnv:
    env = await build_order_manager(tmp_path / "cancel.db")
    yield env  # type: ignore[misc]
    await env.close()


def _record(env: OrderEnv, client_id: str) -> ManagedOrder:
    record = env.om.order(LIGHTER, "main", client_id)
    assert record is not None
    return record


def _timed_cancels(adapter: FakeTradingAdapter, times: list[datetime]) -> None:
    """Record when each cancel attempt reaches the adapter."""
    original = adapter.cancel_order

    async def timed(symbol: str, **kwargs: Any) -> None:
        times.append(adapter.clock())
        await original(symbol, **kwargs)

    adapter.cancel_order = timed  # type: ignore[method-assign]


async def test_the_request_is_persisted_before_the_first_attempt(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    seen_in_db: list[tuple[object, ...]] = []
    original = env.adapter.cancel_order

    async def checking(symbol: str, **kwargs: Any) -> None:
        seen_in_db.extend(
            query_db(env.db_path, "SELECT cancel_requested_at, cancel_reason FROM orders")
        )
        await original(symbol, **kwargs)

    env.adapter.cancel_order = checking  # type: ignore[method-assign]
    result = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    assert result.outcome == "acknowledged"
    assert seen_in_db[0][0] is not None and seen_in_db[0][1] == "drop"
    record = _record(env, placed.client_id)
    assert record.cancel_wanted and record.cancel_reason == CancelReason.DROP


async def test_terminal_unknown_and_already_requested(env: OrderEnv) -> None:
    env.adapter.default_cancel = "ack_keep"
    placed = await env.om.place(intent())
    first = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    again = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.PARK)
    assert (first.outcome, again.outcome) == ("acknowledged", "requested")
    assert env.adapter.cancel_calls == ["1"]  # "requested" sends nothing
    assert _record(env, "1").cancel_reason == CancelReason.DROP  # the first reason stays
    missing = await env.om.cancel(LIGHTER, "main", "999", reason=CancelReason.DROP)
    assert missing.outcome == "already_closed"
    env.adapter.script_place("reject")
    rejected = await env.om.place(intent(rung=1))
    closed = await env.om.cancel(LIGHTER, "main", rejected.client_id, reason=CancelReason.DROP)
    assert closed.outcome == "already_closed"
    assert len(env.adapter.cancel_calls) == 1


async def test_a_cancel_of_an_order_still_on_its_way_is_kept_until_it_lands(
    env: OrderEnv,
) -> None:
    # The cancel races the place: the venue says "not open" (not there yet). When the place
    # lands and rests, the keeper sends the cancel again at once, with no runner action.
    env.adapter.auto_stream = True
    env.adapter.script_place("block")
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    result = await env.om.cancel(LIGHTER, "main", "1", reason=CancelReason.STOPPING)
    assert result.outcome == "not_open"
    assert _record(env, "1").state == OrderState.PENDING
    env.adapter.release_block()
    await task
    await wait_for(lambda: _record(env, "1").state == OrderState.CANCELLED, env)
    assert env.adapter.venue_state("1") == OrderState.CANCELLED
    assert env.adapter.cancel_calls == ["1", "1"]


async def test_unclear_answers_are_retried_with_the_backoff_until_cancelled(
    env: OrderEnv,
) -> None:
    env.adapter.auto_stream = True
    placed = await env.om.place(intent())
    env.adapter.script_cancel("unknown", "unknown", "unknown")  # then "ack"
    times: list[datetime] = []
    _timed_cancels(env.adapter, times)
    start = env.scheduler.now()
    result = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DISARM)
    assert result.outcome == "unknown"
    assert result.detail is not None and "CancelOutcomeUnknown" in result.detail
    for _ in range(10):
        await env.advance(0.5)
    assert _record(env, placed.client_id).state == OrderState.CANCELLED
    offsets = [(t - start).total_seconds() for t in times]
    # 0, then 0.5, 1 and 2 s after the previous attempt.
    assert offsets == [0.0, 0.5, 1.5, 3.5]
    record = _record(env, placed.client_id)
    assert record.cancel_attempts == 4
    assert record.last_cancel_at is not None


async def test_an_acknowledged_cancel_that_does_not_close_is_sent_again_after_5_s(
    env: OrderEnv,
) -> None:
    placed = await env.om.place(intent())
    env.adapter.script_cancel("ack_keep")
    times: list[datetime] = []
    _timed_cancels(env.adapter, times)
    start = env.scheduler.now()
    await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    await env.advance(4.9)
    assert len(times) == 1
    env.adapter.auto_stream = True
    await env.advance(0.2)
    assert [(t - start).total_seconds() for t in times] == [0.0, 5.0]
    assert _record(env, placed.client_id).state == OrderState.CANCELLED


async def test_not_open_on_a_resting_order_looks_up_its_final_state(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    # The venue filled it, but no stream update reached us.
    await env.adapter.fill(placed.client_id, placed.size, emit=False)
    result = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    assert result.outcome == "not_open"
    await wait_for(lambda: _record(env, placed.client_id).state == OrderState.FILLED, env)
    assert env.adapter.lookups == [placed.client_id]


async def test_six_attempts_without_a_terminal_state_ask_for_a_reconciliation(
    env: OrderEnv,
) -> None:
    placed = await env.om.place(intent())
    await env.advance(1)
    env.adapter.default_cancel = "unknown"
    runs_before = query_db(
        env.db_path, "SELECT COUNT(*) FROM reconcile_runs WHERE trigger='anomaly'"
    )
    await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    for _ in range(30):  # attempts at 0, 0.5, 1.5, 3.5, 8.5 and 13.5 s
        await env.advance(0.5)
    assert len(env.adapter.cancel_calls) >= 6
    runs = query_db(env.db_path, "SELECT COUNT(*) FROM reconcile_runs WHERE trigger='anomaly'")
    assert runs[0][0] > runs_before[0][0]


async def test_a_cancel_uses_urgent_priority(tmp_path: Path) -> None:
    # Market data used nothing of Lighter's shared 60 a minute: an URGENT cancel may use the
    # venue's reserve once the engine's 30 are gone (bids and lookups would wait).
    env = await build_order_manager(tmp_path / "urgent.db", market_usage=lambda venue, w: 0)
    try:
        placed = await env.om.place(intent())
        gate = env.om.gate((LIGHTER, "main"))
        while gate.remaining() > 0:
            await gate.acquire(RequestKind.LOOKUP, Priority.EXIT)
        result = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.KILL)
        assert result.outcome == "acknowledged"
    finally:
        await env.close()


async def test_an_urgent_cancel_still_waits_when_market_data_may_have_used_the_rest(
    env: OrderEnv,
) -> None:
    # Unknown market-data use counts as its whole share (venue limit - engine share): the
    # cancel waits for the window rather than risk the venue's 429.
    placed = await env.om.place(intent())
    gate = env.om.gate((LIGHTER, "main"))
    while gate.remaining() > 0:
        await gate.acquire(RequestKind.LOOKUP, Priority.EXIT)
    task = asyncio.create_task(
        env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.KILL)
    )
    await env.settle()
    assert not task.done()
    await env.advance(61)
    assert (await task).outcome == "acknowledged"


async def test_cancel_owned_cancels_one_grids_orders(env: OrderEnv) -> None:
    await env.om.place(intent(grid_id=1, rung=0))
    await env.om.place(intent(grid_id=1, rung=1))
    tp = await env.om.place(
        intent(grid_id=1, rung=2, purpose=OrderPurpose.TAKE_PROFIT, price="101.00")
    )
    other = await env.om.place(intent(grid_id=2, rung=0))
    results = await env.om.cancel_owned(
        1, purposes=frozenset({OrderPurpose.BID}), reason=CancelReason.MOVE
    )
    assert sorted(r.client_id for r in results) == ["1", "2"]
    assert _record(env, tp.client_id).cancel_requested_at is None
    assert _record(env, other.client_id).cancel_requested_at is None
    everything = await env.om.cancel_owned(1, reason=CancelReason.STOPPING)
    assert sorted(r.outcome for r in everything) == ["acknowledged", "requested", "requested"]


async def test_each_request_writes_one_event_log_line(env: OrderEnv) -> None:
    placed = await env.om.place(intent(grid_id=3, rung=1))
    await env.om.cancel(
        LIGHTER, "main", placed.client_id, reason=CancelReason.DROP, detail="left the band"
    )
    await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    await env.settle()
    rows = query_db(
        env.db_path, "SELECT source, message FROM event_log WHERE message LIKE 'Cancel %'"
    )
    assert rows == [("grid:3", "Cancel 1 (bid grid 3): drop: left the band")]


async def test_a_cancel_request_survives_a_restart(tmp_path: Path) -> None:
    db = tmp_path / "restart.db"
    env = await build_order_manager(db)
    adapter = env.adapter
    placed = await env.om.place(intent())
    adapter.default_cancel = "unknown"
    result = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DISARM)
    assert result.outcome == "unknown"
    await crash_order_manager(env)
    # The venue still has the order resting. A new engine on the same database resumes the
    # request by itself.
    adapter.default_cancel = "ack"
    adapter.auto_stream = True
    calls_before = len(adapter.cancel_calls)
    restarted = await build_order_manager(db, adapters={LIGHTER: adapter}, create=False)
    try:
        await wait_for(
            lambda: (
                restarted.om.order(LIGHTER, "main", placed.client_id).state  # type: ignore[union-attr]
                == OrderState.CANCELLED
            ),
            restarted,
        )
        assert len(adapter.cancel_calls) > calls_before
        record = restarted.om.order(LIGHTER, "main", placed.client_id)
        assert record is not None and record.cancel_reason == CancelReason.DISARM
    finally:
        await restarted.close()


# --------------------------------------------------------------------------- a record that
# reconciliation REOPENS while it still carries a cancel request (review finding): the keeper
# dropped the request when the record went terminal, so it must take it back.


async def _rejected_with_a_request(env: OrderEnv) -> ManagedOrder:
    """An order whose place answer was unclear gets a DISARM cancel ("not open": not there
    yet), then resolves absent (``rejected``) with the request still on its row."""
    env.adapter.script_place("raise_absent")
    placed = await env.om.place(intent(grid_id=8, rung=5))
    result = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DISARM)
    assert result.outcome == "not_open"
    for _ in range(80):
        await env.advance(1)
    record = _record(env, placed.client_id)
    assert record.state == OrderState.REJECTED
    assert record.cancel_requested_at is not None and not record.cancel_wanted
    assert env.om.keeper.tracked() == 0  # terminal: nothing is being sent any more
    return record


async def test_an_order_reopened_with_a_kept_request_is_cancelled_with_no_runner_action(
    env: OrderEnv,
) -> None:
    record = await _rejected_with_a_request(env)
    calls_before = len(env.adapter.cancel_calls)
    # The transaction executes at the venue after all (Lighter's sequencer, §6.8).
    request = env.adapter.submitted[0]
    env.adapter.set_order(env.adapter._venue_order(request, OrderState.RESTING))
    report = await env.om.reconcile(LIGHTER, "main", "manual")
    assert "terminal_but_open" in [m.kind for m in report.mismatches]
    reopened = _record(env, record.client_id)
    assert reopened.state == OrderState.RESTING and reopened.cancel_wanted
    # The keeper took the request back at once: the venue order is cancelled right away...
    await wait_for(lambda: len(env.adapter.cancel_calls) > calls_before, env)
    assert env.adapter.venue_state(record.client_id) == OrderState.CANCELLED
    # ...and the record ends terminal (the next attempt answers "not open"; a lookup learns
    # the final state), still with its first reason.
    for _ in range(10):
        await env.advance(1)
    final = _record(env, record.client_id)
    assert final.state == OrderState.CANCELLED
    assert final.cancel_reason == CancelReason.DISARM
    assert env.om.keeper.tracked() == 0


async def _reconcile(env: OrderEnv) -> ReconcileReport:
    """A manual reconciliation, with virtual time moving while it waits at the rate gate."""
    task = asyncio.create_task(env.om.reconcile(LIGHTER, "main", "manual"))
    for _ in range(120):
        await env.settle()
        if task.done():
            break
        await env.advance(1)
    return await task


async def test_an_order_marked_vanished_that_reappears_is_cancelled_again(env: OrderEnv) -> None:
    # The same through MarkVanished: two reconciliation runs found it nowhere (closed with
    # its cancel request on the row), then it shows up again.
    placed = await env.om.place(intent(grid_id=8))
    env.adapter.default_cancel = "unknown"
    result = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    assert result.outcome == "unknown"
    resting = env.adapter.venue_orders.pop(placed.client_id)  # gone from every venue read
    await env.advance(31)  # past the absent grace since it was acknowledged
    for _ in range(4):
        if _record(env, placed.client_id).state != OrderState.RESTING:
            break
        await _reconcile(env)
        await env.advance(11)
    vanished = _record(env, placed.client_id)
    assert vanished.state == OrderState.CANCELLED and vanished.cancel_requested_at is not None
    assert any(m.kind == "vanished_order" for m in env.om.open_mismatches(grid_id=8))
    await env.advance(10)
    assert env.om.keeper.tracked() == 0
    # It reappears (the venue's list was wrong); cancels work again.
    env.adapter.default_cancel = "ack"
    env.adapter.auto_stream = True
    env.adapter.set_order(resting)
    calls_before = len(env.adapter.cancel_calls)
    report = await _reconcile(env)
    assert "terminal_but_open" in [m.kind for m in report.mismatches]
    for _ in range(70):  # the keeper's attempt may wait at the rate gate (a busy minute)
        if _record(env, placed.client_id).state == OrderState.CANCELLED:
            break
        await env.advance(1)
    assert _record(env, placed.client_id).state == OrderState.CANCELLED
    assert len(env.adapter.cancel_calls) == calls_before + 1
    assert env.adapter.venue_state(placed.client_id) == OrderState.CANCELLED


async def test_a_repeated_cancel_heals_a_request_nobody_is_sending(env: OrderEnv) -> None:
    # Defence in depth: whatever the cause, a live record with a request that the keeper is
    # not tracking is taken back by the next idempotent cancel (a disarm, the kill switch,
    # a runner): "requested", and an attempt goes out.
    env.adapter.auto_stream = True
    placed = await env.om.place(intent())
    env.adapter.script_cancel("ack_keep")  # acknowledged, but the order stays open
    first = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.DROP)
    assert first.outcome == "acknowledged"
    key = (LIGHTER, "main")
    assert env.om.keeper.is_tracking(key, placed.row_id)
    env.om.keeper._drop((key, placed.row_id))  # the request is forgotten
    calls_before = len(env.adapter.cancel_calls)
    again = await env.om.cancel(LIGHTER, "main", placed.client_id, reason=CancelReason.KILL)
    assert again.outcome == "requested"
    await wait_for(lambda: _record(env, placed.client_id).state == OrderState.CANCELLED, env)
    assert len(env.adapter.cancel_calls) == calls_before + 1
    assert _record(env, placed.client_id).cancel_reason == CancelReason.DROP


async def test_a_disarm_on_a_reopened_order_finishes_with_nothing_left(tmp_path: Path) -> None:
    from control_fakes import build_control

    control = await build_control(tmp_path / "disarm-reopen.db")
    env = control.orders
    try:
        env.adapter.auto_stream = False  # as in the scenario: no stream news of the order
        record = await _rejected_with_a_request(env)
        await control.controller.arm("ARM", by="operator")
        request = env.adapter.submitted[0]
        env.adapter.set_order(env.adapter._venue_order(request, OrderState.RESTING))
        await env.om.reconcile(LIGHTER, "main", "manual")
        started = env.scheduler.now()
        await control.controller.disarm("operator disarm", by="operator")
        await control.until(lambda: control.state.arm_state.value == "disarmed", seconds=40)
        await control.controller.wait_disarm()
        # Every grid order went: the disarm did not wait out its 30 s for a stuck one.
        assert (env.scheduler.now() - started).total_seconds() < 15
        assert env.om.open_orders() == []
        assert env.adapter.venue_state(record.client_id) == OrderState.CANCELLED
        events = query_db(
            control.db_path, "SELECT message FROM event_log WHERE message LIKE 'Engine DISARMED%'"
        )
        assert events and "still being cancelled" not in events[-1][0]
    finally:
        await control.close()
