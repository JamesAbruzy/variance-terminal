"""Dynamic grids on the paper venue: trailing, rebalance on exit, schedule, the position cap,
the stop anchored across ladders, and a bid caught by a move (Phase 4 contract §9.9, D-111,
D-114, D-116)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from runner_fakes import GridWorld, build_world, save_settings, set_rules, sol_grid_config
from sqlalchemy import select

from app.db.models import FillRow, GridEpochRow, GridRungRow
from app.domain.enums import OrderState, Side
from app.grid.config import GridConfig
from app.grid.status import GridStatus
from app.orders.types import OrderPurpose
from app.strategies.grid.status import RunnerMode

D = Decimal


def dynamic_config(mode: str = "trailing", **dynamic: Any) -> GridConfig:
    settings = {
        "mode": mode,
        "trailing_trigger_bps": "50",
        "exit_grace_seconds": 300,
        "schedule_minutes": 240,
        "schedule_min_move_bps": "100",
        "cooldown_seconds": 0,
        "max_rebalances_per_day": 100,
    }
    settings.update(dynamic)
    risk = settings.pop("risk", {})
    return sol_grid_config(
        grid_type="dynamic",
        dynamic=settings,
        range={"min_price": "98", "max_price": "102"},
        ladder={"rungs": 4},
        risk=risk,
    )


async def start(world: GridWorld, config: GridConfig, *, price: str = "100.000") -> int:
    grid_id = await world.create_grid(config)
    ask = str(D(price) + D("0.010"))
    await world.feed(world.book(bids=[(price, "50")], asks=[(ask, "50")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(1)
    return grid_id


async def move_to(world: GridWorld, price: Decimal, trade_id: str, *, wait: float = 3) -> None:
    """The book moves to ``price``, then a print there trades through every bid above it."""
    await world.feed(world.book(bids=[(str(price), "50")], asks=[(str(price + D("0.010")), "50")]))
    await world.feed(world.trade(trade_id, price=str(price), size="50", side=Side.SELL))
    await world.advance(wait)
    world.check_invariants()


async def test_a_trailing_grid_sliding_15_percent_stops_on_its_oldest_inventory(
    tmp_path: Path,
) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world, dynamic_config(risk={"stop_loss_bps": "1000"}))
        runner = world.runner(grid_id)
        # Epoch 0's lowest rung is 98: the stop is 98 x 0.9 = 88.2, and it stays there.
        assert runner.current_stop() == D("88.2")
        price = D("100.000")
        n = 0
        saw_capped = saw_carry = False
        while runner.rt.stop_state == "none" and n < 30:
            n += 1
            price = (price * D("0.99")).quantize(D("0.001"))
            await move_to(world, price, f"s{n}")
            if runner.rt.stop_state == "none":
                assert runner.current_stop() == D("88.2")  # anchored: never moves down
                # The position cap (total_usd, $500) holds: held cost + live bids never above.
                with_bids = runner.held_cost() + sum(
                    (o.price * o.size for o in world.live_by_purpose(grid_id, OrderPurpose.BID)),
                    D(0),
                )
                assert with_bids <= D("500")
                if runner.status == GridStatus.MAX_POSITION:
                    saw_capped = True
                    assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
                if runner.detail().carry_over:
                    saw_carry = True
        assert saw_capped and saw_carry
        assert runner.rt.rebalance_count >= 3
        assert price <= D("88.2")  # it fired on the reference price at or below 88.2
        assert price > D("88.2") * D("0.98")  # ... the first time it got there
        # The print that fired it took the whole level; the next book shows bids again and the
        # exit sells everything; one transaction switched the grid off.
        ask = str(price + D("0.010"))
        await world.feed(world.book(bids=[(str(price), "50")], asks=[(ask, "50")]))
        await world.advance(3)
        assert runner.mode == RunnerMode.STOPPED
        assert runner.open_qty() == 0
        async with world.sessionmaker() as session:
            epochs = (
                await session.scalars(select(GridEpochRow).where(GridEpochRow.grid_id == grid_id))
            ).all()
            buys = (
                await session.execute(
                    select(FillRow.price, FillRow.size).where(FillRow.side == "buy")
                )
            ).all()
            sells = (
                await session.execute(
                    select(FillRow.price, FillRow.size).where(FillRow.side == "sell")
                )
            ).all()
        assert len(epochs) == runner.rt.ladder_epoch + 1
        cost = sum((row.price * row.size for row in buys), D(0))
        proceeds = sum((row.price * row.size for row in sells), D(0))
        assert runner.rt.realized_pnl == proceeds - cost  # Lighter Standard: no fees
        assert world.alerts.kinds().count("grid_moved") == runner.rt.rebalance_count
    finally:
        await world.close()


async def test_trailing_up_carries_held_exits_over_to_the_new_ladder(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world, dynamic_config())
        runner = world.runner(grid_id)
        await move_to(world, D("99.000"), "d1")  # rung 1 (99.32) fills: its exit rests
        exits = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        assert len(exits) == 1
        exit_before = exits[0]
        # Up beyond 102 x 1.005: the range moves up around the price.
        await world.feed(world.book(bids=[("102.600", "50")], asks=[("102.610", "50")]))
        await world.advance(3)
        assert runner.rt.ladder_epoch == 1
        assert runner.rt.rebalance_count == 1
        assert runner.ladder is not None
        lo, hi = runner.ladder.range_lo, runner.ladder.range_hi
        assert lo is not None and hi is not None and lo < D("102.6") < hi
        # The held rung became a carry-over exit: the same order keeps resting.
        assert [o.row_id for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)] == [
            exit_before.row_id
        ]
        detail = runner.detail()
        assert [(r.ladder_epoch, r.index, r.carry_over) for r in detail.carry_over] == [
            (0, exit_before.owner.rung_index, True)
        ]
        async with world.sessionmaker() as session:
            rows = (
                await session.scalars(select(GridRungRow).where(GridRungRow.grid_id == grid_id))
            ).all()
        assert [(r.ladder_epoch, r.carry_over) for r in rows] == [(0, True)]
        # The new ladder's bids are of the new epoch only.
        assert {o.owner.ladder_epoch for o in world.live_by_purpose(grid_id, OrderPurpose.BID)} == {
            1
        }
        # The carry-over exit fills: a cycle, and the carry-over rung disappears.
        await world.feed(world.trade("u1", price="102.610", size="5", side=Side.BUY))
        await world.advance(2)
        assert runner.rt.cycles == 1
        assert runner.detail().carry_over == ()
        world.check_invariants()
    finally:
        await world.close()


async def test_rebalance_on_exit_waits_for_its_grace(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world, dynamic_config("rebalance_on_exit", exit_grace_seconds=10))
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("102.200", "50")], asks=[("102.210", "50")]))
        await world.advance(5)
        assert runner.rt.ladder_epoch == 0
        assert runner.rt.outside_since is not None
        assert runner.status == GridStatus.OUT_OF_RANGE
        # Back inside: the clock restarts.
        await world.feed(world.book(bids=[("101.000", "50")], asks=[("101.010", "50")]))
        await world.advance(2)
        assert runner.rt.outside_since is None
        await world.feed(world.book(bids=[("102.200", "50")], asks=[("102.210", "50")]))
        await world.advance(8)
        assert runner.rt.ladder_epoch == 0
        await world.advance(4)
        assert runner.rt.ladder_epoch == 1
        assert runner.rt.rebalance_count == 1
    finally:
        await world.close()


async def test_schedule_moves_only_when_the_price_moved_enough(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(
            world,
            dynamic_config("schedule", schedule_minutes=5, schedule_min_move_bps="100"),
        )
        runner = world.runner(grid_id)
        first = runner.rt.last_schedule_at
        assert first is not None
        # 5 minutes later the price is 0.5 % from the centre (sqrt(98 x 102) = 99.98): no move.
        await world.feed(world.book(bids=[("100.480", "50")], asks=[("100.490", "50")]))
        await world.advance(301, step=5)
        assert runner.rt.ladder_epoch == 0
        assert runner.rt.last_schedule_at is not None and runner.rt.last_schedule_at > first
        # 5 minutes more at 1.5 % away: it moves.
        await world.feed(world.book(bids=[("101.480", "50")], asks=[("101.490", "50")]))
        await world.advance(301, step=5)
        assert runner.rt.ladder_epoch == 1
    finally:
        await world.close()


async def test_cooldown_and_daily_cap_block_moves(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world, dynamic_config(cooldown_seconds=60, max_rebalances_per_day=2))
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("102.600", "50")], asks=[("102.610", "50")]))
        await world.advance(3)
        assert runner.rt.rebalance_count == 1
        await world.feed(world.book(bids=[("105.600", "50")], asks=[("105.610", "50")]))
        await world.advance(30, step=1)
        assert runner.rt.rebalance_count == 1  # the cooldown
        await world.advance(35, step=1)
        assert runner.rt.rebalance_count == 2
        await world.feed(world.book(bids=[("109.600", "50")], asks=[("109.610", "50")]))
        await world.advance(70, step=1)
        assert runner.rt.rebalance_count == 2  # the daily cap
        assert runner.status == GridStatus.OUT_OF_RANGE
    finally:
        await world.close()


async def test_a_bid_held_in_its_place_while_a_move_starts_never_rests(tmp_path: Path) -> None:
    """A bid passed the risk checks and is waiting in the order manager (step 4 of place,
    before its row is written) while the range moves: the move waits for it, the trading
    permit refuses it (no bids while REBALANCING), and it never rests at the old price."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world, dynamic_config())
        runner = world.runner(grid_id)
        allocator = world.om.allocator
        original: Callable[..., Awaitable[str]] = allocator.next
        gate = asyncio.Event()
        held: list[str] = []

        async def held_next(*args: Any, **kwargs: Any) -> str:
            # The wait itself is not database work: hide it from the replay harness's idle
            # probe (place() counts the client-id reservation as busy), or time could not move.
            world.om.db_busy.count -= 1
            try:
                await gate.wait()
            finally:
                world.om.db_busy.count += 1
            client_id = await original(*args, **kwargs)
            held.append(client_id)
            return client_id

        # The price rises above rung 2 (100.65): its new bid is held before its row is written.
        allocator.next = held_next  # type: ignore[method-assign]
        await world.feed(world.book(bids=[("101.000", "50")], asks=[("101.010", "50")]))
        await world.advance(1)
        bid_actions = [a for a in runner.actions.values() if a.kind == "bid"]
        assert bid_actions, "a bid should be waiting in the order manager"
        # Now the price runs away: the move starts, cancels the live bids and waits for the
        # held one.
        await world.feed(world.book(bids=[("102.600", "50")], asks=[("102.610", "50")]))
        await world.advance(2)
        assert runner.mode == RunnerMode.REBALANCING
        assert runner.rt.ladder_epoch == 0
        gate.set()  # the held bid goes on: the permit refuses it
        allocator.next = original  # type: ignore[method-assign]
        await world.advance(3)
        assert runner.rt.ladder_epoch == 1
        refused = [o for o in world.all_orders(grid_id) if o.client_id in held]
        assert refused and all(o.state == OrderState.REJECTED for o in refused)
        assert all("cannot place bids now" in (o.reject_reason or "") for o in refused)
        old_epoch_live = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.owner.ladder_epoch == 0
        ]
        assert old_epoch_live == []
        world.check_invariants()
    finally:
        await world.close()


# --------------------------------------------------------------------------- reloads keep the range
# Phase 4 review: a reload cleared a dynamic grid's moved range back to the saved one, so
# saving ANY change (a take-profit) on a grid that had trailed down rebuilt the ladder above
# the price, and its stop fired at once on inventory it had just bought. A reload now keeps
# the moved range unless the saved range itself changed (§9.10 as amended, D-127).


async def trailed_down_holding(world: GridWorld) -> int:
    """A trailing grid (98-102, 300 bps stop) slides to 96 with no print: it moves its range
    around 96; then its top bid buys and the price settles at 94.005."""
    grid_id = await start(world, dynamic_config(risk={"stop_loss_bps": "300"}))
    runner = world.runner(grid_id)
    await world.feed(world.book(bids=[("96.000", "50")], asks=[("96.010", "50")]))
    await world.advance(5)
    assert runner.rt.ladder_epoch == 1
    assert runner.rt.range_min is not None and runner.rt.range_min < D("96")
    top = max(o.price for o in world.live_by_purpose(grid_id, OrderPurpose.BID))
    low, ask = str(top - D("0.020")), str(top - D("0.010"))
    await world.feed(world.book(bids=[(low, "50")], asks=[(ask, "50")]))
    await world.feed(world.trade("b1", price=low, size="50", side=Side.SELL))
    await world.advance(3)
    await world.feed(world.book(bids=[("94.000", "50")], asks=[("94.010", "50")]))
    await world.advance(3)
    assert runner.open_qty() > 0
    assert runner.rt.stop_state == "none"
    return grid_id


def assert_reloaded_in_place(
    world: GridWorld, grid_id: int, before: tuple[Any, ...], *, epoch: int
) -> None:
    runner = world.runner(grid_id)
    qty, stop, lo, hi, moves = before
    assert runner.rt.ladder_epoch == epoch
    assert (runner.rt.range_min, runner.rt.range_max) == (lo, hi)  # the moved range is kept
    assert runner.rt.rebalance_count == moves
    assert runner.rt.stop_state == "none"
    assert runner.open_qty() == qty
    assert runner.current_stop() == stop
    assert runner.mode == RunnerMode.ACTIVE
    assert "grid_stop_loss" not in world.alerts.kinds()
    assert not [o for o in world.all_orders(grid_id) if o.owner.purpose == OrderPurpose.STOP_EXIT]


def snapshot(world: GridWorld, grid_id: int) -> tuple[Any, ...]:
    runner = world.runner(grid_id)
    rt = runner.rt
    return (
        runner.open_qty(),
        runner.current_stop(),
        rt.range_min,
        rt.range_max,
        rt.rebalance_count,
    )


async def test_a_take_profit_edit_keeps_a_trailed_range_and_its_stop(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await trailed_down_holding(world)
        runner = world.runner(grid_id)
        before = snapshot(world, grid_id)
        # The saved range's stop (98 x 0.97 = 95.06) would be above the price (94.005).
        assert runner._ref == D("94.005")
        data = dynamic_config(risk={"stop_loss_bps": "300"}).model_dump(mode="json")
        data["take_profit_bps"] = "60"
        await save_settings(world, grid_id, GridConfig.model_validate(data))
        await world.advance(30)
        assert runner.rt.config_revision == 2
        assert_reloaded_in_place(world, grid_id, before, epoch=2)
        world.check_invariants()
    finally:
        await world.close()


async def test_a_market_rule_change_keeps_a_trailed_range_and_its_stop(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await trailed_down_holding(world)
        before = snapshot(world, grid_id)
        set_rules(world, min_size="0.060")
        await world.advance(30)
        assert_reloaded_in_place(world, grid_id, before, epoch=2)
        world.check_invariants()
    finally:
        await world.close()


async def test_saving_a_new_range_on_a_dynamic_grid_applies_it(tmp_path: Path) -> None:
    """Only a change of the saved range itself replaces the moved one (here a range around
    the price, so the stop stays where the inventory was bought)."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await trailed_down_holding(world)
        runner = world.runner(grid_id)
        held_stop = runner.current_stop()
        data = dynamic_config(risk={"stop_loss_bps": "300"}).model_dump(mode="json")
        data["range"] = {"min_price": "92", "max_price": "96"}
        await save_settings(world, grid_id, GridConfig.model_validate(data))
        await world.advance(10)
        assert (runner.rt.range_min, runner.rt.range_max) == (None, None)  # the saved range
        assert runner.ladder is not None and runner.ladder.range_lo == D("92")
        assert runner.rt.stop_state == "none"
        assert runner.current_stop() == held_stop  # the held ladder's stop is the highest
    finally:
        await world.close()


async def test_rebalance_on_exit_never_counts_an_exit_seen_before_a_disarm(tmp_path: Path) -> None:
    """Phase 4 review, round 2: ``outside_since`` was followed only while ACTIVE. Out for 100 s,
    then disarmed while the price came back inside for 10 minutes (never seen), then out again
    and armed: the 300 s grace counted from the FIRST exit and the range moved at once. Now
    every price the runner sees updates it, in every mode, and a disarm starts it afresh."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world, dynamic_config("rebalance_on_exit", exit_grace_seconds=300))
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("105.000", "50")], asks=[("105.010", "50")]))
        await world.advance(100)
        first_seen = runner.rt.outside_since
        assert first_seen is not None
        disarmed_at = world.now
        await world.disarm()
        # A disarm starts the grace afresh (still outside: counted from the disarm on).
        assert runner.rt.outside_since is not None and runner.rt.outside_since >= disarmed_at
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        await world.advance(600)
        assert runner.rt.outside_since is None  # seen inside while disarmed
        await world.feed(world.book(bids=[("105.000", "50")], asks=[("105.010", "50")]))
        await world.advance(5)
        seen_out = runner.rt.outside_since
        assert seen_out is not None  # seen leaving while disarmed
        world.arm()
        await world.advance(10)
        assert runner.rt.rebalance_count == 0 and runner.rt.ladder_epoch == 0
        assert runner.rt.outside_since == seen_out
        await world.advance(290)  # 300 s after it was seen leaving: now it moves
        assert runner.rt.rebalance_count == 1
        async with world.sessionmaker() as session:
            from app.db.models import GridRuntimeRow

            stored = await session.get(GridRuntimeRow, grid_id)
            assert stored is not None and stored.rebalance_count == 1
    finally:
        await world.close()


async def test_switching_a_rebalance_on_exit_grid_on_forgets_an_old_exit(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start(world, dynamic_config("rebalance_on_exit", exit_grace_seconds=300))
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("105.000", "50")], asks=[("105.010", "50")]))
        await world.advance(100)
        assert runner.rt.outside_since is not None
        await world.disable(grid_id)
        await world.advance(600)  # switched off: the price is not watched
        switched_on_at = world.now
        assert (await world.enable(grid_id)).ok
        # The exit seen before the switch-off is forgotten: still outside, counted from now.
        since = runner.rt.outside_since
        assert since is None or since >= switched_on_at
        async with world.sessionmaker() as session:
            from app.db.models import GridRuntimeRow

            stored = await session.get(GridRuntimeRow, grid_id)
            assert stored is not None
            assert stored.outside_since is None or stored.outside_since >= switched_on_at
        await world.advance(10)
        assert runner.rt.rebalance_count == 0
        await world.advance(300)
        assert runner.rt.rebalance_count == 1  # 300 s after it was switched on outside
    finally:
        await world.close()
