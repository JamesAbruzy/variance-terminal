"""Crash consistency of the grid runner, the order manager and the paper venue together
(Phase 4 contract §7 crash rules, §13 item 4).

A scenario runs on a file database. At chosen points the whole engine "crashes": every
in-memory object is dropped without any shutdown (``runner_fakes.crash_world``), and a new
paper broker, order manager and supervisor boot on the same file, arm, and continue.

- **Quiescent points**: the final state equals the uninterrupted run's (paper balances and
  positions, the grid's lots, cycles, realised PnL).
- **Mid-flight points** (an order in its latency wait, a fill stored by the order manager but
  not yet applied to the grid, between the order row's commit and the send, during a kill,
  during a disarm's wait): no client id is reused, no rung ever has two live orders, an
  unknown pending row is resolved and its rung bids again exactly once, after 30 virtual
  seconds the order manager and the paper venue agree (no open mismatch), and the grid's
  inventory equals the paper position. An unfinished kill or disarm resumes and the engine
  stays disarmed (the control layer resumes them; here the test does what it would).
- A restart that replays already-matched prints adds no fill.

The control layer's boot resume (engine_runs) is not part of this file: the test plays its
part (it calls the kill loop again, and keeps the engine disarmed).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from paper_fakes import T0
from runner_fakes import GRID_SOL, GridWorld, build_world, crash_world, sol_grid_config
from sqlalchemy import select

from app.db.models import FillRow, GridLotRow, OrderRow
from app.domain.enums import OrderState, Side
from app.orders.types import OrderPurpose
from app.paper.replay import ReplayEvent, shifted

D = Decimal
VENUE = GRID_SOL.venue


@dataclass(frozen=True)
class Step:
    at: float  # seconds after T0
    kind: str  # "book" or "trade"
    args: dict[str, Any]


TAPE: tuple[Step, ...] = (
    Step(2, "book", {"bids": [("99.900", "5")], "asks": [("99.930", "5")]}),
    Step(3, "trade", {"trade_id": "t1", "price": "99.900", "size": "2", "side": Side.SELL}),
    Step(5, "book", {"bids": [("97.900", "5")], "asks": [("97.950", "5")]}),
    Step(6, "trade", {"trade_id": "t2", "price": "97.900", "size": "2", "side": Side.SELL}),
    Step(8, "book", {"bids": [("98.440", "5")], "asks": [("98.450", "5")]}),
    Step(9, "trade", {"trade_id": "t3", "price": "98.450", "size": "2", "side": Side.BUY}),
    Step(11, "book", {"bids": [("100.430", "5")], "asks": [("100.440", "5")]}),
    Step(12, "trade", {"trade_id": "t4", "price": "100.440", "size": "2", "side": Side.BUY}),
)
END = 16.0


def event(world: GridWorld, step: Step) -> ReplayEvent:
    at = T0 + timedelta(seconds=step.at)
    if step.kind == "book":
        return world.book(at=at, **step.args)
    args = dict(step.args)
    trade_id = args.pop("trade_id")
    return world.trade(trade_id, at=at, **args)


async def play(world: GridWorld, steps: tuple[Step, ...]) -> None:
    for step in steps:
        await world.feed(event(world, step))
        world.check_invariants()


async def finish(world: GridWorld) -> None:
    await world.scheduler.run_until(max(world.now, T0 + timedelta(seconds=END)))
    await world.advance(2)


async def boot(db: Path, *, start: datetime, create: bool) -> tuple[GridWorld, int]:
    world = await build_world(db, start=start, create=create)
    if create:
        grid_id = await world.create_grid(sol_grid_config())
        await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")], at=start))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(1)
    else:
        grid_id = 1
    return world, grid_id


async def restart(world: GridWorld, *, down_s: float = 0.5) -> GridWorld:
    crashed_at = world.now
    await crash_world(world)
    restarted, _ = await boot(
        world.db_path, start=crashed_at + timedelta(seconds=down_s), create=False
    )
    # The market data hub serves the current book again after a restart.
    return restarted


async def snapshot(world: GridWorld, grid_id: int) -> dict[str, Any]:
    view = world.broker.account_view(VENUE, "main")
    runner = world.runner(grid_id)
    return {
        "balances": sorted((b.asset, b.total) for b in view.balances),
        "positions": sorted((p.symbol, p.size, p.entry_price) for p in view.positions),
        "lots": sorted((lot.rung_key, lot.qty_open, lot.price) for lot in runner.lots),
        "cycles": runner.rt.cycles,
        "realized": runner.rt.realized_pnl,
    }


async def client_ids(world: GridWorld) -> list[str]:
    async with world.sessionmaker() as session:
        return list((await session.scalars(select(OrderRow.client_id))).all())


def assert_agreement(world: GridWorld, grid_id: int) -> None:
    """The order manager and the paper venue agree; the grid holds what the venue holds."""
    runner = world.runner(grid_id)
    assert world.position(VENUE, GRID_SOL.symbol) == runner.open_qty()
    blocking = [
        m
        for m in world.om.open_mismatches()
        if m.severity != "info" and m.kind not in ("foreign_fill",)
    ]
    assert blocking == [], blocking
    world.check_invariants()


async def uninterrupted(tmp_path: Path) -> dict[str, Any]:
    world, grid_id = await boot(tmp_path / "clean.db", start=T0, create=True)
    try:
        await play(world, TAPE)
        await finish(world)
        return await snapshot(world, grid_id)
    finally:
        await world.close()


@pytest.mark.parametrize("crash_after", [2, 4, 6])
async def test_a_crash_at_a_quiescent_point_changes_nothing(
    tmp_path: Path, crash_after: int
) -> None:
    expected = await uninterrupted(tmp_path)
    db = tmp_path / "engine.db"
    world, grid_id = await boot(db, start=T0, create=True)
    try:
        await play(world, TAPE[:crash_after])
        await world.advance(1)
        world = await restart(world)
        world.arm()
        await world.advance(1)
        await play(world, TAPE[crash_after:])
        await finish(world)
        assert await snapshot(world, grid_id) == expected
        ids = await client_ids(world)
        assert len(ids) == len(set(ids))  # no client id is ever reused
        assert_agreement(world, grid_id)
    finally:
        await world.close()


async def test_a_crash_while_orders_wait_for_their_latency(tmp_path: Path) -> None:
    """Crash right after the bids were accepted by the paper venue, before they went live
    (Lighter: 50 ms). At boot their rows are pending (unknown); lookups find them; no rung
    ever gets a second bid."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await world.create_grid(sol_grid_config())
    await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.settle()  # sent and accepted; still in their 50 ms latency
    assert all(o.state == OrderState.PENDING for o in world.live_orders(grid_id))
    world = await restart(world)
    try:
        await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
        world.arm()
        for _ in range(35):
            await world.advance(1)
            world.check_invariants()
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert sorted(o.price for o in bids) == [D("96.000"), D("97.940"), D("99.919")]
        assert len(world.all_orders(grid_id)) == 3  # nothing was placed twice
        ids = await client_ids(world)
        assert len(ids) == len(set(ids))
        assert_agreement(world, grid_id)
    finally:
        await world.close()


async def test_a_crash_between_the_venue_fill_and_the_grid(tmp_path: Path) -> None:
    """The order manager stored the fill; the grid had not applied it yet (its write failed):
    the boot applies every owned fill without a marker, exactly once."""
    db = tmp_path / "engine.db"
    world, grid_id = await boot(db, start=T0, create=True)
    store = world.supervisor.store

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("the grid's write is lost in the crash")

    store.apply_fill = refuse  # type: ignore[method-assign]
    await play(world, TAPE[:2])  # rung 2 fills at the venue
    async with world.sessionmaker() as session:
        assert len((await session.scalars(select(FillRow))).all()) == 1
        assert (await session.scalars(select(GridLotRow))).all() == []
    world = await restart(world)
    try:
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.advance(1)
        runner = world.runner(grid_id)
        assert runner.open_qty() == D("1.000")
        world.arm()
        await world.advance(1)
        (exit_order,) = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        assert exit_order.price == D("100.419")
        # Booting again applies nothing twice.
        world = await restart(world)
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        runner = world.runner(grid_id)
        assert runner.open_qty() == D("1.000")
        world.arm()
        await world.advance(31)
        assert_agreement(world, grid_id)
    finally:
        await world.close()


async def test_a_crash_between_the_row_commit_and_the_send(tmp_path: Path) -> None:
    """The order's row was committed (pending) but the send never happened. At boot the row is
    an unknown outcome; nothing at the venue knows it; after the 30 s absent grace it is
    rejected, and its rung bids again exactly once."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await world.create_grid(sol_grid_config())
    await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
    assert (await world.enable(grid_id)).ok
    adapter = world.om.trading_adapters()[(VENUE, "main")]
    original = adapter.place_order
    hang = asyncio.Event()

    async def never_sent(request: Any) -> Any:
        if request.price == D("99.919"):
            await hang.wait()  # the process dies before this send
        return await original(request)

    adapter.place_order = never_sent  # type: ignore[method-assign]
    world.arm()
    await world.advance(0.5)
    rows = [o for o in world.all_orders(grid_id) if o.owner.rung_index == 2]
    assert len(rows) == 1 and rows[0].state == OrderState.PENDING
    world = await restart(world)
    try:
        await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
        world.arm()
        for _ in range(70):
            await world.advance(1)
            world.check_invariants()
        rung2 = sorted(
            (o for o in world.all_orders(grid_id) if o.owner.rung_index == 2),
            key=lambda o: o.row_id,
        )
        assert [o.state for o in rung2] == [OrderState.REJECTED, OrderState.RESTING]
        assert "not found at the venue" in (rung2[0].reject_reason or "")
        ids = await client_ids(world)
        assert len(ids) == len(set(ids))
        assert_agreement(world, grid_id)
    finally:
        await world.close()


async def test_a_crash_during_a_kill_resumes_it_and_stays_disarmed(tmp_path: Path) -> None:
    db = tmp_path / "engine.db"
    world, grid_id = await boot(db, start=T0, create=True)
    world.kill()
    progress: list[Any] = []
    kill = asyncio.get_running_loop().create_task(
        world.om.kill_cancel_all(on_progress=progress.append)
    )
    await world.settle()  # cancel_all sent; the 350 ms cancel delay has not passed
    assert not kill.done()
    world = await restart(world)
    try:
        # The control layer resumes the unfinished kill at boot and stays disarmed.
        world.engine.kill = True
        world.supervisor.halt_for_kill()
        task = asyncio.get_running_loop().create_task(
            world.om.kill_cancel_all(on_progress=progress.append)
        )
        await world.wait(task)
        world.engine.kill = False
        await world.advance(31)
        assert world.live_orders(grid_id) == []
        assert world.runner(grid_id).mode.value == "observe"
        assert not world.engine.armed
        assert_agreement(world, grid_id)
    finally:
        await world.close()


async def test_a_crash_during_a_disarm_keeps_cancelling_after_the_restart(tmp_path: Path) -> None:
    db = tmp_path / "engine.db"
    world, grid_id = await boot(db, start=T0, create=True)
    world.engine.armed = False
    task = asyncio.get_running_loop().create_task(world.supervisor.on_engine_disarm())
    await world.settle()  # every cancel request is stored; none has taken effect yet
    assert all(o.cancel_wanted for o in world.live_orders(grid_id))
    del task
    world = await restart(world)
    try:
        await world.advance(31)  # the order manager resumes the stored cancel requests
        assert world.live_orders(grid_id) == []
        assert world.runner(grid_id).mode.value == "observe"
        assert_agreement(world, grid_id)
    finally:
        await world.close()


async def test_a_restart_that_replays_matched_prints_adds_no_fill(tmp_path: Path) -> None:
    db = tmp_path / "engine.db"
    world, grid_id = await boot(db, start=T0, create=True)
    await play(world, TAPE[:2])
    world = await restart(world)
    try:
        world.arm()
        await world.advance(1)
        before = await snapshot(world, grid_id)
        # Lighter replays recent trades on every subscribe: the same print arrives again.
        await world.feed(shifted(event(world, TAPE[1]), t=world.now))
        await world.advance(2)
        assert await snapshot(world, grid_id) == before
        async with world.sessionmaker() as session:
            assert len((await session.scalars(select(FillRow))).all()) == 1
    finally:
        await world.close()


async def test_arming_after_a_restart_keeps_the_grids_own_resting_bids(tmp_path: Path) -> None:
    """Phase 4 review: the grid's bids rest across a restart (D-103) and the paper venue keeps
    their notional reserved. Arming again counts that money as the grid's own: a grid whose
    total size is more than half the account still passes the collateral check, goes ACTIVE
    and keeps the very same bids (no cancel, no new order)."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await world.create_grid(sol_grid_config(total_usd="8000"))
    await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(2)
    before = sorted(o.row_id for o in world.live_by_purpose(grid_id, OrderPurpose.BID))
    assert len(before) == 3
    reserved = sum(
        (o.price * o.size for o in world.live_by_purpose(grid_id, OrderPurpose.BID)), D(0)
    )
    assert reserved > D("4000")  # more than 10,000 - 8,000 = 2,000 would be left otherwise
    world = await restart(world)
    try:
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        await world.advance(1)
        runner = world.runner(grid_id)
        assert sorted(o.row_id for o in world.live_by_purpose(grid_id, OrderPurpose.BID)) == before
        result = world.arm()[grid_id]
        assert result.ok, result.reasons
        await world.advance(3)
        assert runner.mode.value == "active"
        assert runner.rt.error is None
        assert sorted(o.row_id for o in world.live_by_purpose(grid_id, OrderPurpose.BID)) == before
        assert len(world.all_orders(grid_id)) == 3  # nothing cancelled, nothing re-placed
        world.check_invariants()
    finally:
        await world.close()
