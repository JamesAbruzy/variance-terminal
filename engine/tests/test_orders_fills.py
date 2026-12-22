"""Own-order streams, fills and attribution, late attribution included (Part 5 §6.7, D-112)."""

from __future__ import annotations

import asyncio
import itertools
from decimal import Decimal
from pathlib import Path

import pytest
from helpers import query_db
from orders_fakes import OrderEnv, build_order_manager, intent, wait_for

from app.domain.enums import OrderState, VenueId
from app.domain.models import Fill
from app.orders.records import ManagedOrder

D = Decimal
LIGHTER = VenueId.LIGHTER


@pytest.fixture
async def env(tmp_path: Path) -> OrderEnv:
    env = await build_order_manager(tmp_path / "fills.db")
    yield env  # type: ignore[misc]
    await env.close()


def _record(env: OrderEnv, client_id: str) -> ManagedOrder:
    record = env.om.order(LIGHTER, "main", client_id)
    assert record is not None
    return record


def _fill_rows(env: OrderEnv) -> list[tuple[object, ...]]:
    return query_db(
        env.db_path,
        "SELECT fill_id, client_id, grid_id, purpose, rung_index, order_row_id, size FROM fills "
        "ORDER BY id",
    )


async def test_a_stream_fill_is_attributed_by_client_id(env: OrderEnv) -> None:
    placed = await env.om.place(intent(grid_id=4, rung=2))
    fill, _update = await env.adapter.fill(placed.client_id, D("0.050"), emit=True)
    await env.settle()
    assert _fill_rows(env) == [(fill.fill_id, "1", 4, "bid", 2, placed.row_id, "0.050")]
    (stored,) = env.listener.fills
    assert stored.owner is not None and stored.owner.grid_id == 4
    assert stored.order_row_id == placed.row_id
    assert stored.attributed_at is not None
    record = _record(env, placed.client_id)
    assert record.state == OrderState.PARTIALLY_FILLED
    assert record.filled_size == D("0.050")


async def test_the_paper_order_fill_then_order_update_is_delivered_in_that_order(
    env: OrderEnv,
) -> None:
    placed = await env.om.place(intent())
    env.listener.events.clear()
    await env.adapter.fill(placed.client_id, D("0.200"), emit=True)
    await env.settle()
    assert env.listener.events == [f"fill:{env.listener.fills[0].fill_id}", "order:1:filled"]


async def test_an_order_update_before_its_fill_is_fine_too(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    fill, update = await env.adapter.fill(placed.client_id, D("0.200"), emit=False)
    await env.adapter.emit_order(update)  # Phase 5 venues may send the order update first
    await env.settle()
    assert _record(env, placed.client_id).state == OrderState.FILLED
    assert env.listener.fills == []
    await env.adapter.emit_fill(fill)
    await env.settle()
    assert len(env.listener.fills) == 1
    assert env.listener.fills[0].owner is not None


async def test_filled_size_comes_from_the_order_never_from_summing_fills(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    fill, _update = await env.adapter.fill(placed.client_id, D("0.050"), emit=False)
    await env.adapter.emit_fill(fill)
    await env.settle()
    record = _record(env, placed.client_id)
    assert record.state == OrderState.RESTING  # no order update yet
    assert record.filled_size == 0


async def test_a_duplicate_fill_is_ignored_silently(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    fill, _update = await env.adapter.fill(placed.client_id, D("0.050"), emit=True)
    await env.adapter.emit_fill(fill)
    await env.adapter.emit_fill(fill)
    await env.settle()
    assert len(_fill_rows(env)) == 1
    assert len(env.listener.fills) == 1
    assert env.om.anomalies == 0


async def test_a_fill_carrying_only_the_venue_order_id_is_attributed(env: OrderEnv) -> None:
    # Hyperliquid fills carry only "oid".
    placed = await env.om.place(intent(grid_id=9))
    fill = env.adapter.make_fill(placed.client_id, D("0.010"), with_client_id=False)
    assert fill.client_id is None and fill.venue_order_id == placed.venue_order_id
    await env.adapter.emit_fill(fill)
    await env.settle()
    (stored,) = env.listener.fills
    assert stored.owner is not None and stored.owner.grid_id == 9


async def test_a_fill_before_the_place_answer_is_attributed_late(env: OrderEnv) -> None:
    # The fill arrives before we know the order's venue id: stored owner-less and not reported;
    # when the place answer brings the venue id, the same transaction attributes it.
    env.adapter.script_place("block")
    env.adapter._seq = itertools.count(99)
    task = asyncio.create_task(env.om.place(intent(grid_id=5, rung=3)))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    early = Fill(
        fill_id="early-1",
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side="buy",  # type: ignore[arg-type]
        price=D("100.00"),
        size=D("0.200"),
        fee=D("0"),
        fee_asset="USDC",
        liquidity="maker",  # type: ignore[arg-type]
        venue_order_id="v99",
        ts=env.scheduler.now(),
    )
    await env.adapter.emit_fill(early)
    await env.settle()
    assert _fill_rows(env) == [("early-1", None, None, None, None, None, "0.200")]
    assert env.listener.fills == []  # not reported yet
    env.adapter.release_block()
    record = await task
    assert record.venue_order_id == "v99"
    await env.settle()
    assert _fill_rows(env) == [("early-1", "1", 5, "bid", 3, record.row_id, "0.200")]
    (late,) = env.listener.fills
    assert late.fill_id == "early-1" and late.owner is not None and late.owner.rung_index == 3


async def test_a_fill_before_both_the_order_update_and_the_place_answer(env: OrderEnv) -> None:
    env.adapter.script_place("block")
    env.adapter.after_block = "fill"
    env.adapter._seq = itertools.count(50)
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    early = Fill(
        fill_id="first",
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side="buy",  # type: ignore[arg-type]
        price=D("100.00"),
        size=D("0.200"),
        fee=D("0"),
        fee_asset="USDC",
        liquidity="maker",  # type: ignore[arg-type]
        client_id="1",
        ts=env.scheduler.now(),
    )
    await env.adapter.emit_fill(early)  # carries our client id: attributed at once
    await env.settle()
    assert len(env.listener.fills) == 1
    env.adapter.release_block()
    record = await task
    assert record.state == OrderState.FILLED
    await wait_for(lambda: _record(env, "1").state == OrderState.FILLED, env)


async def test_a_fill_of_no_order_of_ours_stays_ownerless(env: OrderEnv) -> None:
    foreign = Fill(
        fill_id="hand-typed",
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side="sell",  # type: ignore[arg-type]
        price=D("100.00"),
        size=D("1.000"),
        fee=D("0"),
        fee_asset="USDC",
        liquidity="taker",  # type: ignore[arg-type]
        venue_order_id="someone-else",
        ts=env.scheduler.now(),
    )
    await env.adapter.emit_fill(foreign)
    await env.settle()
    assert _fill_rows(env) == [("hand-typed", None, None, None, None, None, "1.000")]
    assert env.listener.fills == []


async def test_a_fill_for_another_account_is_an_anomaly(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    fill = env.adapter.make_fill(placed.client_id, D("0.010")).evolve(account="grid-sol")
    await env.adapter.emit_fill(fill)
    await env.settle()
    assert _fill_rows(env) == []
    assert env.om.anomalies == 1


async def test_stream_updates_of_foreign_orders_count_for_the_caps(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    foreign = env.adapter.venue_orders[placed.client_id].evolve(
        client_id=None, venue_client_id="web-123", venue_order_id="x1"
    )
    await env.adapter.emit_order(foreign)
    await env.settle()
    assert env.om.foreign_open_count(LIGHTER, "main") == 1
    assert env.om.foreign_open_count(LIGHTER, "main", "SOL-PERP") == 1
    assert env.om.foreign_open_count(LIGHTER, "main", "ETH-PERP") == 0
    await env.adapter.emit_order(foreign.evolve(state="cancelled"))
    await env.settle()
    assert env.om.foreign_open_count(LIGHTER, "main") == 0
    assert _record(env, placed.client_id).state == OrderState.RESTING  # ours untouched
