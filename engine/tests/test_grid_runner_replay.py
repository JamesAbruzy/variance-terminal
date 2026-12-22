"""Grids run through recorded and synthetic markets, end to end, against the paper venue
(Phase 4 contract §13 item 3).

Every scenario runs the real paper venue, the real order manager and the real grid supervisor
on one virtual clock and one SQLite file (``runner_fakes.build_world``). After every step the
invariants are checked (``GridWorld.check_invariants``):

- no rung keeps two live orders (a duplicate must already be being cancelled);
- a grid never has more live orders than its order cap;
- the tie-out (§9.7): grid realised + grid unrealised at the ledger's mark equals paper equity
  minus the starting collateral minus applied funding, within 1E-9 USD.

Money expectations are written out by hand from the ladder's own rung prices and sizes.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from runner_fakes import (
    GRID_BN_SOL,
    GRID_HL_BTC,
    GRID_SOL,
    GridWorld,
    build_world,
    crash_world,
    save_settings,
    sol_grid_config,
)
from sqlalchemy import select

from app.db.models import EventLogRow, FillRow, GridRow, OrderRow
from app.domain.enums import OrderState, Side
from app.grid.config import GridConfig
from app.orders.types import OrderPurpose
from app.strategies.grid.rungs import RungPhase
from app.strategies.grid.status import RunnerMode

D = Decimal


async def start_grid(
    world: GridWorld,
    config: GridConfig,
    *,
    bids: tuple[tuple[str, str], ...] = (("100.000", "5"),),
    asks: tuple[tuple[str, str], ...] = (("100.010", "5"),),
    arm: bool = True,
) -> int:
    grid_id = await world.create_grid(config)
    await world.feed(world.book(bids=bids, asks=asks))
    result = await world.enable(grid_id)
    assert result.ok, result
    if arm:
        world.arm()
    await world.advance(1)
    world.check_invariants()
    return grid_id


def prices(orders: list[Any]) -> list[Decimal]:
    return sorted(o.price for o in orders)


async def step(world: GridWorld, *events: Any, wait: float = 1.0) -> None:
    await world.feed(*events)
    await world.advance(wait)
    world.check_invariants()


# --------------------------------------------------------------------------- static grid


async def run_down_then_up(world: GridWorld) -> int:
    grid_id = await start_grid(world, sol_grid_config())
    runner = world.runner(grid_id)
    ladder = runner.ladder
    assert ladder is not None
    assert [r.price for r in ladder.rungs] == [
        D("96.000"),
        D("97.940"),
        D("99.919"),
        D("101.939"),
        D("104.000"),
    ]
    # Rungs 2, 1, 0 are below the price: three bids, nothing above it.
    assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [
        D("96.000"),
        D("97.940"),
        D("99.919"),
    ]
    # Down: rung 2, then rung 1 fill (nearest first). Each book arrives first (its ask still
    # above our bid), then the print that trades through the rung.
    await step(world, world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
    await step(world, world.trade("t1", price="99.900", size="2", side=Side.SELL))
    await step(world, world.book(bids=[("97.900", "5")], asks=[("97.950", "5")]))
    await step(world, world.trade("t2", price="97.900", size="2", side=Side.SELL))
    fills = [f for f in world.om.owned(grid_id, live_only=False) if f.filled_size > 0]
    assert [o.owner.rung_index for o in sorted(fills, key=lambda o: o.row_id)] == [2, 1]
    # Each filled rung rests its take-profit; rung 0 still bids.
    assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [
        D("98.430"),
        D("100.419"),
    ]
    assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [D("96.000")]
    assert runner.phases()[(0, 2)] == RungPhase.EXITING
    # Up through rung 1's take-profit: a cycle, and rung 1 bids again.
    await step(world, world.book(bids=[("98.440", "5")], asks=[("98.450", "5")]))
    await step(world, world.trade("t3", price="98.450", size="2", side=Side.BUY))
    assert runner.rt.cycles == 1
    assert runner.rt.realized_pnl == (D("98.430") - D("97.940")) * D("1.021")  # 0.50029
    assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [D("96.000"), D("97.940")]
    # Up through rung 2's take-profit.
    await step(world, world.book(bids=[("100.430", "5")], asks=[("100.440", "5")]))
    await step(world, world.trade("t4", price="100.440", size="2", side=Side.BUY))
    assert runner.rt.cycles == 2
    assert runner.rt.realized_pnl == D("0.50029") + (D("100.419") - D("99.919")) * D("1.000")
    assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [
        D("96.000"),
        D("97.940"),
        D("99.919"),
    ]
    assert world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT) == []
    assert runner.open_qty() == 0
    assert world.position(GRID_SOL.venue, GRID_SOL.symbol) == 0
    summary = runner.summary()
    assert (summary.cycles, summary.realised_pnl_usd) == (2, D("1.00029"))
    assert summary.status.value == "running"
    return grid_id


async def test_a_static_grid_through_a_down_then_up_tape(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        await run_down_then_up(world)
        # D-138: the engine controller alone sends the paper_fills alert (one per batch); the
        # runner traded and cycled here, but must not send a second one.
        assert "paper_fills" not in world.alerts.kinds()
    finally:
        await world.close()


async def _fingerprint(world: GridWorld) -> dict[str, Any]:
    async with world.sessionmaker() as session:
        events = (
            await session.execute(
                select(EventLogRow.ts, EventLogRow.source, EventLogRow.message).order_by(
                    EventLogRow.id
                )
            )
        ).all()
        orders = (
            await session.execute(
                select(OrderRow.client_id, OrderRow.price, OrderRow.state).order_by(OrderRow.id)
            )
        ).all()
        fills = (
            await session.execute(
                select(FillRow.fill_id, FillRow.price, FillRow.size, FillRow.ts).order_by(
                    FillRow.id
                )
            )
        ).all()
    return {
        "events": [tuple(row) for row in events],
        "orders": [tuple(row) for row in orders],
        "fills": [tuple(row) for row in fills],
    }


async def test_the_same_tape_twice_gives_the_same_run(tmp_path: Path) -> None:
    results = []
    for run in range(2):
        world = await build_world(tmp_path / f"engine-{run}.db")
        try:
            grid_id = await run_down_then_up(world)
            runner = world.runner(grid_id)
            results.append((await _fingerprint(world), runner.rt.realized_pnl, runner.rt.cycles))
        finally:
            await world.close()
    assert results[0] == results[1]
    assert results[0][0]["fills"]  # it did trade


async def test_the_runner_waits_disarmed_and_trades_once_armed(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config(), arm=False)
        runner = world.runner(grid_id)
        assert runner.mode == RunnerMode.OBSERVE
        assert world.live_orders(grid_id) == []
        assert runner.summary().status.value == "disarmed"
        world.arm()
        await world.advance(1)
        assert runner.mode == RunnerMode.ACTIVE
        assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
        await world.disarm()
        await world.advance(2)
        assert runner.mode == RunnerMode.OBSERVE
        assert world.live_orders(grid_id) == []  # a disarm cancels every grid order
        cancelled = [o for o in world.all_orders(grid_id) if o.state == OrderState.CANCELLED]
        assert len(cancelled) == 3
    finally:
        await world.close()


# --------------------------------------------------------------------------- partial fills, dust


async def test_partial_fills_queue_ahead_and_dust(tmp_path: Path) -> None:
    """A print AT our bid first eats the queue ahead of us (3.0 visible), then fills 0.020; the
    bid leaves the activation band and is cancelled, leaving 0.020 of dust (below the 0.050
    minimum): the rung bids its normal size again, and its next take-profit sells the dust
    too."""
    world = await build_world(tmp_path / "engine.db")
    try:
        config = sol_grid_config(risk={"activation_band_bps": "200"})
        grid_id = await start_grid(
            world, config, bids=(("100.000", "5"), ("99.919", "3")), asks=(("100.010", "5"),)
        )
        runner = world.runner(grid_id)
        # Only rung 2 (99.919) is inside the 2 % band.
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [D("99.919")]
        # The first book after the bid went live sets its queue: 3.0 ahead of it.
        await step(
            world, world.book(bids=[("100.000", "5"), ("99.919", "3")], asks=[("100.010", "5")])
        )
        # Prints AT our price: the first two only use up the 3.0 queued ahead of us.
        await step(world, world.trade("q1", price="99.919", size="2", side=Side.SELL))
        await step(world, world.trade("q2", price="99.919", size="1.02", side=Side.SELL))
        bid = world.live_by_purpose(grid_id, OrderPurpose.BID)[0]
        assert (bid.state, bid.filled_size) == (OrderState.PARTIALLY_FILLED, D("0.020"))
        assert runner.phases()[(0, 2)] == RungPhase.BIDDING  # one order per rung: no exit yet
        # The price leaves: rung 2 drops out of the band and is cancelled after 5 s.
        await step(world, world.book(bids=[("102.400", "5")], asks=[("102.410", "5")]), wait=7)
        assert runner.phases()[(0, 2)] == RungPhase.DUST
        assert runner.summary().dust_size == D("0.020")
        assert world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT) == []
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [D("101.939")]
        # Back down: rung 3 fills on the way, then rung 2 (dust) bids its normal 1.000 again.
        await step(world, world.book(bids=[("101.900", "5")], asks=[("101.950", "5")]))
        await step(world, world.trade("d1", price="101.900", size="2", side=Side.SELL))
        await step(world, world.book(bids=[("99.950", "5")], asks=[("99.960", "5")]))
        dust_bid = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.owner.rung_index == 2
        ]
        assert [o.size for o in dust_bid] == [D("1.000")]
        await step(world, world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await step(world, world.trade("d2", price="99.900", size="2", side=Side.SELL))
        exits = {
            o.owner.rung_index: o for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        }
        assert (exits[2].price, exits[2].size) == (D("100.419"), D("1.020"))  # dust included
        assert (exits[3].price, exits[3].size) == (D("102.449"), D("0.980"))
        # Up through both take-profits.
        await step(world, world.book(bids=[("102.450", "5")], asks=[("102.460", "5")]))
        await step(world, world.trade("u1", price="102.460", size="3", side=Side.BUY))
        assert runner.rt.cycles == 2
        expected = (D("100.419") - D("99.919")) * D("1.020") + (D("102.449") - D("101.939")) * D(
            "0.980"
        )
        assert runner.rt.realized_pnl == expected  # 1.0098
        assert runner.open_qty() == 0
    finally:
        await world.close()


# --------------------------------------------------------------------------- post-only crossings


CROSSING_CASES = {
    # venue spec, config changes, (bids, asks), how the venue ends a crossing post-only bid
    "lighter": (
        GRID_SOL,
        {},
        (("100.000", "5"),),
        (("100.010", "5"),),
        (OrderState.CANCELLED, "canceled-post-only"),
    ),
    "hyperliquid": (
        GRID_HL_BTC,
        {
            "venue": "hyperliquid",
            "symbol": "BTC-PERP",
            "range": {"min_price": "59000", "max_price": "61000"},
        },
        (("60000", "5"),),
        (("60001", "5"),),
        (OrderState.REJECTED, "Post only order would have immediately matched"),
    ),
    "binance": (
        GRID_BN_SOL,
        {"venue": "binance", "symbol": "SOL-PERP"},
        (("100.00", "50"),),
        (("100.01", "50"),),
        (OrderState.REJECTED, "-5022"),
    ),
}


@pytest.mark.parametrize("venue", sorted(CROSSING_CASES))
async def test_a_post_only_crossing_ends_the_venues_way_and_backs_off(
    tmp_path: Path, venue: str
) -> None:
    spec, changes, bids, asks, (state, reason) = CROSSING_CASES[venue]
    world = await build_world(tmp_path / "engine.db", specs=[spec])
    try:
        grid_id = await world.create_grid(sol_grid_config(**changes))
        await world.feed(world.book(bids=bids, asks=asks))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.settle()  # the bids are sent; they activate after the venue's latency
        runner = world.runner(grid_id)
        ladder = runner.ladder
        assert ladder is not None
        ref = runner._ref
        assert ref is not None
        top = max((r for r in ladder.rungs if r.price < ref), key=lambda r: r.price).index
        top_price = ladder.rungs[top].price
        tick = spec.meta().tick_size
        # Before the bids are live, the ask drops below the top rung's bid.
        crossing = (str(top_price - tick), "5")
        await world.feed(
            world.book(
                bids=((str(top_price - 2 * tick), "5"),),
                asks=(crossing,),
                at=world.now + timedelta(milliseconds=10),
            )
        )
        await world.advance(0.5)
        first = [o for o in world.all_orders(grid_id) if o.owner.rung_index == top]
        assert len(first) == 1
        assert first[0].state == state
        assert reason in (first[0].reject_reason or "")
        flags = runner.flags[(0, top)]
        assert flags.reject_streak == 1 and flags.retry_after is not None
        # The book comes back at once, but the rung waits out its backoff (2 s for a bid).
        await world.feed(world.book(bids=bids, asks=asks))
        await world.advance(1)
        assert len([o for o in world.all_orders(grid_id) if o.owner.rung_index == top]) == 1
        await world.advance(2)
        again = [o for o in world.all_orders(grid_id) if o.owner.rung_index == top]
        assert len(again) == 2 and again[-1].live
        world.check_invariants()
        # It rested: the streak is reset.
        await world.advance(1)
        assert (0, top) not in runner.flags or runner.flags[(0, top)].reject_streak == 0
    finally:
        await world.close()


# --------------------------------------------------------------------------- park far exits


def _parked_cfg() -> GridConfig:
    return sol_grid_config(
        range={"min_price": "94", "max_price": "102"},
        ladder={"rungs": 6},
        risk={"max_open_orders": 3, "activation_band_bps": "2000", "park_far_exits_bps": "100"},
    )


async def _fall_through(world: GridWorld, rung_price: str, below: str, trade_id: str) -> None:
    """The book drops to just under a rung (its ask still above the bid), then a print trades
    through it."""
    above = str(D(rung_price) + D("0.003"))
    await step(world, world.book(bids=[(below, "5")], asks=[(above, "5")]))
    await step(world, world.trade(trade_id, price=below, size="2", side=Side.SELL))


async def test_park_and_unpark_far_exits_at_the_order_cap(tmp_path: Path) -> None:
    """Cap 3 (max open orders; Lighter Standard's own cap is 30, below). A take-profit more
    than 1 % above the price gives its slot to a rung near the market, one park at a time, and
    rests again at its price when the price comes back."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(
            world, _parked_cfg(), bids=(("101.000", "5"),), asks=(("101.010", "5"),)
        )
        runner = world.runner(grid_id)
        assert runner.ladder is not None and runner.ladder.rest_cap == 3
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [
            D("97.121"),
            D("98.721"),
            D("100.347"),
        ]
        await _fall_through(world, "100.347", "100.300", "p1")
        # Rung 4's take-profit (100.849) is within 1 % of the price: nothing parks.
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("100.849")]
        assert runner.summary().parked_exits == 0
        park_events: list[int] = []

        def parks_in_progress() -> int:
            return sum(
                1
                for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
                if o.cancel_reason is not None and o.cancel_reason.value == "park"
            )

        await _fall_through(world, "98.721", "98.700", "p2")
        park_events.append(parks_in_progress())
        # 100.849 is more than 1 % above 98.7: rung 4 parks, and rung 1 gets the slot.
        assert runner.phases()[(0, 4)] == RungPhase.PARKED
        assert runner.flags[(0, 4)].parked
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("99.215")]
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [
            D("95.548"),
            D("97.121"),
        ]
        await _fall_through(world, "97.121", "97.100", "p3")
        park_events.append(parks_in_progress())
        assert runner.phases()[(0, 3)] == RungPhase.PARKED  # 99.215 is > 1 % above 97.1
        assert runner.summary().parked_exits == 2
        assert all(n <= 1 for n in park_events)  # never two parks at once
        assert len(world.live_orders(grid_id)) <= 3
        # The price comes back: rung 2's take-profit fills on the way, and the parked exits
        # rest again at their own prices once they are within 1 % and a slot is free.
        await step(world, world.book(bids=[("97.650", "5")], asks=[("97.660", "5")]))
        await step(world, world.trade("p4", price="97.660", size="2", side=Side.BUY))
        assert runner.rt.cycles == 1
        # Back at 99.9 both parked exits are within 1 %: their slots are reserved first, so the
        # bids farthest down leave the plan (cancelled after the 5 s grace) and the exits rest
        # again: rung 4 at its own 100.849, rung 3 at 99.910 (its 99.215 is now below the best
        # bid; the post-only floor sells higher, never lower).
        await step(world, world.book(bids=[("99.900", "5")], asks=[("99.910", "5")]), wait=7)
        exits = {
            o.owner.rung_index: o.price
            for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        }
        assert exits == {3: D("99.910"), 4: D("100.849")}
        assert runner.summary().parked_exits == 0
        assert not runner.flags.get((0, 4)) or not runner.flags[(0, 4)].parked
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [D("97.121")]
        world.check_invariants()
    finally:
        await world.close()


async def test_lighter_standard_caps_resting_orders_at_30(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        config = sol_grid_config(
            range={"min_price": "90", "max_price": "110"},
            ladder={"rungs": 80},
            total_usd="5000",
            risk={"activation_band_bps": "2000"},
        )
        grid_id = await start_grid(world, config)
        runner = world.runner(grid_id)
        assert runner.ladder is not None and runner.ladder.rest_cap == 30
        await world.advance(65, step=1.0)  # the 30-a-minute engine share: the rest wait
        live = world.live_orders(grid_id)
        assert len(live) == 30
        world.check_invariants()
    finally:
        await world.close()


# --------------------------------------------------------------------------- stop loss


async def _fill_three_rungs(world: GridWorld, grid_id: int) -> None:
    """Down through rungs 2, 1 and 0 of the 96-104 ladder: 3.062 SOL held, three exits."""
    await step(world, world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
    await step(world, world.trade("f1", price="99.900", size="2", side=Side.SELL))
    await step(world, world.book(bids=[("97.900", "5")], asks=[("97.950", "5")]))
    await step(world, world.trade("f2", price="97.900", size="2", side=Side.SELL))
    await step(world, world.book(bids=[("95.950", "5")], asks=[("96.010", "5")]))
    await step(world, world.trade("f3", price="95.950", size="2", side=Side.SELL))
    assert world.runner(grid_id).open_qty() == D("3.062")


async def test_a_stop_loss_sells_into_a_thin_book_without_reusing_liquidity(
    tmp_path: Path,
) -> None:
    """The stop (1 % below the lowest rung: 95.04) fires; the take-profits are cancelled; the
    reduce-only IOCs sell into 1.5 + 0.5 of bids. Identical snapshots keep arriving: the
    paper venue remembers what the first IOC took, so the next attempts sell nothing (never
    more than a level offered); once the book shows new bids, the exit sells the rest."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config(risk={"stop_loss_bps": "100"}))
        runner = world.runner(grid_id)
        await _fill_three_rungs(world, grid_id)
        thin = {"bids": [("95.000", "1.5"), ("94.900", "0.5")], "asks": [("95.010", "5")]}
        await world.feed(world.book(**thin))
        await world.advance(0.25)  # book ticks run at most every 0.25 s
        assert runner.rt.stop_state == "exiting"
        assert runner.mode == RunnerMode.STOP_EXIT
        for _ in range(8):  # identical snapshots, once a second: nothing more to sell
            await world.feed(world.book(**thin))
            await world.advance(1)
            world.check_invariants()
        assert runner.open_qty() == D("1.062")  # 2.0 sold, the two levels' whole size
        # The book refreshes: the levels we sold into are gone, new bids show up below.
        fresh = {"bids": [("94.950", "2.0")], "asks": [("95.010", "5")]}
        for _ in range(3):
            await world.feed(world.book(**fresh))
            await world.advance(1)
            world.check_invariants()
        exits = [o for o in world.all_orders(grid_id) if o.owner.purpose == OrderPurpose.STOP_EXIT]
        assert len(exits) >= 3  # the first sells 2.0, then some sell nothing, then the rest
        assert all(o.reduce_only and o.time_in_force.value == "ioc" for o in exits)
        async with world.sessionmaker() as session:
            sold = (
                await session.execute(
                    select(FillRow.price, FillRow.size, FillRow.ts)
                    .where(FillRow.purpose == "stop_exit")
                    .order_by(FillRow.id)
                )
            ).all()
        at_95 = [row for row in sold if row.price == D("95.000")]
        first_window = [row for row in at_95 if row.ts - at_95[0].ts < timedelta(seconds=10)]
        assert sum((row.size for row in first_window), D(0)) <= D("1.5")
        assert sum((row.size for row in sold), D(0)) == D("3.062")
        # Done: one transaction switched the grid off with stop_loss_hit.
        assert runner.mode == RunnerMode.STOPPED
        assert runner.rt.stop_state == "hit"
        assert not runner.record.enabled
        assert runner.open_qty() == 0
        assert world.position(GRID_SOL.venue, GRID_SOL.symbol) == 0
        cost = D("99.919") * D("1.000") + D("97.940") * D("1.021") + D("96.000") * D("1.041")
        proceeds = sum((row.price * row.size for row in sold), D(0))
        assert runner.rt.realized_pnl == proceeds - cost
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        assert "grid_stop_loss" in world.alerts.kinds()
        async with world.sessionmaker() as session:
            stored = await session.get(GridRow, grid_id)
            assert stored is not None
            assert (stored.enabled, stored.status) == (False, "stop_loss_hit")
    finally:
        await world.close()


async def test_a_stop_while_disarmed_cancels_then_sells_on_arm_and_resumes_after_a_kill(
    tmp_path: Path,
) -> None:
    """After a restart the engine is DISARMED and the grid's orders keep resting (OBSERVE). The
    price falls below the stop: the bids and take-profits are cancelled and the decision is
    stored; the price recovers; arming resumes the exit (whatever the price did) and places no
    bid. A kill switch in the middle of the exit stops it; arming again finishes it."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await start_grid(world, sol_grid_config(risk={"stop_loss_bps": "100"}))
    await _fill_three_rungs(world, grid_id)
    assert len(world.live_orders(grid_id)) == 3  # three exits (the bids filled)
    crash_at = world.now
    await crash_world(world)

    world = await build_world(db, create=False, start=crash_at + timedelta(seconds=5))
    try:
        runner = world.runner(grid_id)
        assert runner.mode == RunnerMode.OBSERVE  # every start is DISARMED
        await world.advance(2)
        assert len(world.live_orders(grid_id)) == 3  # boot leaves orders resting
        assert runner.open_qty() == D("3.062")
        thin = {"bids": [("95.000", "1.5"), ("94.900", "0.5")], "asks": [("95.010", "5")]}
        await world.feed(world.book(**thin))
        await world.advance(2)
        assert runner.rt.stop_state == "exiting"
        assert runner.mode == RunnerMode.OBSERVE  # nothing is sold while disarmed
        assert world.live_orders(grid_id) == []  # its exits were cancelled
        stop_alerts = [a for a in world.alerts.alerts if a.kind == "grid_stop_loss"]
        assert stop_alerts and "DISARMED" in stop_alerts[-1].detail
        # The price recovers above the stop, then the engine is armed: the exit resumes.
        recovered = {"bids": [("99.000", "1.5"), ("98.900", "0.5")], "asks": [("99.010", "5")]}
        await world.feed(world.book(**recovered))
        await world.advance(2)
        world.arm()
        assert runner.mode == RunnerMode.STOP_EXIT
        await world.advance(1)
        assert runner.open_qty() == D("1.062")  # 2.0 sold into the two levels
        # Kill switch mid-exit: everything stops placing at once.
        world.kill()
        assert runner.mode == RunnerMode.OBSERVE
        await world.feed(world.book(**recovered))
        await world.advance(12)
        assert runner.open_qty() == D("1.062")
        world.engine.kill = False
        world.arm()
        assert runner.mode == RunnerMode.STOP_EXIT  # the exit resumes on arm
        # New bids at 99.000 (the level grew by 2.0): the exit sells the rest into them.
        refreshed = {"bids": [("99.000", "3.5"), ("98.900", "0.5")], "asks": [("99.010", "5")]}
        for _ in range(3):
            await world.feed(world.book(**refreshed))
            await world.advance(1)
        assert runner.open_qty() == 0
        assert runner.mode == RunnerMode.STOPPED
        assert runner.rt.stop_state == "hit"
        # No bid was ever placed after the stop fired.
        bids_after = [
            o
            for o in world.all_orders(grid_id)
            if o.owner.purpose == OrderPurpose.BID and o.created_at > crash_at
        ]
        assert bids_after == []
        world.check_invariants()
    finally:
        await world.close()


# --------------------------------------------------------------------------- a stop in ERROR
# Phase 4 review: a stop loss that fired while the grid was in ERROR cancelled its bids AND
# take-profits and promised a sale on arm that nothing could ever start (ERROR had no way to
# STOP_EXIT). The stop now sells from ERROR at once when the engine can trade, and on the next
# arm when it cannot; its alert says which of the two it is (D-114, §9.2).

STOP_100 = {"stop_loss_bps": "100"}  # lowest rung 96: the stop is 95.04
CRASH = {"bids": [("94.000", "5")], "asks": [("94.010", "5")]}  # mid 94.005, below the stop


async def _hold_rung_2(world: GridWorld, grid_id: int) -> None:
    """Rung 2 (99.919) fills: 1 SOL held, its take-profit rests."""
    await step(world, world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
    await step(world, world.trade("h1", price="99.900", size="2", side=Side.SELL))
    assert world.runner(grid_id).open_qty() == D("1.000")
    assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("100.419")]


async def _tick_raises_once(world: GridWorld, grid_id: int, method: str) -> None:
    """One tick raises inside ``method`` (an internal error): the runner enters ERROR."""
    runner = world.runner(grid_id)
    original = getattr(runner, method)
    calls = {"n": 0}

    def boom(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("an internal error")
        return original(*args, **kwargs)

    setattr(runner, method, boom)
    try:
        await world.feed(world.book(bids=[("99.901", "5")], asks=[("99.930", "5")]))
        await world.advance(1)
    finally:
        setattr(runner, method, original)
    assert calls["n"] >= 1
    assert runner.mode == RunnerMode.ERROR
    assert runner.rt.error == "Internal error in the grid runner (RuntimeError)."


def _stop_alerts(world: GridWorld) -> list[str]:
    return [a.detail for a in world.alerts.alerts if a.kind == "grid_stop_loss"]


def _stop_exits(world: GridWorld, grid_id: int) -> list[Any]:
    return [o for o in world.all_orders(grid_id) if o.owner.purpose == OrderPurpose.STOP_EXIT]


async def _assert_sold_and_stopped(world: GridWorld, grid_id: int) -> None:
    runner = world.runner(grid_id)
    exits = _stop_exits(world, grid_id)
    assert exits, "the stop exit placed no order"
    assert all(o.reduce_only and o.time_in_force.value == "ioc" for o in exits)
    assert runner.open_qty() == 0
    assert world.position(GRID_SOL.venue, GRID_SOL.symbol) == 0
    assert runner.mode == RunnerMode.STOPPED
    assert runner.rt.stop_state == "hit"
    assert runner.summary().status.value == "stop_loss_hit"
    async with world.sessionmaker() as session:
        stored = await session.get(GridRow, grid_id)
        assert stored is not None
        assert (stored.enabled, stored.status) == (False, "stop_loss_hit")


async def test_a_stop_that_fires_in_error_while_armed_sells_at_once(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config(risk=STOP_100))
        runner = world.runner(grid_id)
        await _hold_rung_2(world, grid_id)
        await _tick_raises_once(world, grid_id, "_plan_and_act")
        # ERROR keeps the take-profit and cancels the bids.
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("100.419")]
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        world.alerts.alerts.clear()
        await world.feed(world.book(**CRASH))
        await world.advance(0.25)
        # Armed: the exit starts at once, from ERROR (D-114).
        assert runner.rt.stop_state == "exiting"
        assert runner.mode in (RunnerMode.STOP_EXIT, RunnerMode.STOPPED)
        await world.advance(3)
        await _assert_sold_and_stopped(world, grid_id)
        fired = _stop_alerts(world)[0]
        assert "being sold" in fired
        assert "when you arm" not in fired
        world.check_invariants()
    finally:
        await world.close()


async def test_a_stop_after_an_arm_check_failure_sells_without_a_new_arm(
    tmp_path: Path,
) -> None:
    """The arm check fails at arm (the market's rules cannot be read for a moment): ERROR,
    holding 1 SOL with no exit (the disarm cancelled it). The stop then fires while the engine
    is armed: the inventory is sold, no second arm needed."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config(risk=STOP_100))
        runner = world.runner(grid_id)
        await _hold_rung_2(world, grid_id)
        await world.disarm()
        await world.advance(2)
        assert world.live_orders(grid_id) == []
        original = world.market.market_meta

        def refuse(venue: Any, symbol: str) -> Any:
            raise RuntimeError("The market's rules are not loaded yet.")

        world.market.market_meta = refuse  # type: ignore[method-assign]
        try:
            result = world.arm()[grid_id]
        finally:
            world.market.market_meta = original  # type: ignore[method-assign]
        assert not result.ok
        assert runner.mode == RunnerMode.ERROR
        world.alerts.alerts.clear()
        await world.feed(world.book(**CRASH))
        await world.advance(3)
        await _assert_sold_and_stopped(world, grid_id)
        assert "being sold" in _stop_alerts(world)[0]
    finally:
        await world.close()


async def test_a_stop_in_error_while_disarmed_waits_for_the_arm_then_sells(
    tmp_path: Path,
) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config(risk=STOP_100))
        runner = world.runner(grid_id)
        await _hold_rung_2(world, grid_id)
        await world.disarm()
        await world.advance(2)
        assert runner.mode == RunnerMode.OBSERVE
        # A tick raises while disarmed: OBSERVE -> ERROR.
        await _tick_raises_once(world, grid_id, "_cancel_duplicates_and_orphans")
        world.alerts.alerts.clear()
        await world.feed(world.book(**CRASH))
        await world.advance(30)
        # Disarmed: nothing is sold, nothing is placed; the decision is stored.
        assert runner.rt.stop_state == "exiting"
        assert runner.mode == RunnerMode.ERROR
        assert _stop_exits(world, grid_id) == []
        assert runner.open_qty() == D("1.000")
        (fired,) = _stop_alerts(world)
        assert "while the grid is in ERROR" in fired
        assert "the inventory is sold when you arm" in fired
        # The status keeps the error, and says the exit is pending.
        summary = runner.summary()
        assert summary.status.value == "error"
        assert summary.status_reason is not None and "stop loss fired" in summary.status_reason
        # Arming resumes the exit (no arm check: it only sells).
        result = world.arm()[grid_id]
        assert result.ok and result.mode == RunnerMode.STOP_EXIT
        await world.advance(3)
        await _assert_sold_and_stopped(world, grid_id)
    finally:
        await world.close()


async def test_a_disarm_during_an_exit_started_in_error_resumes_on_arm(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config(risk=STOP_100))
        runner = world.runner(grid_id)
        await _hold_rung_2(world, grid_id)
        await _tick_raises_once(world, grid_id, "_plan_and_act")
        # No bids in the book: the stop fires on the print, the exit cannot sell yet.
        await world.feed(world.book(bids=[], asks=[("94.010", "5")]))
        await world.feed(world.trade("c1", price="94.000", size="0.1", side=Side.SELL))
        await world.advance(1)
        assert runner.mode == RunnerMode.STOP_EXIT
        assert runner.open_qty() == D("1.000")
        await world.disarm()
        assert runner.mode == RunnerMode.OBSERVE
        await world.feed(world.book(**CRASH))
        await world.advance(10)
        assert runner.open_qty() == D("1.000")  # disarmed: nothing sold
        assert _stop_exits(world, grid_id) == []
        world.arm()
        assert runner.mode == RunnerMode.STOP_EXIT
        await world.advance(3)
        await _assert_sold_and_stopped(world, grid_id)
    finally:
        await world.close()


async def test_a_stop_in_observe_while_the_engine_can_trade_sells_at_once(
    tmp_path: Path,
) -> None:
    """OBSERVE with an armed engine is the instant an arm activates the grids. A stop that
    fires then (or is pending then) sells at once: its alert never promises a sale on an arm
    that has already happened."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config(risk=STOP_100))
        runner = world.runner(grid_id)
        await _hold_rung_2(world, grid_id)
        assert runner.set_mode({RunnerMode.ACTIVE}, RunnerMode.OBSERVE, reason="test")
        assert world.engine.armed
        world.alerts.alerts.clear()
        await world.feed(world.book(**CRASH))
        await world.advance(3)
        await _assert_sold_and_stopped(world, grid_id)
        fired = _stop_alerts(world)[0]
        assert "being sold" in fired and "when you arm" not in fired
    finally:
        await world.close()


# --------------------------------------------------------------------------- slots and caps
# Phase 4 review (D-139): an exit slot and a dollar of exposure are each counted once, and a
# lowered order cap is honoured by the exits already resting.


def _hold_take_profits(world: GridWorld) -> asyncio.Event:
    """From now on every take-profit place waits (as at a busy rate gate) until released."""
    real_place = world.om.place
    release = asyncio.Event()

    async def slow_place(intent: Any) -> Any:
        if intent.owner.purpose == OrderPurpose.TAKE_PROFIT and not release.is_set():
            await release.wait()
        return await real_place(intent)

    world.om.place = slow_place  # type: ignore[method-assign]
    return release


def _cancelled(world: GridWorld, grid_id: int, reason: str) -> list[Any]:
    return [
        o
        for o in world.all_orders(grid_id)
        if o.cancel_reason is not None and o.cancel_reason.value == reason
    ]


async def test_a_take_profit_waiting_at_the_rate_gate_takes_one_slot_once(
    tmp_path: Path,
) -> None:
    """Cap 3, park far exits on (10 bps). Rung 2 fills and its take-profit waits at the gate:
    one exit slot, so both other bids keep theirs (no drop). Later rung 1 fills the same way
    while rung 2's exit rests: still one slot each, so the far exit is not parked for a bid
    that is not waiting."""
    world = await build_world(tmp_path / "engine.db", park_bps=D("10"))
    try:
        config = sol_grid_config(risk={"max_open_orders": 3})
        grid_id = await start_grid(
            world, config, bids=(("100.000", "50"),), asks=(("100.010", "50"),)
        )
        runner = world.runner(grid_id)
        release = _hold_take_profits(world)
        await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await world.feed(world.trade("s1", price="99.900", size="5", side=Side.SELL))
        await world.advance(1)
        assert any(a.kind == "take_profit" for a in runner.actions.values())
        plan = runner._last_plan
        assert plan is not None and plan.rungs == frozenset({0, 1})
        assert plan.stopped_by is None
        await world.advance(8)  # longer than keep_grace_s
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [
            D("96.000"),
            D("97.940"),
        ]
        assert _cancelled(world, grid_id, "drop") == []
        release.set()
        await world.advance(2)
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("100.419")]
        assert len(world.live_orders(grid_id)) == 3
        world.check_invariants()

        release = _hold_take_profits(world)
        await world.feed(world.book(bids=[("97.900", "50")], asks=[("97.950", "50")]))
        await world.feed(world.trade("s2", price="97.900", size="1.021", side=Side.SELL))
        await world.advance(8)
        # Rung 1's exit waits at the gate; rung 2's far exit (100.419 >= 97.925 x 1.001) rests.
        assert any(a.kind == "take_profit" for a in runner.actions.values())
        assert _cancelled(world, grid_id, "park") == []
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("100.419")]
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [D("96.000")]
        release.set()
        await world.advance(2)
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [
            D("98.430"),
            D("100.419"),
        ]
        assert _cancelled(world, grid_id, "drop") == []
        world.check_invariants()
    finally:
        await world.close()


async def test_a_partly_filled_bid_next_to_the_position_cap_keeps_every_bid(
    tmp_path: Path,
) -> None:
    """Max position $300; the three bids add up to $299.85. Half of rung 2's bid fills: held
    cost plus every bid's remaining notional is still $299.85, so no bid is dropped and the
    status is not max_position."""
    world = await build_world(tmp_path / "engine.db")
    try:
        config = sol_grid_config(risk={"max_position_usd": "300"})
        grid_id = await start_grid(
            world, config, bids=(("100.000", "50"),), asks=(("100.010", "50"),)
        )
        runner = world.runner(grid_id)
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert sum((o.price * o.size for o in bids), D(0)) == D("299.85174")
        await world.feed(world.book(bids=[("99.910", "50")], asks=[("99.930", "50")]))
        await world.feed(world.trade("p1", price="99.900", size="0.500", side=Side.SELL))
        await world.advance(1)
        assert runner.open_qty() == D("0.500")
        plan = runner._last_plan
        assert plan is not None and plan.rungs == frozenset({0, 1, 2})
        assert not plan.position_capped
        await world.advance(10)
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.BID)) == [
            D("96.000"),
            D("97.940"),
            D("99.919"),
        ]
        assert _cancelled(world, grid_id, "drop") == []
        assert runner.summary().status.value == "running"
        world.check_invariants()
    finally:
        await world.close()


async def test_lowering_max_open_orders_parks_the_far_exits_until_the_grid_fits(
    tmp_path: Path,
) -> None:
    """Three take-profits rest; the operator saves Max open orders 1. The farthest exits are
    parked, one at a time, until one order rests; when the nearest exit fills, the next
    nearest rests again (its slot is free)."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(
            world, sol_grid_config(), bids=(("100.000", "50"),), asks=(("100.010", "50"),)
        )
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("96.500", "50")], asks=[("96.510", "50")]))
        await world.feed(world.trade("d1", price="95.990", size="20", side=Side.SELL))
        await world.advance(3)
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [
            D("96.510"),
            D("98.430"),
            D("100.419"),
        ]
        await save_settings(world, grid_id, sol_grid_config(risk={"max_open_orders": 1}))
        await world.advance(10)
        assert runner.ladder is not None and runner.ladder.rest_cap == 1
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("96.510")]
        assert len(world.live_orders(grid_id)) == 1
        assert runner.summary().parked_exits == 2
        assert sorted(o.price for o in _cancelled(world, grid_id, "park")) == [
            D("98.430"),
            D("100.419"),
        ]
        assert runner.open_qty() == D("3.062")  # nothing sold: parked exits keep their lots
        world.check_invariants()
        # The nearest exit fills: its slot goes to the next nearest parked exit.
        await world.feed(world.book(bids=[("96.490", "50")], asks=[("96.520", "50")]))
        await world.feed(world.trade("u1", price="96.520", size="5", side=Side.BUY))
        await world.advance(3)
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("98.430")]
        assert len(world.live_orders(grid_id)) == 1
        assert runner.summary().parked_exits == 1
        world.check_invariants()
    finally:
        await world.close()


# --------------------------------------------------------------------------- review, round 2


async def test_a_stop_while_disarmed_says_what_is_held_and_what_selling_waits_for(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2: a stop that fires while DISARMED cancels the grid's orders but
    cannot sell (D-114). The status said "the inventory is being sold" while the grid held
    everything with no order at all; the alert detail carried a literal "[PAPER] " (the alert
    service already prefixes every line with the mode, so it doubled, and would call a live
    stop PAPER)."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await start_grid(world, sol_grid_config(risk={"stop_loss_bps": "100"}))
    await _fill_three_rungs(world, grid_id)
    crash_at = world.now
    await crash_world(world)
    world = await build_world(db, create=False, start=crash_at + timedelta(seconds=5))
    try:
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("95.000", "1.5")], asks=[("95.010", "5")]))
        await world.advance(2)
        assert runner.rt.stop_state == "exiting" and runner.mode == RunnerMode.OBSERVE
        assert world.live_orders(grid_id) == []
        assert runner.status.value == "stop_loss_hit"
        assert runner.status_reason == (
            "The stop loss fired while the engine is DISARMED: 3.062 SOL is held with no "
            "orders and is sold at market as soon as you arm."
        )
        (fired,) = [a for a in world.alerts.alerts if a.kind == "grid_stop_loss"]
        assert fired.detail == (
            f"Grid {grid_id}: price 95.005 is at or below the stop 95.04 while the engine is "
            "DISARMED. Its bids and take-profits were cancelled; 3.062 SOL are held with no "
            "orders; the inventory is sold when you arm."
        )
        for alert in world.alerts.alerts:
            for text in (alert.title, alert.detail):
                assert not text.startswith(("[PAPER]", "[LIVE]")), text
                assert "[PAPER]" not in text and "[LIVE]" not in text, text
        world.arm()
        assert runner.mode == RunnerMode.STOP_EXIT
        runner._update_status()
        assert runner.status_reason is not None
        assert runner.status_reason.endswith("is being sold.")
    finally:
        await world.close()


async def test_an_error_says_it_keeps_its_take_profits(tmp_path: Path) -> None:
    """Phase 4 review, round 2: ERROR cancels the bids but keeps the take-profits (they can
    still fill) and the stop is still checked; the alert said the grid "stopped"."""
    from app.grid.status import GRID_STATUS_MEANINGS, GridStatus
    from app.strategies.grid.status import ERROR_FALLBACK, StatusInputs, derive_status

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config())
        await step(world, world.book(bids=[("99.900", "5")], asks=[("99.930", "5")]))
        await step(world, world.trade("t1", price="99.900", size="2", side=Side.SELL))
        runner = world.runner(grid_id)
        runner._enter_error("An error for the test.")
        await world.advance(2)
        (alert,) = [a for a in world.alerts.alerts if a.kind == "grid_error"]
        assert alert.title == (
            f"Grid {grid_id} SOL-PERP hit an error: bids cancelled, take-profits kept"
        )
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [D("100.419")]
        meaning = GRID_STATUS_MEANINGS[GridStatus.ERROR]
        assert "take-profits keep resting" in meaning and "Stopped" not in meaning
        status, reason = derive_status(
            StatusInputs(
                enabled=True,
                mode=RunnerMode.ERROR,
                armed=True,
                error=None,
                stop_state="none",
                blocking_mismatch=None,
                market_live=True,
                rate_waiting_s=None,
                live_orders=1,
                disarm_cancelling=False,
                position_capped=False,
                in_range=True,
            )
        )
        assert (status, reason) == (GridStatus.ERROR, ERROR_FALLBACK)
        assert "take-profits kept" in ERROR_FALLBACK
    finally:
        await world.close()


async def test_no_far_exit_is_parked_when_the_position_cap_stops_the_next_bid(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2: with the order cap AND the position cap binding, the walk said
    "order cap" first, so a far take-profit was parked to free a slot; the next rung was then
    stopped by the position cap and no bid used the slot: an exit off the book for nothing."""
    world = await build_world(tmp_path / "engine.db")
    try:
        config = sol_grid_config(
            risk={"max_open_orders": 2, "max_position_usd": "250", "park_far_exits_bps": "100"}
        )
        grid_id = await start_grid(world, config)
        runner = world.runner(grid_id)
        await step(world, world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await step(world, world.trade("t1", price="99.900", size="2", side=Side.SELL))
        await step(world, world.book(bids=[("97.900", "50")], asks=[("97.930", "50")]))
        await step(world, world.trade("t2", price="97.900", size="2", side=Side.SELL), wait=10)
        assert runner.held_cost() == D("99.919") + D("1.021") * D("97.940")
        assert RungPhase.PARKED not in runner.phases().values()
        assert prices(world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)) == [
            D("98.430"),
            D("100.419"),
        ]
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        assert runner._last_plan is not None and runner._last_plan.stopped_by == "position_cap"
        summary = runner.summary()
        assert (summary.status.value, summary.parked_exits) == ("max_position", 0)
    finally:
        await world.close()


def enforce_real_risk(world: GridWorld) -> list[str]:
    """The world's permissive risk replaced by the REAL risk engine (``app.engine.risk``),
    synced with the world's engine switches. Returns the list its refusals are written to."""
    from app.domain.enums import TradingMode
    from app.engine.risk import RiskEngine
    from app.engine.state import ArmState, EngineState

    state = EngineState.create(TradingMode.PAPER, world.now)
    state.lease_held = True
    risk = RiskEngine(
        settings=world.settings, state=state, market=world.market, lease_held=lambda: True
    )
    risk.bind(world.om, world.supervisor)
    refusals: list[str] = []

    def sync() -> None:
        state.armed = world.engine.armed and not world.engine.kill
        state.arm_state = ArmState.ARMED if state.armed else ArmState.DISARMED

    def check_place(intent: Any) -> Any:
        sync()
        return risk.check_place(intent)

    def reserve(intent: Any) -> Any:
        sync()
        verdict = risk.reserve(intent)
        if not verdict.ok:
            refusals.extend(verdict.reasons)
        return verdict

    world.risk.check_place = check_place  # type: ignore[method-assign]
    world.risk.reserve = reserve  # type: ignore[method-assign]
    world.risk.release = risk.release  # type: ignore[method-assign]
    return refusals


def bid_exposure(world: GridWorld, grid_id: int) -> Decimal:
    runner = world.runner(grid_id)
    total = runner.held_cost() + runner.unsettled_buy_cost()
    for order in world.live_by_purpose(grid_id, OrderPurpose.BID):
        assert order.price is not None
        total += order.price * order.remaining
    return total


async def test_a_bid_displaced_by_the_position_cap_never_meets_a_risk_refusal(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2: when the position cap displaced a resting bid, the new bid was
    placed in the same tick, while the displaced one still rested: risk check 14 refused it
    (with a permissive check the cap was briefly exceeded). With the real risk engine: no
    refusal, and the grid's bid exposure never passes its cap."""
    world = await build_world(tmp_path / "engine.db")
    refusals = enforce_real_risk(world)
    try:
        grid_id = await start_grid(world, sol_grid_config(risk={"max_position_usd": "350"}))
        assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
        await world.feed(world.book(bids=[("102.400", "50")], asks=[("102.410", "50")]))
        for _ in range(30):
            await world.advance(0.2)
            assert bid_exposure(world, grid_id) <= D("350")
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert prices(bids) == [D("97.940"), D("99.919"), D("101.939")]
        assert refusals == []
        runner = world.runner(grid_id)
        assert all(flags.reject_streak == 0 for flags in runner.flags.values())
        world.check_invariants()
    finally:
        await world.close()


async def test_the_duplicate_rule_keeps_the_order_the_venue_has_seen(tmp_path: Path) -> None:
    """Phase 4 review, round 2: after a restart a rung can have a never-sent "ghost" pending
    record (an insert whose commit landed but reported an error) next to its real resting bid.
    The rule kept the lowest row id, the ghost, and cancelled the real bid."""
    from app.orders.types import CancelReason

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config())
        runner = world.runner(grid_id)
        (real,) = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.owner.rung_index == 2
        ]
        assert real.state == OrderState.RESTING and real.venue_order_id is not None
        ghost = real.replace(
            row_id=0,
            client_id="ghost",
            state=OrderState.PENDING,
            venue_order_id=None,
            acked_at=None,
            cancel_requested_at=None,
        )
        runner.orders[ghost.row_id] = ghost
        cancelled: list[tuple[str, CancelReason]] = []

        def spy(order: Any, reason: CancelReason, detail: str = "") -> None:
            cancelled.append((order.client_id, reason))

        runner._cancel = spy  # type: ignore[method-assign]
        runner._cancel_duplicates_and_orphans()
        assert cancelled == [("ghost", CancelReason.DUPLICATE)]
        (alert,) = [a for a in world.alerts.alerts if a.kind == "order_duplicate"]
        assert f"kept {real.client_id}" in alert.detail
        assert "(1 seen by the venue)" in alert.detail
    finally:
        await world.close()


async def test_an_open_fills_missing_is_resolved_once_nothing_is_unsettled(
    tmp_path: Path,
) -> None:
    """A ``fills_missing`` mismatch of the grid that this runner did not report itself (one
    reported before a restart, which the order manager reloads, or one a reconciliation run put
    back in memory while its resolve was being stored) is resolved as soon as nothing of the
    grid is unsettled. Only the runner's own report used to be resolved: such a mismatch stayed
    open for ever, pausing every bid."""
    from app.orders.reconcile import Mismatch

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await start_grid(world, sol_grid_config())
        runner = world.runner(grid_id)
        assert not runner.has_unsettled()
        world.om.report_mismatch(
            Mismatch(
                kind="fills_missing",
                severity="error",
                key=f"fills_missing:{grid_id}",
                symbol="SOL-PERP",
                client_id=None,
                venue_order_id=None,
                grid_ids=(grid_id,),
                message="left from before a restart",
                detail={"grid_id": grid_id},
            ),
            venue=GRID_SOL.venue,
            account="main",
        )
        assert world.supervisor.blocking_mismatch(grid_id) == "fills_missing"
        await world.advance(2)
        assert world.supervisor.blocking_mismatch(grid_id) is None
        assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
    finally:
        await world.close()
