"""The kill switch's cancel-and-confirm loop (Part 5 §6.12, D-132, D-103)."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from orders_fakes import OrderEnv, build_order_manager, intent, wait_for
from sqlalchemy.exc import OperationalError

from app.domain.enums import OrderState, VenueId
from app.orders.kill import REASON_FIRST_ROUND, KillProgress
from app.orders.manager import OrderManagerConfig
from app.orders.types import CancelReason, RequestKind
from app.venues.base import CancelOutcomeUnknown

D = Decimal
LIGHTER = VenueId.LIGHTER
QUIET = OrderManagerConfig(reconcile_interval_s=100_000)


@pytest.fixture
async def env(tmp_path: Path) -> OrderEnv:
    env = await build_order_manager(tmp_path / "kill.db", config=QUIET)
    env.adapter.auto_stream = True
    yield env  # type: ignore[misc]
    await env.close()


def _start_kill(env: OrderEnv, progress: list[KillProgress]) -> asyncio.Task[None]:
    return asyncio.create_task(env.om.kill_cancel_all(on_progress=progress.append))


async def test_a_kill_cancels_everything_and_confirms(env: OrderEnv) -> None:
    await env.om.place(intent(rung=0))
    await env.om.place(intent(rung=1))
    foreign = env.adapter.venue_orders["1"].evolve(
        client_id=None, venue_client_id="web-1", venue_order_id="hand"
    )
    env.adapter.foreign_orders.append(foreign)
    env.adapter.positions = []
    progress: list[KillProgress] = []
    task = _start_kill(env, progress)
    await wait_for(task.done, env)
    await task
    assert env.adapter.cancel_all_calls >= 1
    assert env.adapter.foreign_orders == []  # venue-wide: not only our own orders
    assert all(env.adapter.venue_state(cid) == OrderState.CANCELLED for cid in ("1", "2"))
    assert env.om.open_orders() == []
    assert progress[-1].state == "done"
    assert (progress[-1].venue, progress[-1].account) == (LIGHTER, "main")
    assert progress[-1].reason is None
    # The venue-wide cancel-all closed them; every local record is terminal.
    assert {r.state for r in env.om.owned(1, live_only=False)} == {OrderState.CANCELLED}


async def _run_until_done(env: OrderEnv, kill: asyncio.Task[None], seconds: int = 30) -> None:
    for _ in range(seconds * 10):
        if kill.done():
            break
        await env.advance(0.1)
    await kill


async def test_a_place_landing_after_cancel_all_is_still_cancelled_before_done(
    env: OrderEnv,
) -> None:
    # The place passed the permit before the kill; its send is still on its way when the
    # cancel-all runs. The kill must not report done until that late order is cancelled.
    env.adapter.script_place("block")
    place = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    progress: list[KillProgress] = []
    kill = _start_kill(env, progress)
    await wait_for(lambda: env.adapter.cancel_all_calls >= 1 and len(progress) >= 1, env)
    assert progress[-1].state == "cancelling"
    assert progress[-1].reason == "1 order(s) still in flight"
    assert progress[-1].in_flight == 1
    await env.advance(3)
    assert not kill.done()
    env.adapter.release_block()  # the order lands and rests at the venue
    await place
    for _ in range(6):
        await env.advance(1)
        if kill.done():
            break
    await kill
    assert env.adapter.venue_state("1") == OrderState.CANCELLED
    assert progress[-1].state == "done"
    reasons = [p.reason for p in progress]
    assert "1 order(s) still in flight" in reasons


async def test_unclear_cancel_alls_are_retried_every_round(env: OrderEnv) -> None:
    await env.om.place(intent())
    env.adapter.default_cancel = "unknown"  # single cancels are unclear too
    for _ in range(3):
        env.adapter.cancel_all_errors.append(CancelOutcomeUnknown(LIGHTER, None, detail="queued"))
    progress: list[KillProgress] = []
    kill = _start_kill(env, progress)
    await _run_until_done(env, kill)
    assert env.adapter.cancel_all_calls >= 4  # three unclear, then one that worked
    assert any(p.last_error and "CancelOutcomeUnknown" in p.last_error for p in progress)
    assert progress[-1].state == "done"


async def test_an_unknown_outcome_holds_the_kill_until_it_is_resolved(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "unknown.db", config=QUIET, absent_grace_s=None)
    try:
        env.adapter.script_place("pending_absent")
        await env.om.place(intent())
        progress: list[KillProgress] = []
        kill = _start_kill(env, progress)
        for _ in range(5):
            await env.advance(1)
        assert not kill.done()
        assert progress[-1].reason == "1 order(s) with an unknown outcome"
        assert progress[-1].unresolved == 1
        # The venue never had it; a real adapter cannot say so by itself (no absent grace):
        # it resolves when the venue's own answer arrives (here a lookup shows it cancelled).
        request = env.adapter.submitted[0]
        env.adapter.set_order(env.adapter._venue_order(request, OrderState.CANCELLED))
        for _ in range(40):
            await env.advance(1)
            if kill.done():
                break
        await kill
        assert progress[-1].state == "done"
    finally:
        await env.close()


async def test_open_orders_at_the_venue_keep_it_going_and_rounds_slow_down(
    tmp_path: Path,
) -> None:
    # Market data used nothing: the kill's URGENT reads never wait for the budget here.
    env = await build_order_manager(
        tmp_path / "slow.db", config=QUIET, market_usage=lambda venue, window: 0
    )
    env.adapter.auto_stream = True
    try:
        await _slow_rounds(env)
    finally:
        await env.close()


async def _slow_rounds(env: OrderEnv) -> None:
    stubborn = await env.om.place(intent())
    foreign = env.adapter.venue_orders[stubborn.client_id].evolve(
        client_id=None, venue_client_id="web-9", venue_order_id="hand"
    )
    env.adapter.foreign_orders.append(foreign)
    for _ in range(100):  # the venue never confirms the cancel-all
        env.adapter.cancel_all_errors.append(CancelOutcomeUnknown(LIGHTER, None))
    progress: list[KillProgress] = []
    kill = _start_kill(env, progress)
    await env.advance(0.1)
    rounds_at: list[float] = []
    start = env.scheduler.now()
    seen = 0
    for _ in range(200):
        await env.advance(0.1)
        if len(progress) > seen:
            seen = len(progress)
            rounds_at.append((env.scheduler.now() - start).total_seconds())
    assert not kill.done()  # never gives up
    assert progress[-1].reason == "1 order(s) still open at the venue"
    gaps = [round(b - a, 1) for a, b in itertools.pairwise(rounds_at)]
    assert gaps[:5] == [1.0] * 5
    assert gaps[-1] == 2.0  # after 10 s, every 2 s
    env.adapter.cancel_all_errors.clear()
    await _run_until_done(env, kill)
    assert progress[-1].state == "done"


async def test_a_failed_read_is_reported_and_retried(env: OrderEnv) -> None:
    env.adapter.read_errors["get_open_orders"] = TimeoutError("timeout")
    progress: list[KillProgress] = []
    kill = _start_kill(env, progress)
    # The first report comes before anything else (step 0); the failed read follows it.
    await wait_for(lambda: any(p.state == "error" for p in progress), env)
    assert progress[0].state == "cancelling"
    assert progress[-1].state == "error"
    assert progress[-1].reason is not None
    assert progress[-1].reason.startswith("the open orders could not be read")
    del env.adapter.read_errors["get_open_orders"]
    await env.advance(1)
    await wait_for(kill.done, env)
    assert progress[-1].state == "done"


async def test_the_kill_never_closes_positions(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    await env.adapter.fill(placed.client_id, D("0.100"), emit=True)
    progress: list[KillProgress] = []
    await asyncio.wait_for(env.om.kill_cancel_all(on_progress=progress.append), 5)
    assert len(env.adapter.submitted) == 1  # no exit order was sent
    assert env.adapter.venue_state(placed.client_id) == OrderState.CANCELLED


async def test_without_trading_adapters_there_is_nothing_to_do(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "none.db", venues=())
    try:
        progress: list[KillProgress] = []
        await asyncio.wait_for(env.om.kill_cancel_all(on_progress=progress.append), 5)
        assert progress == []
    finally:
        await env.close()


# --------------------------------------------------------------------------- nothing may stall a
# round: a database that refuses writes, a rate window the grid's bids used up (review finding).


def _break_the_order_store(env: OrderEnv) -> Callable[[], None]:
    """Make every order-record write fail (disk full, a locked file, Postgres down); returns the
    function that repairs it."""
    store = env.om.store((LIGHTER, "main"))
    working = store.transaction
    down = {"on": True}

    @asynccontextmanager
    async def flaky() -> AsyncIterator[Any]:
        if down["on"]:
            raise OperationalError("UPDATE orders", {}, Exception("database is locked"))
        async with working() as session:
            yield session

    store.transaction = flaky  # type: ignore[method-assign]

    def repair() -> None:
        down["on"] = False

    return repair


async def test_the_kill_keeps_cancelling_venue_wide_while_the_order_store_is_down(
    tmp_path: Path,
) -> None:
    env = await build_order_manager(tmp_path / "storedown.db", config=QUIET)
    try:
        env.adapter.auto_stream = True
        placed = await env.om.place(intent())
        repair = _break_the_order_store(env)
        # The first venue-wide answer is unclear; the venue would honour the next one.
        env.adapter.cancel_all_errors.append(CancelOutcomeUnknown(LIGHTER, None, detail="timeout"))
        progress: list[KillProgress] = []
        kill = _start_kill(env, progress)
        await env.settle()
        # Step 0: reported before anything could wait.
        assert progress and progress[0].state == "cancelling"
        for _ in range(10):
            seen = len(progress)
            await env.advance(1)
            assert len(progress) > seen  # every round reports, although step 2 is stuck
        # A new cancel-all every round (the per-order cancel requests cannot even be stored).
        assert env.adapter.cancel_all_calls >= 10
        assert env.adapter.venue_state(placed.client_id) == OrderState.CANCELLED
        assert not kill.done()  # the record cannot be updated, so nothing is confirmed yet
        assert progress[-1].reason == "1 order(s) still open at the venue"
        assert progress[-1].state == "cancelling"
        repair()
        await _run_until_done(env, kill)
        assert progress[-1].state == "done"
        assert env.om.open_orders() == []
        record = env.om.order(LIGHTER, "main", placed.client_id)
        assert record is not None and record.state == OrderState.CANCELLED
        assert record.cancel_reason is not None  # its KILL request was stored once it could be
    finally:
        await env.close()


def _log_cancel_calls(env: OrderEnv) -> list[str]:
    """The order in which the venue received cancel-alls and single cancels."""
    adapter = env.adapter
    calls: list[str] = []
    cancel_all, cancel_order = adapter.cancel_all, adapter.cancel_order

    async def logged_all(symbol: str | None = None) -> int:
        calls.append("cancel_all")
        return await cancel_all(symbol)

    async def logged_one(symbol: str, **kwargs: Any) -> None:
        calls.append("cancel")
        await cancel_order(symbol, **kwargs)

    adapter.cancel_all = logged_all  # type: ignore[method-assign]
    adapter.cancel_order = logged_one  # type: ignore[method-assign]
    return calls


async def _busy_window(env: OrderEnv) -> list[str]:
    """Lighter Standard, market data's use unknown (URGENT gets only the engine's 30 a minute):
    the boot reconciliation's 4 reads and a grid's 25 bids leave 1 unit for the minute. The
    first venue-wide cancel-all will be unclear."""
    env.adapter.auto_stream = True
    for rung in range(25):
        await env.om.place(intent(rung=rung, price=f"{90 + rung}.00"))
    assert env.om.gate((LIGHTER, "main")).remaining() == 1
    env.adapter.cancel_all_errors.append(CancelOutcomeUnknown(LIGHTER, None, detail="timeout"))
    return _log_cancel_calls(env)


async def test_a_busy_rate_window_never_holds_a_round_and_the_next_cancel_all_goes_first(
    tmp_path: Path,
) -> None:
    env = await build_order_manager(tmp_path / "busy.db", config=QUIET)
    try:
        calls = await _busy_window(env)
        gate = env.om.gate((LIGHTER, "main"))
        progress: list[KillProgress] = []
        kill = _start_kill(env, progress)
        await env.settle()
        assert progress and progress[0].state == "cancelling"  # within the first round
        assert progress[0].reason == "25 order(s) still open at the venue"
        for _ in range(10):
            seen = len(progress)
            await env.advance(1)
            assert len(progress) > seen
        # The first cancel-all took the last unit. The second waits at the head of the gate;
        # the 25 single cancels are not even queued behind it (they would cost 25 requests the
        # moment the window frees, for orders the cancel-all closes with one), and no round
        # waits for anything.
        assert calls == ["cancel_all"]
        assert gate.waiting() == 1
        assert progress[-1].state == "cancelling" and not kill.done()
        started = env.scheduler.now()
        await _run_until_done(env, kill, seconds=70)  # the bids' units expire after a minute
        assert calls == ["cancel_all", "cancel_all"]  # it went first, and closed everything
        assert progress[-1].state == "done"
        # Done right after the window freed: the confirming read had a request left.
        assert (env.scheduler.now() - started).total_seconds() <= 52
        assert all(o.state == OrderState.CANCELLED for o in env.adapter.venue_orders.values())
    finally:
        await env.close()


async def test_held_single_cancels_go_once_the_awaited_cancel_all_has_failed(
    tmp_path: Path,
) -> None:
    # The fallback: the venue-wide cancel never works. The single cancels are held only until
    # the cancel-all that went first has answered; then they go, and the kill finishes.
    env = await build_order_manager(tmp_path / "fallback.db", config=QUIET)
    try:
        calls = await _busy_window(env)
        for _ in range(200):
            env.adapter.cancel_all_errors.append(CancelOutcomeUnknown(LIGHTER, None))
        progress: list[KillProgress] = []
        kill = _start_kill(env, progress)
        for _ in range(30):
            await env.advance(1)
        assert calls == ["cancel_all"]  # held while the window is full
        await _run_until_done(env, kill, seconds=70)
        assert progress[-1].state == "done"
        # The second cancel-all (unclear) answered first; only then the 25 single cancels.
        assert calls[:2] == ["cancel_all", "cancel_all"]
        assert calls.count("cancel") == 25
        assert all(o.state == OrderState.CANCELLED for o in env.adapter.venue_orders.values())
        records = env.om.owned(1, live_only=False)
        assert {r.cancel_reason for r in records} == {CancelReason.KILL}
    finally:
        await env.close()


async def test_single_cancels_are_never_held_when_the_window_has_room(env: OrderEnv) -> None:
    # The usual case: the venue-wide cancel is unclear, the single cancels go in the same round.
    await env.om.place(intent())
    env.adapter.cancel_all_errors.append(CancelOutcomeUnknown(LIGHTER, None))
    calls = _log_cancel_calls(env)
    progress: list[KillProgress] = []
    started = env.scheduler.now()
    kill = _start_kill(env, progress)
    await wait_for(lambda: len(calls) >= 2, env)
    assert calls == ["cancel_all", "cancel"]
    assert env.scheduler.now() == started  # no time passed: nothing was held back
    await _run_until_done(env, kill)
    assert progress[-1].state == "done"


async def test_a_kill_that_stops_withdraws_its_cancel_all_from_the_rate_gate(
    tmp_path: Path,
) -> None:
    env = await build_order_manager(tmp_path / "withdraw.db", config=QUIET)
    try:
        calls = await _busy_window(env)
        gate = env.om.gate((LIGHTER, "main"))
        kill = _start_kill(env, [])
        await env.settle()  # round 1: the first cancel-all, unclear
        await env.advance(1.5)  # round 2: its cancel-all waits at the head of the gate
        assert gate.waiting() == 1  # only the second cancel-all (the single cancels are held)
        kill.cancel()
        with pytest.raises(asyncio.CancelledError):
            await kill
        await env.settle()
        assert gate.waiting() == 0  # the unsent cancel-all left the queue
        await env.advance(61)
        assert calls == ["cancel_all"]  # it was never sent, and no single cancel was queued
    finally:
        await env.close()


async def test_a_cancel_all_that_hangs_never_holds_the_rounds(env: OrderEnv) -> None:
    # An order that is not ours rests at the venue: only the cancel-all can close it.
    placed = await env.om.place(intent())
    foreign = env.adapter.venue_orders[placed.client_id].evolve(
        client_id=None, venue_client_id="web-1", venue_order_id="hand"
    )
    await env.adapter.change(placed.client_id, state=OrderState.CANCELLED)
    await wait_for(lambda: env.om.open_orders() == [], env)
    env.adapter.foreign_orders.append(foreign)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = env.adapter.cancel_all

    async def hanging(symbol: str | None = None) -> int:
        entered.set()
        await release.wait()
        return await original(symbol)

    env.adapter.cancel_all = hanging  # type: ignore[method-assign]
    progress: list[KillProgress] = []
    kill = _start_kill(env, progress)
    await asyncio.wait_for(entered.wait(), 5)
    assert progress[0].reason == REASON_FIRST_ROUND
    for _ in range(3):
        seen = len(progress)
        await env.advance(1)
        assert len(progress) > seen  # the rounds go on and report
    assert env.adapter.cancel_all_calls == 0  # one at a time: none sent while it hangs
    assert not kill.done()
    assert progress[-1].reason == "1 order(s) still open at the venue"
    release.set()
    await _run_until_done(env, kill)
    assert progress[-1].state == "done"
    assert env.adapter.cancel_all_calls >= 1
    assert env.adapter.foreign_orders == []


async def test_the_kill_switch_cancel_all_and_read_go_first_at_the_gate(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "readfirst.db", config=QUIET)
    try:
        gate = env.om.gate((LIGHTER, "main"))
        seen: list[tuple[RequestKind, bool]] = []
        original = gate.acquire

        async def recording(kind: RequestKind, priority: Any, *, first: bool = False) -> None:
            seen.append((kind, first))
            await original(kind, priority, first=first)

        gate.acquire = recording  # type: ignore[method-assign]
        kill = _start_kill(env, [])
        await _run_until_done(env, kill)
        assert (RequestKind.CANCEL_ALL, True) in seen
        assert (RequestKind.READ_OPEN_ORDERS, True) in seen
    finally:
        await env.close()


# --------------------------------------------------------------------------- through the real
# controller: ``kill_slow`` fires because progress is reported every round.


@pytest.mark.parametrize("stall", ["store_down", "busy_window"])
async def test_kill_slow_fires_at_10_s_whatever_stalls_the_cancels(
    tmp_path: Path, stall: str
) -> None:
    from control_fakes import build_control

    env = await build_control(tmp_path / f"slow-{stall}.db")
    orders = env.orders
    try:
        await env.controller.arm("ARM", by="operator")
        repair: Callable[[], None] | None = None
        if stall == "store_down":
            await orders.om.place(intent())
            repair = _break_the_order_store(orders)
            orders.adapter.cancel_all_errors.append(
                CancelOutcomeUnknown(LIGHTER, None, detail="timeout")
            )
        else:
            await _busy_window(orders)
        await env.controller.kill(by="operator")
        await env.advance(9.5)
        assert "kill_slow" not in env.alerts.kinds()
        assert env.controller.kill_progress[(LIGHTER, "main")].state == "cancelling"
        await env.advance(1)
        slow = [a for a in env.alerts.alerts if a.kind == "kill_slow"]
        assert len(slow) == 1 and "Lighter main" in slow[0].detail
        if repair is not None:
            repair()
        await env.advance(75, step=1.0)
        await asyncio.wait_for(env.controller.wait_kill(), 5)
        assert "kill_done" in env.alerts.kinds()
        assert env.controller.kill_progress[(LIGHTER, "main")].state == "done"
    finally:
        await env.close()
