"""Property tests of the grid runner over random markets (Phase 4 contract §9.4, §13 item 3).

Random price walks (books, then a print through the new price), random order caps, park
settings, activation bands, static and dynamic grids, and random disarms and re-arms. After
EVERY event:

- a grid never has more live orders than its cap (pending and cancel-requested included);
- no rung keeps two live orders that are not already being cancelled (a duplicate is cancelled
  within one tick);
- the tie-out of grid and paper ledger holds (within 1E-9 USD);
- the grid's inventory equals the paper position once fills are settled.
"""

from __future__ import annotations

import random
from decimal import Decimal
from pathlib import Path

import pytest
from runner_fakes import GRID_SOL, build_world, sol_grid_config

from app.domain.enums import Side

D = Decimal
TICK = D("0.001")


@pytest.mark.parametrize("seed", range(5))
async def test_random_markets_keep_the_invariants(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    cap = rng.choice([None, 3, 5])
    park = rng.choice([None, "40", "100"])
    dynamic = seed % 2 == 1
    changes: dict[str, object] = {
        "ladder": {"rungs": rng.choice([5, 7, 9])},
        "take_profit_bps": rng.choice(["20", "50"]),
        "risk": {
            "max_open_orders": cap,
            "park_far_exits_bps": park,
            "activation_band_bps": rng.choice(["300", "1000"]),
            "stop_loss_bps": rng.choice([None, "800"]),
        },
    }
    if dynamic:
        changes["grid_type"] = "dynamic"
        changes["dynamic"] = {
            "mode": "trailing",
            "trailing_trigger_bps": "50",
            "exit_grace_seconds": 300,
            "schedule_minutes": 240,
            "schedule_min_move_bps": "100",
            "cooldown_seconds": 0,
            "max_rebalances_per_day": 100,
        }
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await world.create_grid(sol_grid_config(**changes))
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(1)
        price = D("100.000")
        armed = True
        for n in range(45):
            roll = rng.random()
            if roll < 0.06 and armed:
                await world.disarm()
                armed = False
            elif roll < 0.12 and not armed:
                world.arm()
                armed = True
            else:
                move = D(rng.choice(["-0.008", "-0.004", "0", "0.004", "0.008"]))
                price = (price * (1 + move)).quantize(TICK)
                ask = price + D("0.010")
                await world.feed(world.book(bids=[(str(price), "50")], asks=[(str(ask), "50")]))
                side = Side.SELL if move < 0 else Side.BUY
                at = str(price) if side == Side.SELL else str(ask)
                await world.feed(world.trade(f"r{n}", price=at, size="20", side=side))
            await world.advance(rng.choice([0.3, 1.0, 2.0]))
            world.check_invariants()
            runner = world.runner(grid_id)
            if not runner.has_unsettled() and not runner.held_back:
                assert world.position(GRID_SOL.venue, GRID_SOL.symbol) == runner.open_qty()
        await world.advance(5)
        world.check_invariants()
    finally:
        await world.close()
