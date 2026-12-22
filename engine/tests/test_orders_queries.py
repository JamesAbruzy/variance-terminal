"""Database reads for the API (Part 5 §6.12) and the amend path (§6.6, Phase 5)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import pytest
from orders_fakes import (
    T0,
    FakeTradingAdapter,
    OrderEnv,
    build_order_manager,
    intent,
    wait_for,
)

from app.core.scheduler import VirtualScheduler
from app.domain.enums import OrderState, VenueId
from app.domain.models import MarketMeta, Order
from app.orders.manager import OrderManagerConfig, OrderRefused
from app.orders.queries import mismatches, recent_fills, recent_orders, reconcile_runs
from app.orders.records import ManagedOrder
from app.venues.base import AmendOutcomeUnknown, OrderRejectedLocally

D = Decimal
LIGHTER = VenueId.LIGHTER


@pytest.fixture
async def env(tmp_path: Path) -> OrderEnv:
    env = await build_order_manager(
        tmp_path / "queries.db",
        venues=(LIGHTER, VenueId.BINANCE),
        config=OrderManagerConfig(reconcile_interval_s=100_000),
    )
    yield env  # type: ignore[misc]
    await env.close()


async def test_recent_orders_open_and_recent_newest_first(env: OrderEnv) -> None:
    await env.om.place(intent(grid_id=1, rung=0))
    env.adapters[LIGHTER].script_place("reject")
    await env.om.place(intent(grid_id=1, rung=1))
    await env.om.place(intent(grid_id=2, rung=0, venue=VenueId.BINANCE))
    open_orders = await recent_orders(env.sessionmaker, state="open")
    assert [(o.venue, o.client_id) for o in open_orders] == [
        (VenueId.BINANCE, "1"),
        (LIGHTER, "1"),
    ]
    recent = await recent_orders(env.sessionmaker, state="recent")
    assert [o.state for o in recent] == [
        OrderState.RESTING,
        OrderState.REJECTED,
        OrderState.RESTING,
    ]
    assert len(await recent_orders(env.sessionmaker, state="recent", venue=LIGHTER)) == 2
    assert len(await recent_orders(env.sessionmaker, state="recent", grid_id=2)) == 1
    assert len(await recent_orders(env.sessionmaker, state="recent", limit=1)) == 1
    assert len(await recent_orders(env.sessionmaker, state="recent", limit=0)) == 1  # at least 1
    with pytest.raises(ValueError):
        await recent_orders(env.sessionmaker, state="closed")  # type: ignore[arg-type]


async def test_recent_fills_newest_first_with_filters(env: OrderEnv) -> None:
    lighter = env.adapters[LIGHTER]
    placed = await env.om.place(intent(grid_id=3))
    await lighter.fill(placed.client_id, D("0.050"), emit=True)
    await env.advance(1)
    await lighter.fill(placed.client_id, D("0.050"), emit=True)
    await env.settle()
    fills = await recent_fills(env.sessionmaker)
    assert len(fills) == 2 and fills[0].ts > fills[1].ts
    assert all(f.owner is not None and f.owner.grid_id == 3 for f in fills)
    assert await recent_fills(env.sessionmaker, grid_id=4) == []
    assert await recent_fills(env.sessionmaker, venue=VenueId.BINANCE) == []
    assert len(await recent_fills(env.sessionmaker, limit=1)) == 1


async def test_runs_and_mismatches(env: OrderEnv) -> None:
    lighter = env.adapters[LIGHTER]
    placed = await env.om.place(intent())
    foreign = lighter.venue_orders[placed.client_id].evolve(
        client_id=None, venue_client_id="web-1", venue_order_id="hand"
    )
    lighter.foreign_orders.append(foreign)
    await env.advance(1)
    await env.om.reconcile(LIGHTER, "main", "manual")
    runs = await reconcile_runs(env.sessionmaker)
    assert runs[0].trigger == "manual" and runs[0].ok is True and runs[0].mismatch_count == 1
    assert {r.trigger for r in runs} >= {"boot", "manual"}
    open_ones = await mismatches(env.sessionmaker, open_only=True)
    assert [(m.kind, m.severity, m.key) for m in open_ones] == [
        ("foreign_order", "warning", "foreign_order:hand")
    ]
    lighter.foreign_orders.clear()
    await env.advance(1)
    await env.om.reconcile(LIGHTER, "main", "manual")
    assert await mismatches(env.sessionmaker, open_only=True) == []
    every = await mismatches(env.sessionmaker, open_only=False)
    assert len(every) == 1 and every[0].resolved_at is not None


# --------------------------------------------------------------------------- amend (Phase 5)


class AmendingAdapter(FakeTradingAdapter):
    """A venue that supports amends; the next answer is scripted."""

    venue_id: ClassVar[VenueId] = LIGHTER
    supports_amend = True

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.amend_answer: str = "ok"

    async def _submit_amend(
        self, order: Order, *, price: Decimal | None, size: Decimal | None, meta: MarketMeta
    ) -> Order:
        assert order.client_id is not None
        if self.amend_answer == "unknown":
            raise AmendOutcomeUnknown(order, "timeout")
        if self.amend_answer == "refused":
            raise OrderRejectedLocally(["Insufficient paper balance."])
        current = self.venue_orders[order.client_id]
        updated = current.evolve(
            price=price if price is not None else current.price,
            size=size if size is not None else current.size,
            updated_at=self.clock(),
        )
        self.venue_orders[order.client_id] = updated
        return updated


async def _amend_env(tmp_path: Path) -> tuple[OrderEnv, AmendingAdapter]:
    scheduler = VirtualScheduler(T0)
    adapter = AmendingAdapter(clock=scheduler.now)
    env = await build_order_manager(
        tmp_path / "amend.db",
        adapters={LIGHTER: adapter},
        scheduler=scheduler,
        config=OrderManagerConfig(reconcile_interval_s=100_000),
    )
    return env, adapter


def _record(env: OrderEnv) -> ManagedOrder:
    record = env.om.order(LIGHTER, "main", "1")
    assert record is not None
    return record


async def test_an_amend_applies_the_new_price(tmp_path: Path) -> None:
    env, _adapter = await _amend_env(tmp_path)
    try:
        placed = await env.om.place(intent())
        await env.advance(1)
        updated = await env.om.amend(placed, price=D("99.50"))
        assert updated.price == D("99.50") and updated.state == OrderState.RESTING
    finally:
        await env.close()


async def test_an_unclear_amend_is_never_re_sent_and_is_looked_up(tmp_path: Path) -> None:
    env, adapter = await _amend_env(tmp_path)
    try:
        placed = await env.om.place(intent())
        adapter.amend_answer = "unknown"
        record = await env.om.amend(placed, price=D("99.50"))
        assert record.amend_unconfirmed is True
        await wait_for(lambda: placed.client_id in adapter.lookups, env)
        assert _record(env).amend_unconfirmed is True
    finally:
        await env.close()


async def test_a_refused_amend_raises_order_refused(tmp_path: Path) -> None:
    env, adapter = await _amend_env(tmp_path)
    try:
        placed = await env.om.place(intent())
        adapter.amend_answer = "refused"
        with pytest.raises(OrderRefused, match="Insufficient paper balance"):
            await env.om.amend(placed, price=D("99.50"))
        assert _record(env).price == D("100.00")
    finally:
        await env.close()
