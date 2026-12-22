"""The paper venue under the real order manager (Phase 4 contract §6 with §8): one virtual clock,
one SQLite file, the paper adapters as the order manager's trading adapters.

What a grid's order goes through: place (accepted, then resting after the latency), a print
through the price (the fill before the order update), a cancel kept until the order is
terminal, reconciliation agreeing with the paper venue, and the kill switch's loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from helpers import create_schema, sqlite_url
from orders_fakes import PermissiveRisk, RecordingListener, intent
from paper_fakes import LIGHTER_SOL, PaperHarness, allow, ms

from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import OrderState, Side, TradingMode, VenueId
from app.orders.manager import OrderManager, OrderManagerConfig
from app.orders.types import CancelReason
from app.paper.exchange import PaperChanges
from app.paper.store import SqlPaperStore

LI = VenueId.LIGHTER
D = Decimal


class _AnswerLosingStore(SqlPaperStore):
    """The SQL paper store, except that ``lose_next_answers`` commits are STORED and then
    raise (the answer to a COMMIT lost on the way back: an ambiguous outcome on Postgres)."""

    lose_next_answers = 0

    async def commit(self, changes: PaperChanges) -> None:
        await super().commit(changes)
        if self.lose_next_answers > 0:
            self.lose_next_answers -= 1
            raise ConnectionResetError("the answer to the commit was lost")


@dataclass
class Env:
    paper: PaperHarness
    om: OrderManager
    listener: RecordingListener
    store: _AnswerLosingStore

    async def settle(self) -> None:
        await self.paper.settle()


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    db = tmp_path / "engine.db"
    create_schema(db)
    engine = make_engine(sqlite_url(db))
    sessionmaker = make_sessionmaker(engine)
    store = _AnswerLosingStore(sessionmaker)
    paper = await PaperHarness.create(LIGHTER_SOL, store=store, subscribe=False)
    paper.real_waits = 5  # the order manager's own database writes need real time
    adapter = paper.broker.adapter(LI, "main", trading_permit=allow())
    risk = PermissiveRisk()
    om = OrderManager(
        adapters={(LI, "main"): adapter},
        sessionmaker=sessionmaker,
        clock=paper.scheduler.now,
        scheduler=paper.scheduler,
        mode=TradingMode.PAPER,
        risk=risk,
        alerts=paper.alerts,
        config=OrderManagerConfig(),
        monotonic=lambda: paper.scheduler.now().timestamp(),
    )
    risk.bind(om)
    listener = RecordingListener()
    om.add_listener(listener)
    await om.start()
    await paper.settle()
    await paper.advance(1)  # the boot reconciliation reads the paper venue
    yield Env(paper, om, listener, store)
    await om.stop()
    await paper.close()
    await engine.dispose()


async def _book(env: Env) -> None:
    await env.paper.feed(env.paper.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))


async def _place(env: Env, **kwargs: Any) -> Any:
    placing = asyncio.get_running_loop().create_task(env.om.place(intent(**kwargs)))
    return await env.paper.finish(placing, wait_s=5.0)


async def test_a_grid_order_rests_fills_and_is_cancelled(env: Env) -> None:
    await _book(env)
    placed = await _place(env, price="99.990", size="1.000", rung=2)
    assert placed.state == OrderState.RESTING
    assert placed.venue_order_id == "paper-lighter-1"
    await env.paper.feed(
        env.paper.trade(
            "t1", price="99.980", size="0.4", side=Side.SELL, at=env.paper.now + ms(200)
        )
    )
    await env.settle()
    record = env.om.order(LI, "main", placed.client_id)
    assert record is not None
    assert (record.state, record.filled_size) == (OrderState.PARTIALLY_FILLED, D("0.400"))
    assert [f.size for f in env.listener.fills] == [D("0.400")]
    assert env.listener.fills[0].owner is not None and env.listener.fills[0].owner.rung_index == 2
    cancel = env.om.cancel(LI, "main", placed.client_id, reason=CancelReason.DROP)
    result = await env.paper.finish(asyncio.get_running_loop().create_task(cancel))
    assert result.outcome == "acknowledged"
    await env.paper.advance(1)
    record = env.om.order(LI, "main", placed.client_id)
    assert record is not None
    assert (record.state, record.filled_size) == (OrderState.CANCELLED, D("0.400"))


async def test_reconciliation_agrees_with_the_paper_venue(env: Env) -> None:
    await _book(env)
    await _place(env, price="99.990", size="1.000")
    await env.paper.feed(
        env.paper.trade("t1", price="99.980", size="1", side=Side.SELL, at=env.paper.now + ms(200))
    )
    await env.settle()
    # The grid expects the 1.000 it bought (the runner's expected positions, §6.9 step 6).
    env.om.set_position_expectation(lambda venue, account: {"SOL-PERP": D("1.000")})
    reconcile = env.om.reconcile(LI, "main", "manual")
    report = await env.paper.finish(asyncio.get_running_loop().create_task(reconcile))
    assert report.ok, report.error
    assert [m.kind for m in report.mismatches if m.severity != "info"] == []


async def test_the_kill_loop_ends_with_nothing_resting(env: Env) -> None:
    await _book(env)
    for rung, price in enumerate(("99.990", "99.980", "99.970")):
        await _place(env, price=price, size="0.500", rung=rung)
    assert len(await env.paper.adapter().get_open_orders()) == 3
    progress: list[Any] = []
    kill = asyncio.get_running_loop().create_task(
        env.om.kill_cancel_all(on_progress=progress.append)
    )
    for _ in range(100):
        if kill.done():
            break
        await env.paper.advance(0.5)
    assert kill.done()
    await kill
    assert await env.paper.adapter().get_open_orders() == []
    assert all(o.state == OrderState.CANCELLED for o in env.om.owned(1, live_only=False))
    assert any(p.state == "done" for p in progress)


async def test_a_place_with_an_unclear_answer_is_resolved_by_lookup(env: Env) -> None:
    await _book(env)
    env.paper.adapter().simulate_place_unknown(1)
    placed = await _place(env, price="99.990", size="1.000")
    assert placed.state == OrderState.PENDING  # answered "pending" at once
    await env.paper.advance(5)
    record = env.om.order(LI, "main", placed.client_id)
    assert record is not None and record.state == OrderState.RESTING  # from the stream / lookup


async def test_a_place_whose_paper_commit_may_have_landed_is_never_rejected(env: Env) -> None:
    # The paper commit of an accepted place is stored, but its answer is lost: the paper venue
    # halts. The order manager must hear "unknown" (never a definite "rejected" that frees the
    # rung while the order rests), and find the order once the paper venue has reloaded.
    await _book(env)
    env.store.lose_next_answers = 1
    placed = await _place(env, price="99.990", size="1.000")
    assert placed.state == OrderState.PENDING
    record = env.om.order(LI, "main", placed.client_id)
    assert record is not None
    assert (record.state, record.unknown_since is not None) == (OrderState.PENDING, True)
    assert LI in env.paper.broker.halted()
    await env.paper.advance(10)  # the reload comes 5 s later; then reconciliation and the lookup
    assert env.paper.broker.halted() == {}
    record = env.om.order(LI, "main", placed.client_id)
    assert record is not None and record.state == OrderState.RESTING
    assert record.venue_order_id == "paper-lighter-1"
    assert [o.client_id for o in await env.paper.adapter().get_open_orders()] == [placed.client_id]
    # The order manager never thought it closed: no "terminal but open" mismatch was raised.
    assert "reconcile_mismatch" not in env.paper.alerts.kinds()
