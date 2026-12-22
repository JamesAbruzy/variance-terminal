"""The grid supervisor: switching grids, the arm check, the gates the trading permit and the
risk engine ask, reloads, read-only mode, paper reset and adoption (Phase 4 contract §9.2,
§9.10, §9.12, §9.13; D-110, D-127, D-133)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from runner_fakes import (
    GRID_BN_SOL,
    GRID_SOL,
    FakeEngine,
    GridWorld,
    build_world,
    crash_world,
    save_settings,
    sol_grid_config,
)
from sqlalchemy import select

from app.db.models import GridLotRow, GridRow, GridRuntimeRow
from app.domain.enums import MarketType, Side, TradingMode, VenueId
from app.grid.config import GridConfig
from app.grid.numeric import grid_context
from app.grid.store import delete_grid, get_grid, update_grid
from app.orders.reconcile import Mismatch
from app.orders.types import OrderOwner, OrderPurpose
from app.strategies.grid.runner import GridBusy
from app.strategies.grid.status import RunnerMode
from app.strategies.grid.supervisor import NoPositionMismatch

D = Decimal
LI = VenueId.LIGHTER


async def on(world: GridWorld, config: GridConfig | None = None) -> int:
    grid_id = await world.create_grid(config or sol_grid_config())
    await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
    result = await world.enable(grid_id)
    assert result.ok, result
    return grid_id


async def run(world: GridWorld, coro):  # type: ignore[no-untyped-def]
    return await world.wait(asyncio.get_running_loop().create_task(coro))


# --------------------------------------------------------------------------- switching


async def test_enable_while_disarmed_observes_then_arming_activates(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        runner = world.runner(grid_id)
        assert runner.mode == RunnerMode.OBSERVE
        async with world.sessionmaker() as session:
            row = await session.get(GridRow, grid_id)
            assert row is not None and row.enabled
        results = world.arm()
        assert results[grid_id].ok and results[grid_id].mode == RunnerMode.ACTIVE
        assert world.supervisor.counters().running == 1
        assert world.supervisor.counters().enabled == 1
    finally:
        await world.close()


async def test_one_switched_on_grid_per_market_and_per_spot_base(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        first = await on(world)
        second = await world.create_grid(sol_grid_config())
        result = await world.enable(second)
        assert not result.ok
        assert any(
            f"Grid {first} already trades SOL-PERP on Lighter" in reason
            for reason in result.reasons
        )
        assert world.runner(second).mode == RunnerMode.STOPPED
    finally:
        await world.close()


async def test_a_take_profit_below_fees_refuses_to_arm(tmp_path: Path) -> None:
    """Binance perp pays 2 bps maker on paper: a 3 bps take-profit cannot cover both sides."""
    world = await build_world(tmp_path / "engine.db", specs=[GRID_BN_SOL])
    try:
        config = sol_grid_config(venue="binance", symbol="SOL-PERP", take_profit_bps="3")
        grid_id = await world.create_grid(config)
        await world.feed(world.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
        result = await world.enable(grid_id)
        assert not result.ok
        assert [issue.code for issue in result.issues] == ["take_profit_below_fees"]
    finally:
        await world.close()


async def test_the_arm_check_lists_every_reason(tmp_path: Path) -> None:
    world = await build_world(
        tmp_path / "engine.db",
        engine=FakeEngine(lease=True),
        settings={"risk_max_order_notional_usd": "50"},
    )
    try:
        config = sol_grid_config(leverage=3, total_usd="20000")
        grid_id = await world.create_grid(config)
        await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
        result = await world.enable(grid_id)
        assert not result.ok
        assert any("RISK_MAX_ORDER_NOTIONAL_USD" in r for r in result.reasons)
        assert any("needs $20000.00 of USDC" in r for r in result.reasons)
        assert any("leverage is stored but not simulated" in w for w in result.warnings)
    finally:
        await world.close()


async def test_disable_cancels_orders_then_stops(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        assert len(world.live_orders(grid_id)) == 3
        await world.disable(grid_id)
        runner = world.runner(grid_id)
        assert runner.mode in (RunnerMode.STOPPING, RunnerMode.STOPPED)
        await world.advance(2)
        assert runner.mode == RunnerMode.STOPPED
        assert world.live_orders(grid_id) == []
        assert runner.summary().status.value == "stopped"
        async with world.sessionmaker() as session:
            row = await session.get(GridRow, grid_id)
            assert row is not None and (row.enabled, row.status) == (False, "stopped")
    finally:
        await world.close()


async def test_a_switched_off_grid_with_orders_at_boot_cancels_them(tmp_path: Path) -> None:
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await on(world)
    world.arm()
    await world.advance(1)
    assert len(world.live_orders(grid_id)) == 3
    # Switch it off in the database only, as if the process died right after the switch.
    async with world.sessionmaker() as session:
        row = await session.get(GridRow, grid_id)
        assert row is not None
        row.enabled = False
        await session.commit()
    now = world.now
    await world.close()
    world = await build_world(db, create=False, start=now)
    try:
        runner = world.runner(grid_id)
        assert runner.mode == RunnerMode.STOPPING
        await world.advance(2)
        assert runner.mode == RunnerMode.STOPPED
        assert world.live_orders(grid_id) == []
    finally:
        await world.close()


# --------------------------------------------------------------------------- gates


async def test_the_grid_gate_follows_mode_and_epoch(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        sup = world.supervisor
        bid = OrderOwner(grid_id, OrderPurpose.BID, 0, 2)
        tp = OrderOwner(grid_id, OrderPurpose.TAKE_PROFIT, 0, 2)
        stop = OrderOwner(grid_id, OrderPurpose.STOP_EXIT, 0, None)
        assert sup.grid_gate(bid) == f"Grid {grid_id} cannot place bids now (observe)."
        assert sup.grid_gate(tp) == f"Grid {grid_id} cannot place take-profits now (observe)."
        world.arm()
        assert sup.grid_gate(bid) is None
        assert sup.grid_gate(tp) is None
        assert sup.grid_gate(stop) == f"Grid {grid_id} cannot send a stop exit now (active)."
        old = OrderOwner(grid_id, OrderPurpose.BID, 7, 2)
        assert sup.grid_gate(old) == (
            f"Grid {grid_id}'s ladder has moved to epoch 0; this bid belongs to epoch 7."
        )
        assert sup.grid_gate(OrderOwner(999, OrderPurpose.BID, 0, 0)) == "Grid 999 is switched off."
        # A blocking mismatch pauses bids, not exits.
        world.om.report_mismatch(
            Mismatch(
                kind="position_mismatch",
                severity="error",
                key="position:SOL-PERP",
                symbol="SOL-PERP",
                client_id=None,
                venue_order_id=None,
                grid_ids=(grid_id,),
                message="test",
                detail={},
            ),
            venue=LI,
            account="main",
        )
        assert sup.grid_gate(bid) == (
            f"Grid {grid_id} is paused by a reconciliation mismatch (position_mismatch)."
        )
        assert sup.grid_gate(tp) is None
        world.kill()
        assert world.runner(grid_id).mode == RunnerMode.OBSERVE
        assert sup.grid_gate(tp) is not None
    finally:
        await world.close()


async def test_rung_facts_exposure_and_expected_positions(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        sup = world.supervisor
        facts = sup.rung_facts(OrderOwner(grid_id, OrderPurpose.BID, 0, 2))
        assert facts is not None
        assert (facts.price, facts.size, facts.tp_price) == (D("99.919"), D("1.000"), D("100.419"))
        assert facts.current_epoch == 0 and facts.known and not facts.carry_over
        assert len(facts.live_client_ids) == 1
        assert facts.position_cap == D("500") and facts.rest_cap == 30
        # Rung 2 fills: the grid holds 1.000.
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await world.advance(1)
        facts = sup.rung_facts(OrderOwner(grid_id, OrderPurpose.TAKE_PROFIT, 0, 2))
        assert facts is not None
        assert facts.held == D("1.000") and not facts.settling
        assert facts.lot_floor is None  # its own bid: the preview's take-profit applies
        exposure = sup.exposure()
        assert exposure.grids[grid_id].held_cost == D("99.919")
        assert sup.expected_positions(LI, "main") == {"SOL-PERP": D("1.000")}
        assert sup.expected_positions(VenueId.BINANCE, "main") == {}
    finally:
        await world.close()


# --------------------------------------------------------------------------- reloads


async def test_saving_a_running_grid_reloads_it(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        # Rung 2 fills and rests its take-profit.
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await world.advance(1)
        (exit_before,) = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        record = await get_grid(world.sessionmaker, grid_id)
        new_config = sol_grid_config(ladder={"rungs": 7})

        async def save() -> None:
            async with world.supervisor.reload_guard(grid_id):
                saved = await update_grid(
                    world.sessionmaker, grid_id, record.revision, new_config, world.now
                )
                await world.supervisor.reload(grid_id, saved)

        await run(world, save())
        await world.advance(2)
        assert runner.mode == RunnerMode.ACTIVE
        assert runner.rt.ladder_epoch == 1
        assert runner.rt.config_revision == 2
        assert runner.ladder is not None and len(runner.ladder.rungs) == 7
        # The held rung's exit keeps resting (carry-over); the bids are the new ladder's.
        exits = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        assert [o.row_id for o in exits] == [exit_before.row_id]
        assert {o.owner.ladder_epoch for o in world.live_by_purpose(grid_id, OrderPurpose.BID)} == {
            1
        }
        reloads = [o for o in world.all_orders(grid_id) if o.cancel_reason is not None]
        assert reloads and all(o.cancel_reason.value == "reload" for o in reloads)
        world.check_invariants()
    finally:
        await world.close()


async def test_a_grid_finishing_its_stop_answers_grid_busy(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world, sol_grid_config(risk={"stop_loss_bps": "100"}))
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await world.advance(1)
        # No bids at all below the stop: the exit cannot sell, it waits.
        await world.feed(world.book(bids=[], asks=[("95.010", "5")]))
        await world.feed(world.trade("t2", price="95.000", size="0.1", side=Side.SELL))
        await world.advance(1)
        assert runner.mode == RunnerMode.STOP_EXIT
        with pytest.raises(GridBusy, match="finishing its stop loss"):
            async with world.supervisor.reload_guard(grid_id):
                pass
    finally:
        await world.close()


# --------------------------------------------------------------------------- read-only, reset


async def test_without_the_lease_the_supervisor_is_read_only(tmp_path: Path) -> None:
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await on(world)
    now = world.now
    await world.close()
    world = await build_world(db, create=False, start=now, engine=FakeEngine(lease=False))
    try:
        sup = world.supervisor
        assert sup.read_only
        runner = world.runner(grid_id)
        assert runner.read_only
        result = await world.enable(grid_id)
        assert not result.ok and "trading lease" in result.reasons[0]
        assert sup.summaries()[grid_id].status.value == "disarmed"  # the stored status
    finally:
        await world.close()


async def test_paper_reset_clears_inventory_and_counters(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await world.advance(1)
        assert runner.open_qty() == D("1.000")
        await world.disarm()
        await world.disable(grid_id)
        await world.advance(2)
        await run(world, world.supervisor.reset_inventory(LI))
        assert runner.open_qty() == 0
        assert (runner.rt.cycles, runner.rt.realized_pnl, runner.rt.volume_usd) == (0, 0, 0)
        assert runner.rt.ladder_epoch == 0
        async with world.sessionmaker() as session:
            stored = await session.get(GridRuntimeRow, grid_id)
            assert stored is not None and stored.volume_usd == 0
    finally:
        await world.close()


async def test_adopting_a_position_needs_a_position_mismatch(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        with pytest.raises(NoPositionMismatch):
            await run(world, world.supervisor.adopt_position(grid_id))
    finally:
        await world.close()


async def test_adopting_a_position_adds_an_adopted_lot(tmp_path: Path) -> None:
    """The account holds 1.000 SOL the grid does not know about (its lots were lost): after
    the position mismatch, adoption gives the grid one adopted lot at the venue's entry
    price; its take-profit then respects that lot's break-even (D-136)."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await world.advance(1)
        await world.disarm()
        await world.advance(2)
        # Lose the grid's lots (as a restored database would) and let reconciliation see it.
        runner.lots = []
        async with world.sessionmaker() as session:
            for lot in (await session.scalars(select(GridLotRow))).all():
                await session.delete(lot)
            await session.commit()
        for _ in range(2):
            await run(world, world.om.reconcile(LI, "main", "manual"))
            await world.advance(11)
        assert world.supervisor.blocking_mismatch(grid_id) == "position_mismatch"
        await run(world, world.supervisor.adopt_position(grid_id))
        assert runner.open_qty() == D("1.000")
        (lot,) = runner.lots
        assert lot.adopted and lot.fill_row_id is None and lot.price == D("99.919")
        assert lot.rung_key == (0, 2)
    finally:
        await world.close()


async def test_delete_check_and_rearm_facts(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        check = world.supervisor.delete_check(grid_id)
        assert check.running and check.open_orders == 3
        facts = world.supervisor.rearm_facts()
        assert [(f.grid_id, f.position_key, f.live_orders) for f in facts] == [
            (grid_id, "SOL-PERP", 3)
        ]
        assert facts[0].last_ref_price is not None
    finally:
        await world.close()


def test_market_types_are_keyed_for_reconciliation() -> None:
    config = sol_grid_config()
    assert config.market_type == MarketType.PERP
    assert GRID_SOL.symbol == "SOL-PERP"
    assert TradingMode.PAPER.value == "paper"
    assert isinstance(GRID_SOL.venue, VenueId)


async def test_a_deleted_grid_is_forgotten(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        first = await on(world)
        second = await world.create_grid(sol_grid_config(symbol="ETH-PERP"))
        await world.disable(first)
        await world.advance(1)
        assert world.supervisor.delete_check(first).running is False
        await delete_grid(world.sessionmaker, first)
        await run(world, world.supervisor.forget(first))
        assert world.supervisor.runner(first) is None
        assert first not in world.supervisor.summaries()
        # A runner that finds its grid deleted without being told drops itself.
        await on_off(world, second)
        runner = world.runner(second)
        await delete_grid(world.sessionmaker, second)
        runner.rt = runner.rt.replace(last_ref_price=D("1"))
        runner._writer.submit("probe", lambda: runner._persist_runtime({"last_ref_price": D("1")}))
        await world.advance(1)
        assert world.supervisor.runner(second) is None
    finally:
        await world.close()


async def on_off(world: GridWorld, grid_id: int) -> None:
    """Load a runner for ``grid_id`` (switch it on and off again)."""
    await world.wait(asyncio.get_running_loop().create_task(world.supervisor.enable(grid_id)))
    await world.disable(grid_id)
    await world.advance(1)


async def test_the_runtime_detail_the_api_returns(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await world.advance(1)
        detail = world.supervisor.detail(grid_id).model_dump(mode="json")
        summary = detail["summary"]
        assert (summary["status"], summary["mode"], summary["open_orders"]) == (
            "running",
            "active",
            3,
        )
        assert (summary["bids_live"], summary["exits_live"], summary["rest_cap"]) == (2, 1, 30)
        assert summary["inventory_size"] == "1"
        assert summary["inventory_cost_usd"] == "99.919"
        assert summary["avg_entry"] == "99.919"  # the tick's decimals
        assert summary["volume_usd"] == "99.919"
        assert (summary["range_min"], summary["range_max"]) == ("96", "104")
        assert [r["index"] for r in detail["rungs"]] == [0, 1, 2, 3, 4]
        rung2 = detail["rungs"][2]
        assert (rung2["phase"], rung2["held"], rung2["in_plan"]) == ("exiting", "1", False)
        assert rung2["exit"]["price"] == "100.419" and rung2["exit"]["purpose"] == "take_profit"
        assert rung2["bid"] is None
        assert [r["phase"] for r in detail["rungs"]] == [
            "bidding",
            "bidding",
            "exiting",
            "idle",
            "idle",
        ]
        assert detail["carry_over"] == []
        assert len(detail["orders"]) == 3
        assert detail["fills"][0]["price"] == "99.919" and detail["fills"][0]["purpose"] == "bid"
        counters = world.supervisor.counters()
        assert (counters.running, counters.enabled, counters.parked_exits, counters.settling) == (
            1,
            1,
            0,
            0,
        )
        before = world.supervisor.summaries_version()
        await world.feed(world.trade("t2", price="97.900", size="2", side=Side.SELL))
        await world.advance(1)
        assert world.supervisor.summaries_version() > before
    finally:
        await world.close()


async def test_every_order_goes_to_a_paper_venue(tmp_path: Path) -> None:
    """Paper only (Phase 4 rule 3): the order manager the runner places through holds only
    simulated adapters, and every order reached the paper venue through the order manager's
    call (the permit saw an active call for each)."""
    world = await build_world(tmp_path / "engine.db")
    try:
        assert all(type(a).simulated for a in world.om.trading_adapters().values())
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        orders = world.all_orders(grid_id)
        assert orders and all(
            o.venue_order_id and o.venue_order_id.startswith("paper-") for o in orders
        )
    finally:
        await world.close()


async def test_a_quick_re_arm_during_a_disarm_counts_the_grids_own_bids(tmp_path: Path) -> None:
    """Phase 4 review: armed again while the disarm's cancels are still on their way, the
    grid's bids still hold their reservation on the paper account. The collateral check
    counts them as the grid's own: the grid goes ACTIVE, not ERROR."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world, sol_grid_config(total_usd="8000"))
        world.arm()
        await world.advance(2)
        runner = world.runner(grid_id)
        assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
        world.engine.armed = False
        disarm = asyncio.get_running_loop().create_task(world.supervisor.on_engine_disarm())
        await world.settle()
        assert disarm.done()
        # The cancels are requested (stored) but the venue has not answered yet.
        live = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert len(live) == 3 and all(o.cancel_wanted for o in live)
        result = world.arm()[grid_id]
        assert result.ok, result.reasons
        assert runner.mode == RunnerMode.ACTIVE
        await world.advance(5)
        assert runner.mode == RunnerMode.ACTIVE
        assert runner.rt.error is None
        # The old bids are gone; the grid bids again with the money they released.
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert len(bids) == 3 and not any(o.cancel_wanted for o in bids)
        world.check_invariants()
    finally:
        await world.close()


# --------------------------------------------------------------------------- review, round 2


async def lose_lots_of_rung(world: GridWorld, grid_id: int, rung: int) -> list[Any]:
    """Lose a rung's lots (memory and database, as a restored database would) and let two
    reconciliations raise the position mismatch."""
    runner = world.runner(grid_id)
    lost = [lot for lot in runner.lots if lot.rung_index == rung]
    runner.lots = [lot for lot in runner.lots if lot.rung_index != rung]
    async with world.sessionmaker() as session:
        for row in (await session.scalars(select(GridLotRow))).all():
            if row.rung_index == rung:
                await session.delete(row)
        await session.commit()
    for _ in range(2):
        await run(world, world.om.reconcile(LI, "main", "manual"))
        await world.advance(11)
    assert world.supervisor.blocking_mismatch(grid_id) == "position_mismatch"
    return lost


async def two_rungs_bought(world: GridWorld, grid_id: int) -> None:
    """Rung 2 buys 1.000 at 99.919, then rung 1 buys 1.021 at 97.940."""
    await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
    await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
    await world.advance(1)
    await world.feed(world.book(bids=[("97.900", "5")], asks=[("97.930", "5")]))
    await world.feed(world.trade("t2", price="97.900", size="3", side=Side.SELL))
    await world.advance(1)


async def test_adopting_beside_lots_at_other_prices_prices_the_lost_coins_exactly(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2: the adopted lot was priced at the account's AVERAGE entry
    (98.919 here), not what the lost coins cost (99.919): the grid's PnL no longer tied out
    with the account and the take-profit could sell them below cost while booking a profit.
    On an account that is the grid's alone the paper ledger prices them exactly."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        await two_rungs_bought(world, grid_id)
        world.check_invariants()
        await world.disarm()
        await world.advance(2)
        lost = await lose_lots_of_rung(world, grid_id, 2)
        assert [(lot.qty_open, lot.price) for lot in lost] == [(D("1.000"), D("99.919"))]
        await run(world, world.supervisor.adopt_position(grid_id))
        adopted = [lot for lot in runner.lots if lot.adopted]
        assert [(lot.qty_open, lot.price, lot.rung_key) for lot in adopted] == [
            (D("1.000"), D("99.919"), (0, 2))
        ]
        assert not runner.pnl_estimated
        world.check_invariants()  # the tie-out holds again, exactly
        (alert,) = [a for a in world.alerts.alerts if a.title.endswith("position adopted")]
        assert "priced from the paper account" in alert.detail
        # Each rung's exit at its own price: the adopted coins never sell below their cost.
        world.arm()
        await world.feed(world.book(bids=[("97.900", "5")], asks=[("97.930", "5")]))
        await world.advance(2)
        exits = {
            (o.owner.rung_index, o.price, o.size)
            for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        }
        assert exits == {(1, D("98.430"), D("1.021")), (2, D("100.419"), D("1.000"))}
        world.check_invariants()
    finally:
        await world.close()


async def test_adopting_on_a_shared_account_is_an_estimate_flagged_as_such(
    tmp_path: Path,
) -> None:
    """Another grid is on the same paper account, so its ledger is not this grid's alone: the
    adopted price is an ESTIMATE, the larger of the venue's average entry and the cost the
    position implies (every grid's lots on the key taken out). Here rung 2 bought 1.000 at
    99.919, rung 1 bought 1.021 at 97.940, rung 1's take-profit sold (a venue keeps its average
    entry on a reduce) and rung 1 bought again; rung 2's lot is then lost. The implied cost
    (98.919..., the average before the rebuy) is above the venue's average entry (98.424...),
    so it is chosen. It is still below what the coins cost (99.919): an estimate, and the grid
    says so (``pnl_estimated``, the alert) and is left out of the tie-out."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        other = await world.create_grid(sol_grid_config(symbol="ETH-PERP"))
        await world.wait(asyncio.get_running_loop().create_task(world.supervisor.enable(other)))
        assert world.supervisor.runner(other) is not None  # loaded (it cannot start: no rules)
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        await two_rungs_bought(world, grid_id)
        # Rung 1's take-profit (98.430) sells, then rung 1 buys again at 97.940.
        await world.feed(world.book(bids=[("98.420", "5")], asks=[("98.440", "5")]))
        await world.feed(world.trade("t3", price="98.440", size="2", side=Side.BUY))
        await world.advance(2)
        assert runner.rt.cycles == 1
        await world.feed(world.book(bids=[("97.900", "5")], asks=[("97.930", "5")]))
        await world.feed(world.trade("t4", price="97.900", size="3", side=Side.SELL))
        await world.advance(2)
        assert runner.open_qty() == D("2.021")
        await world.disarm()
        await world.advance(2)
        await lose_lots_of_rung(world, grid_id, 2)
        size = world.position(LI, "SOL-PERP")
        view = world.broker.account_view(LI, "main")
        (position,) = [p for p in view.positions if p.symbol == "SOL-PERP"]
        entry = position.entry_price
        assert size == D("2.021") and entry is not None
        await run(world, world.supervisor.adopt_position(grid_id))
        (adopted,) = [lot for lot in runner.lots if lot.adopted]
        with grid_context():
            implied = (size * entry - D("1.021") * D("97.940")) / D("1.000")
        assert entry < implied < D("99.919")
        assert adopted.price == implied and adopted.qty_open == D("1.000")
        assert runner.pnl_estimated
        (alert,) = [a for a in world.alerts.alerts if a.title.endswith("position adopted")]
        assert "an estimate of what the lost coins cost" in alert.detail
        assert "estimates from here on" in alert.detail
        world.check_invariants()  # the estimated grid is left out of the tie-out
    finally:
        await world.close()


async def test_switching_off_stops_the_grid_at_once_even_when_the_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4 review, round 2: switching off changed nothing until its database write
    committed: the grid kept placing meanwhile, and stayed ACTIVE when the write failed. The
    runner is now off in memory first (the permit refuses its orders at once), and a write that
    fails is retried in the background while the grid stays off."""
    import app.strategies.grid.supervisor as supervisor_module

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        assert len(world.live_orders(grid_id)) == 3
        release = asyncio.Event()
        real = supervisor_module.set_enabled
        calls = {"n": 0}

        async def locked(*args: Any, **kwargs: Any) -> Any:  # a write waiting on a lock
            calls["n"] += 1
            await release.wait()
            raise RuntimeError("database is locked")

        monkeypatch.setattr(supervisor_module, "set_enabled", locked)
        task = asyncio.get_running_loop().create_task(
            world.supervisor.disable(grid_id, reason="test")
        )
        for _ in range(50):
            await asyncio.sleep(0)
        assert not task.done()  # the write is still waiting...
        bid = OrderOwner(grid_id, OrderPurpose.BID, 0, 2)
        exit_ = OrderOwner(grid_id, OrderPurpose.TAKE_PROFIT, 0, 2)
        # ...but the grid is already off: the permit refuses its orders, it cancels them.
        assert world.supervisor.grid_gate(bid) == f"Grid {grid_id} is switched off."
        assert world.supervisor.grid_gate(exit_) == f"Grid {grid_id} is switched off."
        assert runner.mode == RunnerMode.STOPPING and not runner.record.enabled
        release.set()
        with pytest.raises(RuntimeError, match="database is locked"):
            await task
        await world.advance(5)  # the cancels land; two more attempts fail meanwhile
        assert runner.mode == RunnerMode.STOPPED
        assert world.live_orders(grid_id) == []
        assert calls["n"] >= 3
        assert "grid_error" in world.alerts.kinds()  # after 3 failures
        async with world.sessionmaker() as session:
            row = await session.get(GridRow, grid_id)
            assert row is not None and row.enabled  # not stored yet
        monkeypatch.setattr(supervisor_module, "set_enabled", real)
        await world.advance(3)  # the background retry stores it
        async with world.sessionmaker() as session:
            row = await session.get(GridRow, grid_id)
            assert row is not None and not row.enabled
        assert runner.mode == RunnerMode.STOPPED
        assert world.live_orders(grid_id) == []
    finally:
        await world.close()


async def test_a_paper_reset_settles_a_held_back_sell_also_after_a_restart(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2: the grid's lot was lost, then its take-profit filled: the sell
    could not fit, so it was held back (the rung SETTLING, a ``fills_missing`` mismatch pausing
    every bid). A paper reset kept that sell unapplied: the grid stayed paused for ever, across
    restarts too. The reset now marks every owned fill applied and resolves the mismatch."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await on(world)
    world.arm()
    await world.advance(1)
    runner = world.runner(grid_id)
    await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
    await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
    await world.advance(1)
    (exit_order,) = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
    runner.lots = []
    async with world.sessionmaker() as session:
        for row in (await session.scalars(select(GridLotRow))).all():
            await session.delete(row)
        await session.commit()
    await world.feed(world.book(bids=[("100.400", "5")], asks=[("100.430", "5")]))
    await world.advance(1)
    await world.feed(world.trade("t2", price=str(exit_order.price), size="2", side=Side.BUY))
    await world.advance(40)
    assert runner.held_back
    assert world.supervisor.blocking_mismatch(grid_id) == "fills_missing"
    await world.disarm()
    await world.disable(grid_id)
    await world.advance(5)
    await run(world, world.broker.reset(LI))
    await run(world, world.supervisor.reset_inventory(LI))
    assert not runner.held_back and runner.open_qty() == 0
    assert world.supervisor.blocking_mismatch(grid_id) is None
    assert runner.summary().settling_rungs == 0
    await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(45)
    assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
    assert world.supervisor.blocking_mismatch(grid_id) is None
    await world.disarm()
    await world.disable(grid_id)
    await world.advance(5)
    crash_at = world.now
    await crash_world(world)
    world = await build_world(db, create=False, start=crash_at + timedelta(seconds=1))
    try:
        runner = world.runner(grid_id)
        assert not runner.held_back and runner.summary().settling_rungs == 0
        await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(45)
        assert world.supervisor.blocking_mismatch(grid_id) is None
        assert runner.status.value == "running"
        assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
    finally:
        await world.close()


async def test_a_deleted_grids_inventory_still_counts_in_the_gross_exposure(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2 (risk check 16): deleting a grid that still holds inventory
    drops its runner, so the grids' view of the exposure (``exposure()``) no longer counts it.
    Check 16 takes the larger of that view and every paper account's positions
    (``paper_positions_value``, the control layer's half), and the accounts' view still holds
    the leftover position: one place counts it, never two."""
    from app.engine.risk import paper_positions_value

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        await world.feed(world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await world.feed(world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await world.advance(1)
        before = world.supervisor.exposure().inventory_value_usd
        assert before > 0
        await world.disarm()
        await world.disable(grid_id)
        await world.advance(5)
        await delete_grid(world.sessionmaker, grid_id)
        await run(world, world.supervisor.forget(grid_id))
        assert world.supervisor.exposure().grids == {}  # the grids' view no longer has it
        assert world.position(LI, "SOL-PERP") == D("1.000")
        accounts = paper_positions_value(world.broker)()
        assert accounts >= D("99")  # 1.000 SOL at the mark: still counted by check 16
    finally:
        await world.close()


async def test_a_save_after_a_failed_switch_off_never_switches_the_grid_back_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch-off's write keeps failing (the database still says ON), then the operator
    saves new settings: the save must not switch the grid back on in memory (a STOPPED runner
    used to copy the record's ON), so arming again trades nothing."""
    import app.strategies.grid.supervisor as supervisor_module

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await on(world)
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)

        async def failing(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("database is locked")

        monkeypatch.setattr(supervisor_module, "set_enabled", failing)
        with pytest.raises(RuntimeError):
            await run(world, world.supervisor.disable(grid_id, reason="test"))
        await world.advance(3)
        assert runner.mode == RunnerMode.STOPPED and world.live_orders(grid_id) == []
        saved = await save_settings(world, grid_id, sol_grid_config(take_profit_bps="60"))
        assert saved.enabled  # the database still says ON
        assert not runner.record.enabled
        world.supervisor.on_engine_armed()
        await world.advance(3)
        assert runner.mode == RunnerMode.STOPPED
        assert world.live_orders(grid_id) == []
        assert world.supervisor.grid_gate(OrderOwner(grid_id, OrderPurpose.BID, 0, 2)) == (
            f"Grid {grid_id} is switched off."
        )
    finally:
        await world.close()
