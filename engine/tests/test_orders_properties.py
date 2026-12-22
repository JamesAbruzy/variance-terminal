"""Property and race tests for the order manager (Part 5 §6, §13 items 1 and 5).

Randomized interleavings of places (every outcome, blocked sends included), cancels (every
answer), fills (streamed, lost, duplicated, stale), venue activations, reconnects and
reconciliations, driven on a virtual clock. At every quiescent point the invariants hold, and
once the venue settles down the order manager agrees with it exactly:

- a client id is never reused, and every order is sent exactly once;
- a filled size never goes back, and every record's state matches its filled size;
- a rung never has two live orders (a mini-runner bids only on rungs with no live order);
- a cancel request is never lost: every requested order ends terminal;
- every venue fill is stored exactly once;
- in the end every record equals the venue's order, and nothing is left pending.
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from helpers import query_db
from orders_fakes import OrderEnv, build_order_manager, crash_order_manager, intent

from app.domain.enums import OrderState, VenueId
from app.orders.manager import OrderManagerConfig, OrderRefused
from app.orders.records import ManagedOrder
from app.orders.types import CancelReason

D = Decimal
LIGHTER = VenueId.LIGHTER
RUNGS = 6
SIZE = D("0.200")

PLACE_WEIGHTS = {
    "rest": 10,
    "accept": 3,
    "pending_absent": 2,
    "pending_rests": 2,
    "raise_absent": 2,
    "raise_rests": 2,
    "reject": 2,
    "local": 1,
    "fill": 1,
    "block": 2,
}
CANCEL_WEIGHTS = {"ack": 5, "ack_keep": 2, "not_open": 2, "unknown": 2, "unknown_cancelled": 2}


def _pick(rng: random.Random, weights: dict[str, int]) -> str:
    return rng.choices(list(weights), weights=list(weights.values()))[0]


def _valid(record: ManagedOrder) -> bool:
    filled, size, state = record.filled_size, record.size, record.state
    if not 0 <= filled <= size:
        return False
    if state in (OrderState.PENDING, OrderState.RESTING, OrderState.REJECTED):
        return filled == 0
    if state == OrderState.PARTIALLY_FILLED:
        return 0 < filled < size
    if state == OrderState.FILLED:
        return filled == size
    return filled < size  # cancelled


class Simulation:
    def __init__(self, env: OrderEnv, rng: random.Random) -> None:
        self.env = env
        self.rng = rng
        self.adapter = env.adapter
        self.placing: dict[int, asyncio.Task[object]] = {}
        self.tasks: list[asyncio.Task[object]] = []
        self.max_filled: dict[str, Decimal] = {}
        self.stale_versions: list[object] = []

    # --- operations ----------------------------------------------------------------------

    def live_rungs(self) -> set[int]:
        return {
            r.owner.rung_index
            for r in self.env.om.owned(1, live_only=True)
            if r.owner.rung_index is not None
        }

    def place(self) -> None:
        busy = self.live_rungs() | set(self.placing)
        free = [rung for rung in range(RUNGS) if rung not in busy]
        if not free:
            return
        rung = self.rng.choice(free)
        self.adapter.script_place(_pick(self.rng, PLACE_WEIGHTS))
        task = asyncio.create_task(self.env.om.place(intent(rung=rung)))
        self.placing[rung] = task

    def cancel(self) -> None:
        live = self.env.om.owned(1, live_only=True)
        if not live:
            return
        record = self.rng.choice(live)
        self.adapter.script_cancel(_pick(self.rng, CANCEL_WEIGHTS))
        self.tasks.append(
            asyncio.create_task(
                self.env.om.cancel(LIGHTER, "main", record.client_id, reason=CancelReason.DROP)
            )
        )

    async def venue_fill(self) -> None:
        live = [
            o
            for o in self.adapter.venue_orders.values()
            if o.state in (OrderState.RESTING, OrderState.PARTIALLY_FILLED)
        ]
        if not live:
            return
        order = self.rng.choice(live)
        remaining = order.size - order.filled_size
        size = remaining if self.rng.random() < 0.4 else min(remaining, D("0.050"))
        self.stale_versions.append(order)
        emit = self.rng.random() < 0.8  # 20 %: the stream lost it (reconciliation recovers)
        assert order.client_id is not None
        fill, updated = await self.adapter.fill(order.client_id, size, emit=False)
        if emit:
            if self.rng.random() < 0.5:
                await self.adapter.emit_fill(fill)
                await self.adapter.emit_order(updated)
            else:  # the other delivery order
                await self.adapter.emit_order(updated)
                await self.adapter.emit_fill(fill)
            if self.rng.random() < 0.2:
                await self.adapter.emit_fill(fill)  # a duplicate

    async def activate(self) -> None:
        pending = [o for o in self.adapter.venue_orders.values() if o.state == OrderState.PENDING]
        if not pending:
            return
        order = self.rng.choice(pending)
        assert order.client_id is not None
        await self.adapter.change(order.client_id, state=OrderState.RESTING)
        if self.rng.random() < 0.8:
            await self.adapter.emit_order(self.adapter.venue_orders[order.client_id])

    async def stale(self) -> None:
        if self.stale_versions:
            await self.adapter.emit_order(self.rng.choice(self.stale_versions))  # type: ignore[arg-type]

    async def step(self) -> None:
        roll = self.rng.random()
        if roll < 0.30:
            self.place()
        elif roll < 0.45:
            self.cancel()
        elif roll < 0.62:
            await self.venue_fill()
        elif roll < 0.70:
            await self.activate()
        elif roll < 0.75:
            await self.stale()
        elif roll < 0.78:
            self.adapter.release_block()
            self.adapter._release = asyncio.Event()
        elif roll < 0.81:
            self.adapter.simulate_reconnect()
        elif roll < 0.84:
            self.tasks.append(asyncio.create_task(self.env.om.reconcile(LIGHTER, "main", "manual")))
        await self.env.scheduler.advance(self.rng.choice([0, 0, 0.1, 0.5, 1, 2]))
        self.reap()
        self.check()

    def reap(self) -> None:
        for rung, task in list(self.placing.items()):
            if task.done():
                del self.placing[rung]
                if not task.cancelled() and task.exception() is not None:
                    assert isinstance(task.exception(), OrderRefused), task.exception()

    # --- invariants ----------------------------------------------------------------------

    def check(self) -> None:
        records = self.env.om.owned(1, live_only=False)
        for record in records:
            assert _valid(record), record
            previous = self.max_filled.get(record.client_id, D(0))
            assert record.filled_size >= previous, (record.client_id, previous, record)
            self.max_filled[record.client_id] = record.filled_size
        live_per_rung = Counter(r.owner.rung_index for r in records if r.live)
        assert all(count == 1 for count in live_per_rung.values()), live_per_rung
        # Each order was sent exactly once, and no client id was ever reused.
        submitted = Counter(request.client_id for request in self.adapter.submitted)
        assert all(count == 1 for count in submitted.values()), submitted
        # At the venue, a rung never has two live orders either.
        venue_live = Counter()
        for order in self.adapter.venue_orders.values():
            if order.state not in (OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED):
                record = self.env.om.order(LIGHTER, "main", order.client_id or "")
                rung = record.owner.rung_index if record is not None else None
                venue_live[rung] += 1
        assert all(count == 1 for rung, count in venue_live.items() if rung is not None), venue_live

    # --- the end -------------------------------------------------------------------------

    async def drain(self) -> None:
        """The venue calms down: blocked sends answer, cancels work, streams flow; then the
        order manager must agree with the venue exactly."""
        self.adapter.release_block()
        self.adapter.place_script.clear()
        self.adapter.cancel_script.clear()
        self.adapter.default_cancel = "ack"
        self.adapter.auto_stream = True
        for order in list(self.adapter.venue_orders.values()):
            if order.state == OrderState.PENDING and order.client_id is not None:
                await self.adapter.change(order.client_id, state=OrderState.RESTING)
        for _ in range(300):
            await self.env.scheduler.advance(1)
            self.reap()
            self.check()
        final = asyncio.create_task(self.env.om.reconcile(LIGHTER, "main", "manual"))
        for _ in range(120):  # it may wait at the rate gate: time has to move
            if final.done() and all(task.done() for task in self.tasks):
                break
            await self.env.scheduler.advance(1)
        assert final.done() and all(task.done() for task in self.tasks)
        await final
        await self.env.scheduler.advance(1)

    def check_final(self) -> None:
        records = self.env.om.owned(1, live_only=False)
        assert records
        for record in records:
            assert record.state != OrderState.PENDING, record  # every unknown was resolved
            venue = self.adapter.venue_orders.get(record.client_id)
            if venue is None:
                # The venue never had it: refused locally, or resolved absent.
                assert record.state == OrderState.REJECTED, record
            else:
                assert (record.state, record.filled_size) == (venue.state, venue.filled_size), (
                    record,
                    venue,
                )
            if record.cancel_requested_at is not None:
                assert not record.live, record  # a cancel request is never lost
        stored = query_db(self.env.db_path, "SELECT fill_id FROM fills")
        assert sorted(f for (f,) in stored) == sorted(f.fill_id for f in self.adapter.venue_fills)
        attributed = query_db(self.env.db_path, "SELECT COUNT(*) FROM fills WHERE grid_id = 1")
        assert attributed[0][0] == len(self.adapter.venue_fills)


@pytest.mark.parametrize("seed", range(12))
async def test_random_interleavings_never_break_the_invariants(tmp_path: Path, seed: int) -> None:
    env = await build_order_manager(
        tmp_path / f"prop-{seed}.db",
        config=OrderManagerConfig(reconcile_interval_s=20),
        market_usage=lambda venue, window: 0,
    )
    try:
        sim = Simulation(env, random.Random(seed))
        for _ in range(70):
            await sim.step()
        await sim.drain()
        sim.check_final()
    finally:
        await env.close()


@pytest.mark.parametrize("seed", range(100, 108))
async def test_random_interleavings_with_a_crash_and_restart(tmp_path: Path, seed: int) -> None:
    # The engine dies at a random moment (sends in flight, cancels pending, fills unapplied)
    # and a new one boots on the same database and the same venue. Across both lives: no id is
    # reused, nothing is sent twice, and in the end the records agree with the venue.
    db = tmp_path / f"crash-{seed}.db"
    config = OrderManagerConfig(reconcile_interval_s=20)
    env = await build_order_manager(db, config=config, market_usage=lambda venue, window: 0)
    rng = random.Random(seed)
    sim = Simulation(env, rng)
    crash_at = rng.randrange(20, 60)
    restarted: OrderEnv | None = None
    try:
        for step in range(80):
            if step == crash_at:
                await crash_order_manager(env)
                env.adapter.release_block()  # the old sends are gone; a new block event
                env.adapter._release = asyncio.Event()
                restarted = await build_order_manager(
                    db,
                    config=config,
                    market_usage=lambda venue, window: 0,
                    adapters={LIGHTER: env.adapter},
                    scheduler=env.scheduler,
                    create=False,
                )
                sim.env = restarted
                sim.tasks.clear()
                for task in sim.placing.values():
                    task.cancel()
                sim.placing.clear()
            await sim.step()
        await sim.drain()
        sim.check_final()
    finally:
        if restarted is not None:
            await restarted.close()
        else:
            await env.close()
