"""Grids run end to end through the recorded tapes (Lighter SOL-PERP, Hyperliquid BTC-PERP,
Binance SOL-PERP: 2 minutes of real public books and trades each) and the 10-minute synthetic
down-then-up tape, against the paper venue (Phase 4 contract §13 item 3).

After every few events the invariants hold (one live order per rung, the order cap, the
tie-out of grid and paper ledger); at the end the grid's inventory equals the paper position
and no warning or error mismatch is open. The same tape played twice gives the same fills,
client ids and PnL.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any

import pytest
from paper_fakes import FIXTURES_REPLAY, MarketSpec
from runner_fakes import GridWorld, build_world, sol_grid_config
from sqlalchemy import select

from app.db.models import FillRow, OrderRow
from app.paper.replay import load_replay

D = Decimal
TAPES = (
    "recorded_lighter_sol_perp",
    "recorded_hyperliquid_btc_perp",
    "recorded_binance_sol_perp",
    "synthetic_lighter_down_up",
)


def _round(value: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (value / tick).to_integral_value(rounding=rounding) * tick


async def _run_tape(tmp_path: Path, name: str, db_name: str = "engine.db") -> dict[str, Any]:
    header, events = load_replay(FIXTURES_REPLAY / f"{name}.jsonl")
    spec = MarketSpec.from_meta(header.meta)
    world = await build_world(tmp_path / db_name, specs=[spec], start=events[0].t)
    try:
        first_book = next(e.book for e in events if e.kind == "book" and e.book is not None)
        mid = (first_book.bids[0].price + first_book.asks[0].price) / 2
        tick = header.meta.tick_size
        config = sol_grid_config(
            venue=header.venue.value,
            symbol=header.symbol,
            range={
                "min_price": str(_round(mid * D("0.99"), tick, ROUND_FLOOR).normalize()),
                "max_price": str(_round(mid * D("1.01"), tick, ROUND_CEILING).normalize()),
            },
            ladder={"rungs": 12},
            take_profit_bps="10",
        )
        grid_id = await world.create_grid(config)
        await world.feed(events[0])
        result = await world.enable(grid_id)
        assert result.ok, result
        world.arm()
        for n, event in enumerate(events[1:], start=1):
            await world.feed(event)
            if n % 10 == 0:
                world.check_invariants()
        await world.advance(3)
        world.check_invariants()
        runner = world.runner(grid_id)
        venue = header.venue
        assert world.position(venue, header.symbol) == runner.open_qty()
        problems = [m for m in world.om.open_mismatches() if m.severity != "info"]
        assert problems == []
        return await _outcome(world, grid_id)
    finally:
        await world.close()


async def _outcome(world: GridWorld, grid_id: int) -> dict[str, Any]:
    runner = world.runner(grid_id)
    async with world.sessionmaker() as session:
        fills = (
            await session.execute(
                select(FillRow.side, FillRow.price, FillRow.size, FillRow.fee, FillRow.ts).order_by(
                    FillRow.id
                )
            )
        ).all()
        client_ids = (await session.scalars(select(OrderRow.client_id).order_by(OrderRow.id))).all()
    return {
        "fills": [tuple(row) for row in fills],
        "client_ids": list(client_ids),
        "realized": runner.rt.realized_pnl,
        "cycles": runner.rt.cycles,
        "lots": sorted((lot.rung_key, lot.qty_open, lot.price) for lot in runner.lots),
    }


@pytest.mark.parametrize("name", TAPES)
async def test_a_grid_through_a_tape(tmp_path: Path, name: str) -> None:
    outcome = await _run_tape(tmp_path, name)
    if name in ("recorded_lighter_sol_perp", "synthetic_lighter_down_up"):
        assert outcome["fills"], "the price moved through the ladder: some bids filled"
    if name == "synthetic_lighter_down_up":
        assert outcome["cycles"] > 0  # down then up: take-profits filled


def test_every_tape_is_there() -> None:
    for name in TAPES:
        assert (FIXTURES_REPLAY / f"{name}.jsonl").is_file(), name


async def test_the_same_recorded_tape_twice_gives_the_same_run(tmp_path: Path) -> None:
    first = await _run_tape(tmp_path, "recorded_lighter_sol_perp", "first.db")
    second = await _run_tape(tmp_path, "recorded_lighter_sol_perp", "second.db")
    assert first == second
