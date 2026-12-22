"""Venue-specific behaviour the runner must respect (Phase 4 contract §9.5, §9.7, §13 item 3):
Hyperliquid's 5 s book with prints in between, Binance funding applied at a funding time
(sized AT that time), Hyperliquid and Lighter funding as estimates only (D-107)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from paper_fakes import trade_event
from runner_fakes import GRID_BN_SOL, GRID_HL_BTC, GRID_SOL, build_world, sol_grid_config
from sqlalchemy import select

from app.core.precision import signed_amount
from app.db.models import GridFundingRow
from app.domain.enums import Side
from app.orders.types import OrderPurpose

D = Decimal


def bid_prices(world, grid_id: int) -> list[Decimal]:  # type: ignore[no-untyped-def]
    return sorted(o.price for o in world.live_by_purpose(grid_id, OrderPurpose.BID))


async def test_hyperliquid_prints_between_snapshots_keep_bids_off_a_stale_book(
    tmp_path: Path,
) -> None:
    """Hyperliquid's book is a snapshot about every 5 s. Taker buys at 59600 since the last
    snapshot prove asks there: a new bid at 59991 (rung 2) would cross, so it waits for the
    next snapshot; rungs below the print still bid."""
    world = await build_world(tmp_path / "engine.db", specs=[GRID_HL_BTC])
    try:
        config = sol_grid_config(
            venue="hyperliquid",
            symbol="BTC-PERP",
            range={"min_price": "59000", "max_price": "61000"},
        )
        grid_id = await world.create_grid(config)
        await world.feed(world.book(bids=[("60000", "1")], asks=[("60001", "1")]))
        assert (await world.enable(grid_id)).ok
        for n in range(3):  # prints between snapshots: someone bought at 59600
            await world.feed(
                world.trade(
                    f"hb{n}",
                    price="59600",
                    size="0.01",
                    side=Side.BUY,
                    at=world.now + timedelta(milliseconds=200),
                )
            )
        world.arm()
        await world.advance(1)
        assert bid_prices(world, grid_id) == [D("59000"), D("59493")]
        # The next snapshot shows the ask back at 60001: rung 2 bids.
        await world.feed(world.book(bids=[("60000", "1")], asks=[("60001", "1")]))
        await world.advance(1)
        assert bid_prices(world, grid_id) == [D("59000"), D("59493"), D("59991")]
        world.check_invariants()
    finally:
        await world.close()


async def _hold_rung_two(world, grid_id: int, *, bids: str, asks: str, below: str) -> None:  # type: ignore[no-untyped-def]
    await world.feed(world.book(bids=[(bids, "50")], asks=[(asks, "50")]))
    await world.feed(world.trade("f1", price=below, size="5", side=Side.SELL))
    await world.advance(1)


async def test_binance_funding_is_applied_and_sized_at_the_funding_time(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db", specs=[GRID_BN_SOL])
    try:
        config = sol_grid_config(venue="binance", symbol="SOL-PERP")
        grid_id = await world.create_grid(config)
        await world.feed(world.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        # Rung 2 (99.91) fills: the grid holds 1.00 SOL.
        await _hold_rung_two(world, grid_id, bids="99.90", asks="99.95", below="99.90")
        assert runner.open_qty() == D("1.00")
        funding_time = world.now + timedelta(seconds=60)
        await world.feed(
            world.ticker(
                mark="99.92",
                rate="0.0001",
                next_funding_time=funding_time,
                interval_hours=8,
            )
        )
        await world.advance(59)
        # Just after the funding time rung 1 (97.94) fills too: that lot must NOT pay.
        await world.feed(world.book(bids=[("97.90", "50")], asks=[("97.95", "50")]))
        await world.scheduler.run_until(funding_time + timedelta(milliseconds=500))
        await world.feed(world.trade("f2", price="97.90", size="5", side=Side.SELL))
        await world.advance(8)
        assert runner.open_qty() == D("2.02")
        expected = signed_amount(-D("1.00") * D("99.92") * D("0.0001"))  # -0.009992
        assert runner.rt.funding_usd == expected
        assert runner.rt.funding_estimate_usd == 0
        async with world.sessionmaker() as session:
            rows = (await session.scalars(select(GridFundingRow))).all()
        assert [(r.qty, r.amount, r.simulated) for r in rows] == [(D("1.00"), expected, True)]
        assert runner.summary().funding_simulated is True
        # The paper ledger credited the same funding: the tie-out still holds.
        world.check_invariants()
        view = world.broker.account_view(GRID_BN_SOL.venue, "main")
        assert view.funding_pnl_usd == expected
    finally:
        await world.close()


async def test_lighter_funding_is_an_estimate_only(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db", specs=[GRID_SOL])
    try:
        grid_id = await world.create_grid(sol_grid_config())
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        await _hold_rung_two(world, grid_id, bids="99.900", asks="99.930", below="99.900")
        funding_time = world.now + timedelta(seconds=30)
        await world.feed(world.ticker(mark="99.92", rate="0.00005", next_funding_time=funding_time))
        await world.advance(40)
        expected = signed_amount(-D("1.000") * D("99.92") * D("0.00005"))
        assert runner.rt.funding_estimate_usd == expected
        assert runner.rt.funding_usd == 0  # never credited (D-107)
        summary = runner.summary()
        assert summary.funding_simulated is False
        assert summary.funding_estimate_usd == expected
        world.check_invariants()  # the ledger did not credit it either
    finally:
        await world.close()


async def test_a_book_that_already_shows_a_trade_does_not_fill_the_bid_twice(
    tmp_path: Path,
) -> None:
    """Rung 2's bid (99.919) rests behind 3.0 at its price. A book update showing that level
    down to 1.0 arrives BEFORE the trade that took the 2.0 (venue time no later than the
    book's): the same volume is never counted twice, so the bid gets nothing from it. The next
    print at the price eats the 1.0 left ahead, then fills the bid."""
    world = await build_world(tmp_path / "engine.db", specs=[GRID_SOL])
    try:
        grid_id = await world.create_grid(sol_grid_config(risk={"activation_band_bps": "200"}))
        level = [("100.000", "5"), ("99.919", "3")]
        await world.feed(world.book(bids=level, asks=[("100.010", "5")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(1)
        await world.feed(world.book(bids=level, asks=[("100.010", "5")]))  # queue: 3.0 ahead
        await world.advance(1)
        (bid,) = world.live_by_purpose(grid_id, OrderPurpose.BID)
        book_at = world.now
        await world.feed(
            world.book(
                bids=[("100.000", "5"), ("99.919", "1")], asks=[("100.010", "5")], at=book_at
            )
        )
        late = trade_event(
            GRID_SOL,
            book_at + timedelta(milliseconds=50),
            "seen",
            price="99.919",
            size="2",
            side=Side.SELL,
            ts=book_at - timedelta(milliseconds=10),
        )
        await world.feed(late)
        await world.advance(1)
        assert world.om.order(bid.venue, bid.account, bid.client_id).filled_size == 0  # type: ignore[union-attr]
        await world.feed(world.trade("next", price="99.919", size="2", side=Side.SELL))
        await world.advance(1)
        assert world.om.order(bid.venue, bid.account, bid.client_id).filled_size == D("1.000")  # type: ignore[union-attr]
        assert [o.price for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)] == [
            D("100.419")
        ]
        world.check_invariants()
    finally:
        await world.close()


async def test_a_hyperliquid_level_that_grows_between_snapshots_is_the_queue(
    tmp_path: Path,
) -> None:
    """Hyperliquid: the bid goes live after a snapshot (its queue is unknown); the next
    snapshot shows MORE size at its price (2.0 instead of 0.5): that whole size is ahead of it,
    and prints at the price fill nothing until it is used up."""
    world = await build_world(tmp_path / "engine.db", specs=[GRID_HL_BTC])
    try:
        config = sol_grid_config(
            venue="hyperliquid",
            symbol="BTC-PERP",
            range={"min_price": "59000", "max_price": "61000"},
            risk={"activation_band_bps": "200"},
        )
        grid_id = await world.create_grid(config)
        await world.feed(world.book(bids=[("60000", "1"), ("59991", "0.5")], asks=[("60001", "1")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(2)  # Hyperliquid makers go live after about 380 ms
        (bid,) = [
            o for o in world.live_by_purpose(grid_id, OrderPurpose.BID) if o.price == D("59991")
        ]
        await world.advance(3)
        await world.feed(world.book(bids=[("60000", "1"), ("59991", "2")], asks=[("60001", "1")]))
        await world.feed(world.trade("h1", price="59991", size="1.5", side=Side.SELL))
        await world.advance(1)
        assert world.om.order(bid.venue, bid.account, bid.client_id).filled_size == 0  # type: ignore[union-attr]
        await world.feed(world.trade("h2", price="59991", size="1", side=Side.SELL))
        await world.advance(1)
        filled = world.om.order(bid.venue, bid.account, bid.client_id).filled_size  # type: ignore[union-attr]
        assert filled == min(bid.size, D("0.5"))  # 0.5 of the print was left after the queue
        world.check_invariants()
    finally:
        await world.close()


async def test_hyperliquid_funding_is_an_estimate_only(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db", specs=[GRID_HL_BTC])
    try:
        config = sol_grid_config(
            venue="hyperliquid",
            symbol="BTC-PERP",
            range={"min_price": "59000", "max_price": "61000"},
        )
        grid_id = await world.create_grid(config)
        await world.feed(world.book(bids=[("60000", "1")], asks=[("60001", "1")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(1)
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("59980", "1")], asks=[("59995", "1")]))
        await world.feed(world.trade("h1", price="59980", size="1", side=Side.SELL))
        await world.advance(1)
        held = runner.open_qty()
        assert held == D("0.00166")
        funding_time = world.now + timedelta(seconds=30)
        await world.feed(world.ticker(mark="59990", rate="0.00001", next_funding_time=funding_time))
        await world.advance(40)
        expected = signed_amount(-held * D("59990") * D("0.00001"))
        assert runner.rt.funding_estimate_usd == expected
        assert runner.rt.funding_usd == 0
        world.check_invariants()
    finally:
        await world.close()


async def _binance_grid_holding_one(world):  # type: ignore[no-untyped-def]
    grid_id = await world.create_grid(sol_grid_config(venue="binance", symbol="SOL-PERP"))
    await world.feed(world.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(1)
    await _hold_rung_two(world, grid_id, bids="99.90", asks="99.95", below="99.90")
    assert world.runner(grid_id).open_qty() == D("1.00")
    return grid_id


async def test_a_switched_off_grid_still_records_the_funding_its_position_pays(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2: switching a grid off keeps its position on the paper account,
    which keeps paying (Binance: applied) funding; the switched-off runner never ticked, so the
    grid's Funding figure stayed 0 while the account paid. A perp grid that still holds
    inventory keeps following its market while switched off."""
    world = await build_world(tmp_path / "engine.db", specs=[GRID_BN_SOL])
    try:
        grid_id = await _binance_grid_holding_one(world)
        runner = world.runner(grid_id)
        await world.disable(grid_id)
        await world.advance(2)
        assert runner.mode.value == "stopped" and runner.open_qty() == D("1.00")
        funding_time = world.now + timedelta(seconds=60)
        await world.feed(
            world.ticker(
                mark="99.92", rate="0.0001", next_funding_time=funding_time, interval_hours=8
            )
        )
        await world.advance(70)
        expected = signed_amount(-D("1.00") * D("99.92") * D("0.0001"))  # -0.009992
        view = world.broker.account_view(GRID_BN_SOL.venue, "main")
        assert view.funding_pnl_usd == expected
        assert runner.rt.funding_usd == expected
        world.check_invariants()
    finally:
        await world.close()


async def test_a_funding_write_whose_answer_was_lost_still_reaches_memory(
    tmp_path: Path,
) -> None:
    """Phase 4 review, round 2: the first attempt commits and then raises (a lost COMMIT
    acknowledgement); the retry finds the row. Memory used to stay behind the database until a
    restart; the stored totals now come back in both cases."""
    from app.db.models import GridRuntimeRow

    world = await build_world(tmp_path / "engine.db", specs=[GRID_BN_SOL])
    try:
        grid_id = await _binance_grid_holding_one(world)
        runner = world.runner(grid_id)
        store = world.supervisor.store
        original = store.record_funding
        calls = {"n": 0}

        async def commit_then_raise(grid, entry, now):  # type: ignore[no-untyped-def]
            result = await original(grid, entry, now)
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError("connection lost while acknowledging COMMIT")
            return result

        store.record_funding = commit_then_raise  # type: ignore[method-assign]
        funding_time = world.now + timedelta(seconds=60)
        await world.feed(
            world.ticker(
                mark="99.92", rate="0.0001", next_funding_time=funding_time, interval_hours=8
            )
        )
        await world.advance(70)
        assert calls["n"] == 2
        async with world.sessionmaker() as session:
            stored = await session.get(GridRuntimeRow, grid_id)
        assert stored is not None
        expected = signed_amount(-D("1.00") * D("99.92") * D("0.0001"))
        assert stored.funding_usd == expected
        assert runner.rt.funding_usd == stored.funding_usd
        assert runner.summary().funding_usd == expected
    finally:
        await world.close()
