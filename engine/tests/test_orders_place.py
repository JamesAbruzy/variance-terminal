"""Place: the write-ahead protocol (Part 5 §6.4, D-118, D-131, D-120)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest
from helpers import query_db
from orders_fakes import (
    FakeTradingAdapter,
    OrderEnv,
    PermissiveRisk,
    build_order_manager,
    context_permit,
    intent,
    wait_for,
)

from app.core.config import Settings
from app.domain.enums import OrderState, TradingMode, VenueId
from app.orders.client_ids import ClientIdsExhausted, ClientIdsUnavailable
from app.orders.context import OrderContext
from app.orders.manager import (
    MSG_NOT_RECORDED,
    OrderManager,
    OrderRefused,
)
from app.orders.records import ManagedOrder
from app.orders.types import Priority, RequestKind
from app.venues.stubs import LighterStub

D = Decimal


@pytest.fixture
async def env(tmp_path: Path) -> OrderEnv:
    env = await build_order_manager(tmp_path / "orders.db")
    yield env  # type: ignore[misc]
    await env.close()


def _rows(env: OrderEnv) -> list[tuple[object, ...]]:
    return query_db(
        env.db_path, "SELECT client_id, state, grid_id, purpose, rung_index FROM orders"
    )


async def test_a_place_rests_and_is_recorded(env: OrderEnv) -> None:
    record = await env.om.place(intent(rung=4, grid_id=7))
    assert record.state == OrderState.RESTING
    assert record.client_id == "1"
    assert record.venue_order_id is not None
    assert record.owner.grid_id == 7 and record.owner.rung_index == 4
    assert _rows(env) == [("1", "resting", 7, "bid", 4)]
    assert env.adapter.submitted[0].client_id == "1"
    assert env.adapter.submitted[0].post_only is True
    assert env.risk.reservations == {}  # released once the record existed
    assert env.risk.released == [1]


async def test_the_row_is_committed_before_the_send(env: OrderEnv) -> None:
    env.adapter.script_place("block")
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    # _submit_order has been entered: the row is already in the database, pending.
    assert _rows(env) == [("1", "pending", 1, "bid", 0)]
    assert env.om.in_flight(VenueId.LIGHTER, "main") == 1
    env.adapter.release_block()
    record = await task
    assert record.state == OrderState.RESTING
    assert env.om.in_flight(VenueId.LIGHTER, "main") == 0


async def test_the_send_runs_inside_an_active_order_context(tmp_path: Path) -> None:
    adapter = FakeTradingAdapter.for_venue(VenueId.LIGHTER)(trading_permit=context_permit())
    env = await build_order_manager(tmp_path / "ctx.db", adapters={VenueId.LIGHTER: adapter})
    try:
        adapter.script_place("block")
        task = asyncio.create_task(env.om.place(intent(grid_id=3, rung=2)))
        await asyncio.wait_for(adapter.submit_entered.wait(), 5)
        context = adapter.submit_contexts[0]
        assert isinstance(context, OrderContext)
        assert context.owner.grid_id == 3 and context.owner.rung_index == 2
        assert env.om.is_active_call(context.call_id)
        adapter.release_block()
        await task
        assert not env.om.is_active_call(context.call_id)  # the call is over
    finally:
        await env.close()


@pytest.mark.parametrize(
    ("action", "state", "unknown"),
    [
        ("rest", OrderState.RESTING, False),
        ("accept", OrderState.PENDING, True),
        ("pending_absent", OrderState.PENDING, True),
        ("pending_rests", OrderState.PENDING, True),
        ("raise_absent", OrderState.PENDING, True),
        ("raise_rests", OrderState.PENDING, True),
        ("reject", OrderState.REJECTED, False),
        ("local", OrderState.REJECTED, False),
        ("rate_limited", OrderState.REJECTED, False),
        ("fill", OrderState.FILLED, False),
    ],
)
async def test_each_outcome_is_recorded_and_the_order_sent_exactly_once(
    env: OrderEnv, action: str, state: OrderState, unknown: bool
) -> None:
    env.adapter.script_place(action)
    record = await env.om.place(intent())
    assert record.state == state
    assert (record.unknown_since is not None) == unknown
    assert len(env.adapter.submitted) == 1
    # Nothing re-sends it later either (lookups may run, sends never).
    await env.advance(120)
    assert len(env.adapter.submitted) == 1


async def test_local_refusals_are_definite_rejections_with_their_reason(env: OrderEnv) -> None:
    env.adapter.script_place("local", "rate_limited")
    first = await env.om.place(intent(rung=0))
    second = await env.om.place(intent(rung=1))
    assert first.reject_reason == "local: Insufficient paper balance."
    assert second.reject_reason == "rate_limited"
    assert first.closed_at is not None


async def test_the_gate_refusing_locally_is_recorded_rejected(env: OrderEnv) -> None:
    # The base-class gate refuses before anything leaves (an unknown market).
    record = await env.om.place(intent(symbol="ETH-PERP"))
    assert record.state == OrderState.REJECTED
    assert record.reject_reason == "local: Unknown market ETH-PERP on lighter."
    assert env.adapter.submitted == []


async def test_a_venue_rejection_keeps_the_venues_reason(env: OrderEnv) -> None:
    env.adapter.script_place("reject")
    record = await env.om.place(intent())
    assert record.state == OrderState.REJECTED
    assert record.reject_reason == "post-only order would cross"


async def test_a_send_that_never_returns_becomes_unknown_at_the_deadline(env: OrderEnv) -> None:
    env.adapter.script_place("block")
    env.adapter.after_block = "rest"
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    await env.advance(14.9)
    assert not task.done()
    await env.advance(0.2)
    record = await task
    assert record.state == OrderState.PENDING  # returned at the deadline, as it was then
    await env.settle()
    current = env.om.order(VenueId.LIGHTER, "main", record.client_id)
    assert current is not None and current.unknown_since is not None
    assert env.om.in_flight(VenueId.LIGHTER, "main") == 1  # the send is NOT cancelled
    # Its late answer is still applied.
    env.adapter.release_block()
    await wait_for(lambda: _state(env, record) == OrderState.RESTING, env)
    current = env.om.order(VenueId.LIGHTER, "main", record.client_id)
    assert current is not None and current.unknown_since is None
    assert len(env.adapter.submitted) == 1
    assert env.om.in_flight(VenueId.LIGHTER, "main") == 0


def _state(env: OrderEnv, record: ManagedOrder) -> OrderState | None:
    current = env.om.order(record.venue, record.account, record.client_id)
    return current.state if current is not None else None


async def test_the_risk_engine_refuses_before_anything_is_written(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "risk.db", risk=PermissiveRisk(refuse="No."))
    try:
        with pytest.raises(OrderRefused) as exc:
            await env.om.place(intent())
        assert exc.value.reasons == ("No.",)
        assert _rows(env) == []
        assert env.adapter.submitted == []
        assert env.risk.reserves == 0
    finally:
        await env.close()


async def test_concurrent_places_at_a_limit_admit_exactly_the_allowed_number(
    tmp_path: Path,
) -> None:
    env = await build_order_manager(tmp_path / "limit.db", risk=PermissiveRisk(max_live=3))
    try:
        gate = env.om.gate((VenueId.LIGHTER, "main"))
        # Use up the engine's share (30 a minute on Lighter Standard), so every place passes the
        # first risk check (nothing is live yet) and then waits at the gate: the delay between
        # the read-only check and the reservation is where concurrent places could slip past.
        while gate.remaining() > 0:
            await gate.acquire(RequestKind.PLACE, Priority.ENTRY)
        tasks = [asyncio.create_task(env.om.place(intent(rung=i))) for i in range(10)]
        await env.settle()
        assert env.risk.checks == 10 and env.risk.reserves == 0
        await env.advance(61)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        placed = [r for r in results if isinstance(r, ManagedOrder)]
        refused = [r for r in results if isinstance(r, OrderRefused)]
        assert len(placed) == 3
        assert len(refused) == 7
        assert len(env.om.open_orders()) == 3
        assert len(env.adapter.submitted) == 3
        assert env.risk.reservations == {}
    finally:
        await env.close()


async def test_a_database_failure_refuses_the_order_and_sends_nothing(
    env: OrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = env.om.store((VenueId.LIGHTER, "main"))

    async def broken(*_args: object) -> int:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "insert_order", broken)
    with pytest.raises(OrderRefused) as exc:
        await env.om.place(intent())
    assert exc.value.reasons == (MSG_NOT_RECORDED,)
    assert env.adapter.submitted == []
    assert env.risk.reservations == {}  # released
    assert env.om.in_flight(VenueId.LIGHTER, "main") == 0


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ClientIdsExhausted("x"), "Client IDs for Lighter main are exhausted."),
        (ClientIdsUnavailable("x"), "Client IDs for Lighter main could not be reserved."),
    ],
)
async def test_client_id_problems_refuse_the_order(
    env: OrderEnv, monkeypatch: pytest.MonkeyPatch, error: Exception, message: str
) -> None:
    async def failing(*_args: object) -> str:
        raise error

    monkeypatch.setattr(env.om.allocator, "next", failing)
    with pytest.raises(OrderRefused) as exc:
        await env.om.place(intent())
    assert exc.value.reasons == (message,)
    assert env.adapter.submitted == [] and env.risk.reservations == {}


async def test_an_invalid_intent_is_refused_without_a_row(env: OrderEnv) -> None:
    with pytest.raises(OrderRefused, match="not valid"):
        await env.om.place(intent(price="-1"))
    assert _rows(env) == []


async def test_an_unknown_account_and_a_stopped_manager_refuse(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "acct.db")
    with pytest.raises(OrderRefused, match=r"No paper account for Lighter grid-sol."):
        await env.om.place(intent(account="grid-sol"))
    await env.close()
    with pytest.raises(OrderRefused, match="not running"):
        await env.om.place(intent())


async def test_a_real_adapter_is_refused_in_paper_mode(tmp_path: Path, env: OrderEnv) -> None:
    real = LighterStub(Settings(_env_file=None))
    with pytest.raises(ValueError, match="paper adapters only"):
        OrderManager(
            adapters={(VenueId.LIGHTER, "main"): real},
            sessionmaker=env.sessionmaker,
            clock=env.scheduler.now,
            scheduler=env.scheduler,
            mode=TradingMode.PAPER,
            risk=PermissiveRisk(),
            alerts=env.alerts,
        )


async def test_amends_are_refused_on_paper(env: OrderEnv) -> None:
    record = await env.om.place(intent())
    with pytest.raises(OrderRefused, match="amend_order is not supported"):
        await env.om.amend(record, price=D("99.00"))
    current = env.om.order(VenueId.LIGHTER, "main", record.client_id)
    assert current is not None and current.price == D("100.00")
    assert current.amend_unconfirmed is False


async def test_places_on_two_venues_have_their_own_counters(tmp_path: Path) -> None:
    env = await build_order_manager(
        tmp_path / "two.db", venues=(VenueId.LIGHTER, VenueId.HYPERLIQUID)
    )
    try:
        lighter = await env.om.place(intent(venue=VenueId.LIGHTER))
        hyper = await env.om.place(intent(venue=VenueId.HYPERLIQUID))
        assert (lighter.client_id, hyper.client_id) == ("1", "1")
        assert hyper.venue_client_id == "0x" + "0" * 31 + "1"
        assert len(env.om.open_orders()) == 2
        assert [r.venue for r in env.om.open_orders(venue=VenueId.HYPERLIQUID)] == [
            VenueId.HYPERLIQUID
        ]
    finally:
        await env.close()


async def test_a_place_cancelled_during_the_insert_never_sends_and_resolves(
    env: OrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = env.om.store((VenueId.LIGHTER, "main"))
    original = store.insert_order
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_insert(session: object, order: ManagedOrder) -> int:
        entered.set()
        await release.wait()
        return await original(session, order)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "insert_order", slow_insert)
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()  # the runner stopped waiting while the row was being written
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await wait_for(lambda: env.om.order(VenueId.LIGHTER, "main", "1") is not None, env)
    await env.settle()
    record = env.om.order(VenueId.LIGHTER, "main", "1")
    assert record is not None and record.state == OrderState.PENDING
    assert record.unknown_since is not None  # resolvable, not stuck
    assert env.adapter.submitted == []  # never sent
    await env.advance(50)
    record = env.om.order(VenueId.LIGHTER, "main", "1")
    assert record is not None and record.state == OrderState.REJECTED
    assert env.adapter.submitted == []
