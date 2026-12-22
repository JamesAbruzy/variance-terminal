"""The runner against a scripted venue: events in any order, fills in transit, an order the
venue reveals late (Phase 4 contract §9.3, §9.4 step 3, §13 item 3; D-112, D-131).

These use ``orders_fakes.FakeTradingAdapter`` (through ``runner_fakes.build_fake_world``):
the test decides every venue answer and the ORDER of its stream events, which the paper venue
(a fill always before the order update it causes) cannot show.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from runner_fakes import (
    FakeWorld,
    GridWorld,
    build_fake_world,
    build_world,
    close_fake_world,
    sol_grid_config,
)
from sqlalchemy import select

from app.db.models import GridFillAppliedRow, GridLotRow, GridRuntimeRow
from app.domain.enums import OrderState, Side
from app.orders.types import OrderPurpose
from app.strategies.grid.rungs import RungPhase

D = Decimal


async def start(world: FakeWorld) -> int:
    grid_id = await world.create_grid(sol_grid_config())
    await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(1)
    world.check_invariants(tie_out=False)
    return grid_id


def rung_orders(world: FakeWorld, grid_id: int, rung: int) -> list:
    return [o for o in world.all_orders(grid_id) if o.owner.rung_index == rung]


async def test_an_order_event_before_its_fill_never_bids_or_sells_twice(tmp_path: Path) -> None:
    world = await build_fake_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world)
        runner = world.runner(grid_id)
        adapter = world.adapter
        (bid,) = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.owner.rung_index == 2
        ]
        # The venue says "filled" first; the fill itself is still on its way.
        fill, updated = await adapter.fill(bid.client_id, bid.size, emit=False)
        await adapter.emit_order(updated)
        await world.advance(2)  # several ticks pass
        assert runner.phases()[(0, 2)] == RungPhase.SETTLING
        assert len(rung_orders(world, grid_id, 2)) == 1  # no second bid on the filled rung
        assert world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT) == []
        world.check_invariants(tie_out=False)
        # The fill arrives: the rung holds 1.000 and rests its take-profit.
        await adapter.emit_fill(fill)
        await world.advance(1)
        (exit_order,) = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        assert (exit_order.price, exit_order.size) == (D("100.419"), D("1.000"))
        # The take-profit fills, again order event first: the lots are already sold, so no
        # second take-profit and no bid until the fill is applied.
        sell, sold = await adapter.fill(exit_order.client_id, exit_order.size, emit=False)
        await adapter.emit_order(sold)
        await world.advance(2)
        assert runner.phases()[(0, 2)] == RungPhase.SETTLING
        assert [o for o in world.live_orders(grid_id) if o.owner.rung_index == 2] == []
        assert runner.rt.cycles == 0
        await adapter.emit_fill(sell)
        await world.advance(1)
        assert runner.rt.cycles == 1
        assert runner.rt.realized_pnl == D("0.5")
        assert [o.owner.purpose for o in world.live_orders(grid_id) if o.owner.rung_index == 2] == [
            OrderPurpose.BID
        ]
        world.check_invariants(tie_out=False)
    finally:
        await close_fake_world(world)


async def test_fills_in_transit_reconcile_at_10_s_and_pause_bids_at_30_s(tmp_path: Path) -> None:
    world = await build_fake_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world)
        runner = world.runner(grid_id)
        adapter = world.adapter
        (bid,) = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.owner.rung_index == 2
        ]
        fill, updated = await adapter.fill(bid.client_id, bid.size, emit=False)
        adapter.venue_fills.remove(fill)  # the venue's fill list does not show it either
        await adapter.emit_order(updated)
        await world.advance(11)
        assert "fills_in_transit" in world.alerts.kinds()
        assert world.supervisor.blocking_mismatch(grid_id) is None
        await world.advance(21)
        assert world.supervisor.blocking_mismatch(grid_id) == "fills_missing"
        assert runner.summary().status.value == "reconcile_mismatch"
        # Paused: no new bids; the live ones are cancelled after the 5 s grace.
        await world.advance(7)
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        # The fill finally arrives: applied, the mismatch resolved, trading resumes.
        await adapter.emit_fill(fill)
        await world.advance(3)
        assert world.supervisor.blocking_mismatch(grid_id) is None
        assert runner.open_qty() == D("1.000")
        assert world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        world.check_invariants(tie_out=False)
    finally:
        await close_fake_world(world)


async def test_a_reconciliation_reopening_a_replaced_order_cancels_the_duplicate(
    tmp_path: Path,
) -> None:
    """A bid's place got no answer; 30 s later the venue still has no record of it, so it is
    resolved absent and its rung bids again. Then the venue shows the first order after all:
    reconciliation reopens it (terminal_but_open), the rung has two live bids, and the runner
    keeps the oldest and cancels the other within one tick."""
    world = await build_fake_world(tmp_path / "engine.db")
    try:
        adapter = world.adapter
        adapter.script_place("pending_absent")  # the first bid (rung 2, nearest the price)
        grid_id = await start(world)
        (first,) = rung_orders(world, grid_id, 2)
        assert first.state == OrderState.PENDING
        await world.advance(60)  # lookups back off 1, 2, 5, 10, 30 s; absent after its 30 s grace
        first = world.om.order(first.venue, first.account, first.client_id)
        assert first is not None and first.state == OrderState.REJECTED
        replacement = [o for o in rung_orders(world, grid_id, 2) if o.live]
        assert len(replacement) == 1 and replacement[0].row_id != first.row_id
        # The venue reveals the first order, resting.
        request = next(r for r in adapter.submitted if r.client_id == first.client_id)
        adapter.set_order(adapter._venue_order(request, OrderState.RESTING))
        world.om.request_reconcile(first.venue, first.account, "manual")
        await world.advance(1)
        reopened = world.om.order(first.venue, first.account, first.client_id)
        assert reopened is not None and reopened.live
        assert world.supervisor.blocking_mismatch(grid_id) == "terminal_but_open"
        # Within one tick the newer one is being cancelled; the oldest stays.
        newer = world.om.order(first.venue, first.account, replacement[0].client_id)
        assert newer is not None and (newer.cancel_wanted or newer.terminal)
        assert "order_duplicate" in world.alerts.kinds()
        await world.advance(2)
        live = [o for o in rung_orders(world, grid_id, 2) if o.live]
        assert [o.client_id for o in live] == [first.client_id]
        world.check_invariants(tie_out=False)
    finally:
        await close_fake_world(world)


async def test_expected_positions_are_unknown_while_fills_are_in_transit(tmp_path: Path) -> None:
    world = await build_fake_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world)
        venue = world.specs[0].venue
        assert world.supervisor.expected_positions(venue, "main") == {"SOL-PERP": D(0)}
        (bid,) = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.owner.rung_index == 2
        ]
        fill, updated = await world.adapter.fill(bid.client_id, bid.size, emit=False)
        await world.adapter.emit_order(updated)
        await world.advance(1)
        # Reconciliation must skip the key while the fill is in transit (§6.9 step 6).
        assert world.supervisor.expected_positions(venue, "main") == {"SOL-PERP": None}
        await world.adapter.emit_fill(fill)
        await world.advance(1)
        assert world.supervisor.expected_positions(venue, "main") == {"SOL-PERP": D("1.000")}
    finally:
        await close_fake_world(world)


# --------------------------------------------------------------------------- lost answers
# Phase 4 review: a fill transaction can COMMIT and still raise (a connection lost while the
# database acknowledged the COMMIT). The writer retries the job in place; the retry finds the
# marker. The runner then re-reads the inventory so its memory equals the database (before,
# the lot and the applied size never reached memory: the rung stayed SETTLING for ever, with
# no take-profit and its bids paused). A fill stored by the order manager that never reached
# the runner at all is read back from the database while the order stays unsettled.


async def paper_grid(tmp_path: Path) -> tuple[GridWorld, int]:
    world = await build_world(tmp_path / "engine.db")
    grid_id = await world.create_grid(sol_grid_config())
    await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(1)
    return world, grid_id


async def fill_rung_2(world: GridWorld) -> None:
    await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.950", "50")]))
    await world.feed(world.trade("f1", price="99.900", size="5", side=Side.SELL))


async def stored_inventory(world: GridWorld, grid_id: int) -> tuple[list[Any], int, Any]:
    async with world.sessionmaker() as session:
        lots = (
            await session.scalars(
                select(GridLotRow).where(
                    GridLotRow.grid_id == grid_id, GridLotRow.closed_at.is_(None)
                )
            )
        ).all()
        markers = (
            await session.scalars(
                select(GridFillAppliedRow).where(GridFillAppliedRow.grid_id == grid_id)
            )
        ).all()
        runtime = await session.get(GridRuntimeRow, grid_id)
    return [(r.id, r.rung_index, r.qty_open) for r in lots], len(markers), runtime


async def test_a_fill_whose_commit_answer_was_lost_still_reaches_memory(tmp_path: Path) -> None:
    world, grid_id = await paper_grid(tmp_path)
    try:
        runner = world.runner(grid_id)
        store = world.supervisor.store
        original = store.apply_fill
        calls = {"n": 0}

        async def commit_then_raise(grid: int, change: Any, now: Any) -> Any:
            result = await original(grid, change, now)  # committed
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError("connection lost while acknowledging COMMIT")
            return result

        store.apply_fill = commit_then_raise  # type: ignore[method-assign]
        await fill_rung_2(world)
        await world.advance(5)
        assert calls["n"] == 2  # the retry found the marker
        lots, markers, runtime = await stored_inventory(world, grid_id)
        assert markers == 1
        assert [(lot.id, lot.rung_index, lot.qty_open) for lot in runner.lots] == lots
        assert lots and lots[0][1:] == (2, D("1.000"))
        assert not runner.has_unsettled()
        assert (runner.rt.fees_paid, runner.rt.volume_usd) == (
            runtime.fees_paid,
            runtime.volume_usd,
        )
        (exit_order,) = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        assert (exit_order.price, exit_order.size) == (D("100.419"), D("1.000"))
        await world.advance(40)
        assert world.supervisor.blocking_mismatch(grid_id) is None
        assert "fills_missing" not in {m.kind for m in world.om.open_mismatches(grid_id=grid_id)}
        world.check_invariants()
    finally:
        await world.close()


async def test_a_fill_that_never_reached_the_runner_is_read_back(tmp_path: Path) -> None:
    world, grid_id = await paper_grid(tmp_path)
    try:
        runner = world.runner(grid_id)
        original = runner.on_fill
        dropped: list[Any] = []

        def lose_first(fill: Any) -> None:
            if not dropped:
                dropped.append(fill)  # stored by the order manager, never delivered
                return
            original(fill)

        runner.on_fill = lose_first  # type: ignore[method-assign]
        await fill_rung_2(world)
        await world.advance(2)
        assert dropped
        assert runner.has_unsettled()  # the order says filled; the grid has not applied it
        assert world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT) == []
        await world.advance(12)  # past settle_reconcile_after_s: read back from the database
        assert not runner.has_unsettled()
        assert runner.open_qty() == D("1.000")
        assert len(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == 1
        await world.advance(30)
        assert world.supervisor.blocking_mismatch(grid_id) is None
        world.check_invariants()
    finally:
        await world.close()


async def test_a_fill_applied_before_its_order_update_counts_once_in_the_cap_walk(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """§9.5, D-139: a live bid adds what it can still buy, price x (size - filled), with
    filled the LARGER of the venue-reported ``filled_size`` and the size the grid applied. Here
    the fill is applied before the order update that reports it: the record still says 0
    filled, and subtracting only that would count the 0.4 bought twice (once in held_cost)."""
    from app.strategies.grid import runner as runner_module

    seen: list[Any] = []
    original = runner_module.plan_bids

    def spy(inputs: Any) -> Any:
        seen.append(inputs)
        return original(inputs)

    monkeypatch.setattr(runner_module, "plan_bids", spy)
    world = await build_fake_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world)
        runner = world.runner(grid_id)
        adapter = world.adapter
        (bid,) = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.owner.rung_index == 2
        ]
        fill, _updated = await adapter.fill(bid.client_id, D("0.400"), emit=False)
        await adapter.emit_fill(fill)  # the fill first; the order update is still on its way
        await world.advance(1)
        record = next(o for o in world.all_orders(grid_id) if o.client_id == bid.client_id)
        assert record.filled_size == D("0")  # the venue's update has not arrived
        assert runner.applied[record.row_id] == D("0.400")
        seen.clear()
        await world.advance(1)
        assert seen, "the runner planned no bids"
        view = seen[-1].rungs[2]
        assert view.bid_remaining_notional == bid.price * (bid.size - D("0.400"))
        # held_cost already has the 0.4 bought: together exactly the bid's full notional.
        world.check_invariants(tie_out=False)
    finally:
        await close_fake_world(world)
