"""The grid runner's tables (app/strategies/grid/store.py, Phase 4 contract §7 rules 3 and 4,
§9.7, §9.9, §9.13): fills applied exactly once with their cycle, a range move in one
transaction, funding once per time, the paper reset, and what boot reads back."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from grid_helpers import grid_config
from helpers import create_schema, sqlite_url
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    FillRow,
    GridEpochRow,
    GridFillAppliedRow,
    GridLotRow,
    GridRungRow,
    OrderRow,
)
from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import Liquidity, Side, TradingMode, VenueId
from app.grid.store import create_grid
from app.orders.records import FillRecord, fill_from_row
from app.orders.store import BusyCounter
from app.orders.types import OrderOwner, OrderPurpose
from app.strategies.grid.funding import GridFundingEntry
from app.strategies.grid.inventory import Insufficient, apply_buy, apply_sell
from app.strategies.grid.store import EpochInfo, FillChange, RetaggedLot, RungFlags, RunnerStore

D = Decimal
T = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)


@pytest.fixture
async def env(
    tmp_path: Path,
) -> AsyncIterator[tuple[RunnerStore, async_sessionmaker[AsyncSession]]]:
    db = tmp_path / "runner.db"
    create_schema(db)
    engine = make_engine(sqlite_url(db))
    sessionmaker = make_sessionmaker(engine)
    yield RunnerStore(sessionmaker, mode=TradingMode.PAPER, busy=BusyCounter()), sessionmaker
    await engine.dispose()


async def add_order(
    sm: async_sessionmaker[AsyncSession],
    *,
    grid_id: int,
    purpose: OrderPurpose,
    size: str,
    filled: str = "0",
    rung: int = 2,
    state: str = "resting",
    n: int = 1,
) -> int:
    async with sm() as session:
        row = OrderRow(
            mode="paper",
            venue="lighter",
            account="main",
            symbol="SOL-PERP",
            client_id=str(n),
            side="buy" if purpose == OrderPurpose.BID else "sell",
            order_type="limit",
            time_in_force="post_only",
            post_only=True,
            reduce_only=False,
            price=D("100"),
            size=D(size),
            filled_size=D(filled),
            state=state,
            grid_id=grid_id,
            purpose=purpose.value,
            ladder_epoch=0,
            rung_index=rung,
            created_at=T,
            sent_at=T,
            updated_at=T,
        )
        session.add(row)
        await session.commit()
        return int(row.id)


async def add_fill(
    sm: async_sessionmaker[AsyncSession],
    *,
    grid_id: int,
    order_id: int,
    purpose: OrderPurpose,
    price: str,
    size: str,
    fee: str = "0",
    rung: int = 2,
    n: int = 1,
) -> FillRecord:
    async with sm() as session:
        row = FillRow(
            mode="paper",
            venue="lighter",
            account="main",
            symbol="SOL-PERP",
            fill_id=f"f{n}",
            order_row_id=order_id,
            client_id=str(order_id),
            side="buy" if purpose == OrderPurpose.BID else "sell",
            price=D(price),
            size=D(size),
            fee=D(fee),
            fee_asset="USDC",
            liquidity=Liquidity.MAKER.value,
            grid_id=grid_id,
            purpose=purpose.value,
            ladder_epoch=0,
            rung_index=rung,
            ts=T + timedelta(seconds=n),
            received_at=T + timedelta(seconds=n),
            attributed_at=T,
        )
        session.add(row)
        await session.commit()
        return fill_from_row(row)


async def test_a_fill_is_applied_exactly_once_and_cycles_count_on_the_last_piece(
    env: tuple[RunnerStore, Any],
) -> None:
    store, sm = env
    grid = await create_grid(sm, grid_config(), T)
    await store.create_runtime(grid.id, 1, T)
    bid = await add_order(sm, grid_id=grid.id, purpose=OrderPurpose.BID, size="1", filled="1")
    buy = await add_fill(
        sm,
        grid_id=grid.id,
        order_id=bid,
        purpose=OrderPurpose.BID,
        price="100",
        size="1",
        fee="0.02",
    )
    lots = apply_buy([], buy, new_id=0)
    applied = await store.apply_fill(grid.id, FillChange(fill=buy, new_lot=lots[0]), T)
    assert applied is not None and applied.lot_id is not None and not applied.cycle
    assert await store.apply_fill(grid.id, FillChange(fill=buy, new_lot=lots[0]), T) is None
    lots = [lots[0].__class__(**{**lots[0].__dict__, "id": applied.lot_id})]
    # The take-profit (size 1) fills in two pieces: the cycle counts on the second only.
    tp = await add_order(
        sm, grid_id=grid.id, purpose=OrderPurpose.TAKE_PROFIT, size="1", filled="1", n=2
    )
    total_realized = D("0")
    for n, piece in ((2, "0.4"), (3, "0.6")):
        sell = await add_fill(
            sm,
            grid_id=grid.id,
            order_id=tp,
            purpose=OrderPurpose.TAKE_PROFIT,
            price="100.5",
            size=piece,
            fee="0",
            n=n,
        )
        result = apply_sell(lots, sell)
        assert not isinstance(result, Insufficient)
        lots, sale = result
        total_realized += sale.realized
        consumed = tuple(x for x in lots)
        applied = await store.apply_fill(
            grid.id, FillChange(fill=sell, lots=consumed, sell=sale), T
        )
        assert applied is not None
        assert applied.cycle == (n == 3)
    assert applied.runtime.cycles == 1
    assert applied.runtime.realized_pnl == total_realized == D("0.5") - D("0.02")
    assert applied.runtime.fees_paid == D("0.02")
    assert applied.runtime.volume_usd == D("100") + D("100.5")
    async with sm() as session:
        markers = (await session.scalars(select(GridFillAppliedRow))).all()
        lot_rows = (await session.scalars(select(GridLotRow))).all()
    assert len(markers) == 3
    assert [(r.qty_open, r.fee_open, r.closed_at is not None) for r in lot_rows] == [
        (D("0"), D("0"), True)
    ]


async def test_a_late_buy_on_an_old_rung_creates_its_carry_over_row(
    env: tuple[RunnerStore, Any],
) -> None:
    store, sm = env
    grid = await create_grid(sm, grid_config(), T)
    await store.create_runtime(grid.id, 1, T)
    bid = await add_order(sm, grid_id=grid.id, purpose=OrderPurpose.BID, size="1", filled="1")
    buy = await add_fill(
        sm, grid_id=grid.id, order_id=bid, purpose=OrderPurpose.BID, price="100", size="1"
    )
    carry = RungFlags(
        epoch=0, index=2, price=D("100"), tp_price=D("100.5"), size=D("1"), carry_over=True
    )
    lots = apply_buy([], buy, new_id=0)
    await store.apply_fill(grid.id, FillChange(fill=buy, new_lot=lots[0], carry_row=carry), T)
    loaded = await store.load(grid.id, T)
    assert loaded.rungs[(0, 2)].carry_over and loaded.rungs[(0, 2)].tp_price == D("100.5")
    assert [lot.qty_open for lot in loaded.lots] == [D("1")]


async def test_a_range_move_is_one_transaction(env: tuple[RunnerStore, Any]) -> None:
    store, sm = env
    grid = await create_grid(sm, grid_config(), T)
    await store.create_runtime(grid.id, 1, T)
    bid = await add_order(sm, grid_id=grid.id, purpose=OrderPurpose.BID, size="1", filled="1")
    buy = await add_fill(
        sm, grid_id=grid.id, order_id=bid, purpose=OrderPurpose.BID, price="100", size="1"
    )
    lots = apply_buy([], buy, new_id=0)
    applied = await store.apply_fill(grid.id, FillChange(fill=buy, new_lot=lots[0]), T)
    assert applied is not None and applied.lot_id is not None
    epoch = EpochInfo(1, 1, D("95"), D("99"), D("95"), T)
    with pytest.raises(LookupError):  # a lot that does not exist: nothing is written
        await store.commit_epoch(
            grid.id,
            runtime_values={"ladder_epoch": 1},
            epoch=epoch,
            carry_rows=[],
            retagged=[RetaggedLot(999, 1, 0)],
            dropped_rungs=[],
            now=T,
        )
    loaded = await store.load(grid.id, T)
    assert loaded.runtime is not None and loaded.runtime.ladder_epoch == 0
    assert loaded.epochs == {}
    runtime = await store.commit_epoch(
        grid.id,
        runtime_values={
            "ladder_epoch": 1,
            "range_min": D("95"),
            "range_max": D("99"),
            "rebalance_count": 1,
        },
        epoch=epoch,
        carry_rows=[RungFlags(0, 3, D("101"), D("101.5"), D("1"), carry_over=True)],
        retagged=[RetaggedLot(applied.lot_id, 1, 0)],
        dropped_rungs=[],
        now=T,
    )
    assert (runtime.ladder_epoch, runtime.range_min, runtime.rebalance_count) == (1, D("95"), 1)
    async with sm() as session:
        assert len((await session.scalars(select(GridEpochRow))).all()) == 1
        assert [
            (r.ladder_epoch, r.rung_index)
            for r in (await session.scalars(select(GridRungRow))).all()
        ] == [(0, 3)]
        assert [
            (r.ladder_epoch, r.rung_index)
            for r in (await session.scalars(select(GridLotRow))).all()
        ] == [(1, 0)]


async def test_funding_is_recorded_once_per_time(env: tuple[RunnerStore, Any]) -> None:
    store, sm = env
    grid = await create_grid(sm, grid_config(), T)
    await store.create_runtime(grid.id, 1, T)
    applied = GridFundingEntry(T, "SOL-PERP", D("0.0001"), D("100"), D("2"), D("-0.02"), True)
    estimate = GridFundingEntry(
        T + timedelta(hours=1), "SOL-PERP", D("0.0001"), D("100"), D("2"), D("-0.02"), False
    )
    first = await store.record_funding(grid.id, applied, T)
    assert first.recorded and (first.funding_usd, first.funding_estimate_usd) == (D("-0.02"), 0)
    # Recorded before (a retry of a write whose commit landed but reported an error): nothing
    # is added, and the stored totals come back so memory can catch up (review, round 2).
    again = await store.record_funding(grid.id, applied, T)
    assert not again.recorded and (again.funding_usd, again.funding_estimate_usd) == (
        D("-0.02"),
        0,
    )
    third = await store.record_funding(grid.id, estimate, T)
    assert third.recorded and third.funding_estimate_usd == D("-0.02")
    loaded = await store.load(grid.id, T)
    assert loaded.runtime is not None
    assert (loaded.runtime.funding_usd, loaded.runtime.funding_estimate_usd) == (
        D("-0.02"),
        D("-0.02"),
    )


async def test_reset_keeps_the_epochs_and_the_markers(env: tuple[RunnerStore, Any]) -> None:
    store, sm = env
    grid = await create_grid(sm, grid_config(), T)
    await store.create_runtime(grid.id, 1, T)
    await store.ensure_epoch(grid.id, EpochInfo(0, 1, D("96"), D("104"), D("96"), T))
    bid = await add_order(sm, grid_id=grid.id, purpose=OrderPurpose.BID, size="1", filled="1")
    buy = await add_fill(
        sm, grid_id=grid.id, order_id=bid, purpose=OrderPurpose.BID, price="100", size="1"
    )
    lots = apply_buy([], buy, new_id=0)
    await store.apply_fill(grid.id, FillChange(fill=buy, new_lot=lots[0]), T)
    await store.save_rung(grid.id, RungFlags(0, 2, parked=True), T)
    done = await store.reset_inventory(grid.id, T)
    runtime = done.runtime
    assert runtime is not None and runtime.volume_usd == 0 and runtime.cycles == 0
    assert done.marked == ()  # every owned fill was applied already
    loaded = await store.load(grid.id, T)
    assert loaded.lots == [] and loaded.rungs == {}
    assert list(loaded.epochs) == [0]
    assert loaded.unapplied_fills == []  # the marker stays: the old fill is never applied again


async def test_boot_reads_unapplied_fills_and_unsettled_orders(
    env: tuple[RunnerStore, Any],
) -> None:
    store, sm = env
    grid = await create_grid(sm, grid_config(), T)
    await store.create_runtime(grid.id, 1, T)
    done = await add_order(
        sm, grid_id=grid.id, purpose=OrderPurpose.BID, size="1", filled="1", state="filled"
    )
    fill = await add_fill(
        sm, grid_id=grid.id, order_id=done, purpose=OrderPurpose.BID, price="100", size="1"
    )
    loaded = await store.load(grid.id, T)
    assert [f.fill_id for f in loaded.unapplied_fills] == [fill.fill_id]
    assert [o.row_id for o in loaded.unsettled_orders] == [done]
    assert loaded.recent_fills[0].fill_id == fill.fill_id
    lots = apply_buy([], fill, new_id=0)
    await store.apply_fill(grid.id, FillChange(fill=fill, new_lot=lots[0]), T)
    loaded = await store.load(grid.id, T)
    assert loaded.unapplied_fills == [] and loaded.unsettled_orders == []
    assert loaded.applied_by_order == {done: D("1")}
    assert [(side, size) for side, size, _ts in loaded.recent_applied] == [(Side.BUY, D("1"))]


def test_rung_flags_defaults_need_no_row() -> None:
    assert RungFlags(0, 1).is_default()
    assert not RungFlags(0, 1, parked=True).is_default()
    assert not RungFlags(0, 1, reject_streak=1).is_default()
    owner = OrderOwner(1, OrderPurpose.BID, 0, 1)
    assert owner.rung_index == 1 and VenueId.LIGHTER.value == "lighter"
