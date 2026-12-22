"""The account worker: one writer per record (Part 5 §6.2, D-129), listeners (§6.11)."""

from __future__ import annotations

import asyncio
import dataclasses
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from helpers import query_db
from orders_fakes import (
    T0,
    FakeTradingAdapter,
    OrderEnv,
    RecordingListener,
    build_order_manager,
    crash_order_manager,
    intent,
    wait_for,
)

from app.core.scheduler import VirtualScheduler
from app.domain.enums import OrderState, VenueId
from app.domain.models import MarketMeta, Order, OrderRequest
from app.orders.context import CURRENT_ORDER_CONTEXT, order_context
from app.orders.kill import KillProgress
from app.orders.manager import MSG_NOT_RECORDED, OrderManagerConfig, OrderRefused
from app.orders.records import FillRecord, ManagedOrder
from app.orders.types import OrderOwner, OrderPurpose
from app.orders.worker import (
    REJECT_REASON_UNSENT,
    InsertPending,
    Job,
    MarkUnknown,
    ReconcileInsertFill,
    RejectUnsent,
    StreamFill,
    StreamOrder,
)
from app.venues.errors import VenueRateLimited

D = Decimal
LIGHTER = VenueId.LIGHTER
KEY = (LIGHTER, "main")


@pytest.fixture
async def env(tmp_path: Path) -> OrderEnv:
    env = await build_order_manager(
        tmp_path / "worker.db", config=OrderManagerConfig(reconcile_interval_s=100_000)
    )
    yield env  # type: ignore[misc]
    await env.close()


def _record(env: OrderEnv, client_id: str = "1") -> ManagedOrder:
    record = env.om.order(LIGHTER, "main", client_id)
    assert record is not None
    return record


async def test_a_failing_commit_blocks_the_account_and_retries_in_place(
    env: OrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    placed = await env.om.place(intent())
    store = env.om.store(KEY)
    original = store.update_order
    failures = {"left": 4}

    async def flaky(session: Any, order: ManagedOrder) -> None:
        if failures["left"] > 0:
            failures["left"] -= 1
            raise RuntimeError("database is locked")
        await original(session, order)

    monkeypatch.setattr(store, "update_order", flaky)
    _fill, partial = await env.adapter.fill(placed.client_id, D("0.050"), emit=False)
    await env.adapter.emit_order(partial)
    _fill2, filled = await env.adapter.fill(placed.client_id, D("0.150"), emit=False)
    await env.adapter.emit_order(filled)
    await env.settle()
    # Nothing is applied while the first update cannot be stored, not even the later one.
    assert _record(env).state == OrderState.RESTING
    assert "order_store_failed" not in env.alerts.kinds()
    await env.advance(1)
    await env.advance(1)
    assert _record(env).state == OrderState.RESTING
    assert env.alerts.kinds().count("order_store_failed") == 1  # after the 3rd failure
    await env.advance(1)
    await env.advance(1)
    await wait_for(lambda: _record(env).state == OrderState.FILLED, env)
    # Applied in arrival order: partially filled, then filled.
    states = [o.state for o, _ in env.listener.orders if o.client_id == placed.client_id]
    assert states[-2:] == [OrderState.PARTIALLY_FILLED, OrderState.FILLED]
    assert query_db(env.db_path, "SELECT state, filled_size FROM orders") == [("filled", "0.200")]
    assert env.om.workers()[KEY].store_failures == 4
    assert env.alerts.kinds().count("order_store_failed") == 1


async def test_every_job_bumps_the_sequence_and_stamps_what_it_changed(env: OrderEnv) -> None:
    worker = env.om.workers()[KEY]
    first = await env.om.place(intent(rung=0))
    second = await env.om.place(intent(rung=1))
    seq = worker.event_seq
    assert _record(env, second.client_id).event_seq == seq
    assert _record(env, first.client_id).event_seq < seq
    await env.adapter.fill(first.client_id, D("0.010"), emit=True)
    await env.settle()
    assert worker.event_seq > seq
    assert _record(env, first.client_id).event_seq == worker.event_seq
    assert _record(env, second.client_id).event_seq == seq  # untouched
    # A duplicate changes nothing, so the sequence does not move.
    current = worker.event_seq
    await env.adapter.emit_order(env.adapter.venue_orders[first.client_id])
    await env.settle()
    assert worker.event_seq == current


async def test_closed_records_beyond_the_limit_leave_memory(tmp_path: Path) -> None:
    env = await build_order_manager(
        tmp_path / "evict.db",
        config=OrderManagerConfig(closed_kept_in_memory=2, reconcile_interval_s=100_000),
    )
    try:
        env.adapter.script_place("reject", "reject", "reject", "rest")
        for rung in range(4):
            await env.om.place(intent(rung=rung))
        worker = env.om.workers()[KEY]
        assert {r.client_id for r in worker.records()} == {"2", "3", "4"}
        assert env.om.order(LIGHTER, "main", "1") is None  # still in the database
        assert len(query_db(env.db_path, "SELECT id FROM orders")) == 4
        # A late update of an evicted order is still found (in the database) and merged.
        await env.adapter.emit_order(env.adapter.venue_orders["1"])
        await env.settle()
        assert env.om.anomalies == 0
    finally:
        await env.close()


async def test_jobs_never_run_inside_an_order_context(env: OrderEnv) -> None:
    worker = env.om.workers()[KEY]
    owner = OrderOwner(grid_id=1, purpose=OrderPurpose.BID, ladder_epoch=0, rung_index=0)
    seen: list[object] = []

    class Spy(RecordingListener):
        def on_order(self, order: ManagedOrder, previous: OrderState | None) -> None:
            seen.append(CURRENT_ORDER_CONTEXT.get())

    env.om.add_listener(Spy())
    with order_context(owner, 99):
        await worker.run(MarkUnknown(row_ids=()))  # processed by the worker's own task
    await env.om.place(intent())
    assert seen and all(context is None for context in seen)


async def test_a_raising_listener_never_stops_delivery(env: OrderEnv) -> None:
    class Broken(RecordingListener):
        def on_order(self, order: ManagedOrder, previous: OrderState | None) -> None:
            raise RuntimeError("listener bug")

        def on_fill(self, fill: FillRecord) -> None:
            raise RuntimeError("listener bug")

    env.om.add_listener(Broken())
    owner_events = RecordingListener()
    env.om.register_owner(1, owner_events)
    placed = await env.om.place(intent(grid_id=1))
    await env.adapter.fill(placed.client_id, D("0.200"), emit=True)
    await env.settle()
    assert [o.state for o, _ in owner_events.orders][-1] == OrderState.FILLED
    assert len(owner_events.fills) == 1
    assert len(env.listener.fills) == 1
    env.om.unregister_owner(1)
    env.om.remove_listener(env.listener)


async def test_owner_routing_delivers_only_that_grids_events(env: OrderEnv) -> None:
    one, two = RecordingListener(), RecordingListener()
    env.om.register_owner(1, one)
    env.om.register_owner(2, two)
    await env.om.place(intent(grid_id=1, rung=0))
    await env.om.place(intent(grid_id=2, rung=0))
    assert {o.owner.grid_id for o, _ in one.orders} == {1}
    assert {o.owner.grid_id for o, _ in two.orders} == {2}
    # The first notification of a new record carries previous=None.
    assert one.orders[0][1] is None
    report = await env.om.reconcile(LIGHTER, "main", "manual")
    assert one.reports[-1] == report and two.reports[-1] == report


async def test_the_worker_reports_idle_only_when_nothing_is_queued(env: OrderEnv) -> None:
    worker = env.om.workers()[KEY]
    assert worker.idle()
    future = worker.enqueue(MarkUnknown(row_ids=()))
    assert not worker.idle()
    await future
    await env.settle()
    assert worker.idle()


async def test_a_duplicate_update_is_a_noop_and_starts_no_reconciliation(env: OrderEnv) -> None:
    placed = await env.om.place(intent())
    runs = query_db(env.db_path, "SELECT COUNT(*) FROM reconcile_runs")[0][0]
    resting = env.adapter.venue_orders[placed.client_id]
    for _ in range(3):
        await env.adapter.emit_order(resting)
    await env.settle()
    assert env.om.anomalies == 0
    assert query_db(env.db_path, "SELECT COUNT(*) FROM reconcile_runs")[0][0] == runs


async def test_a_late_resting_answer_after_a_streamed_fill_is_stale(env: OrderEnv) -> None:
    # The stream says filled before the place call returns its (older) "resting" answer: the
    # answer is merged like any venue update and the record stays filled.
    env.adapter.script_place("block")
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    request = env.adapter.submitted[0]
    resting = env.adapter._venue_order(request, OrderState.RESTING)
    env.adapter.set_order(resting)
    fill, filled = await env.adapter.fill(request.client_id, request.size, emit=False)
    await env.adapter.emit_fill(fill)
    await env.adapter.emit_order(filled)
    await env.settle()
    assert _record(env).state == OrderState.FILLED
    # The blocked send now answers with the order as it was when the venue took it.
    env.adapter.after_block = "rest"
    env.adapter.venue_orders.pop(request.client_id)
    env.adapter.release_block()
    record = await task
    assert record.state == OrderState.FILLED
    assert env.om.stale_updates >= 1
    assert env.om.anomalies == 0


# --------------------------------------------------------------------------- a definite "nothing
# was sent" error for an order the venue already showed (review finding): unknown, not stuck.


class _AcceptedThenRateLimited(FakeTradingAdapter.for_venue(LIGHTER)):  # type: ignore[misc]
    """The account stream shows the order accepted (pending, with a venue order id); the venue
    then drops it, and the place call itself answers "rate limited" (nothing sent): the two
    answers disagree."""

    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        self.submitted.append(request)
        await self.emit_order(self._venue_order(request, OrderState.PENDING))
        self.venue_orders.pop(request.client_id, None)
        raise VenueRateLimited(1.0, venue=self.venue_id)


async def test_a_refusal_after_the_venue_showed_the_order_is_unknown_and_resolves(
    tmp_path: Path,
) -> None:
    scheduler = VirtualScheduler(T0)
    adapter = _AcceptedThenRateLimited(clock=scheduler.now)
    env = await build_order_manager(
        tmp_path / "contradict.db",
        scheduler=scheduler,
        adapters={LIGHTER: adapter},
        config=OrderManagerConfig(reconcile_interval_s=20),
    )
    try:
        placed = await env.om.place(intent(grid_id=3, rung=1))
        # Pending with venue information: never "rejected" (the venue did see it) and never
        # an ordinary pending order that nothing resolves.
        assert placed.state == OrderState.PENDING
        assert placed.venue_order_id is not None
        assert placed.unknown_since == T0
        assert env.om.anomalies == 1
        progress: list[KillProgress] = []
        kill = asyncio.create_task(env.om.kill_cancel_all(on_progress=progress.append))
        for _ in range(90):
            await env.advance(1)
            if kill.done():
                break
        await asyncio.wait_for(kill, 5)
        record = _record(env, placed.client_id)
        assert record.state == OrderState.REJECTED
        assert record.reject_reason is not None
        assert "not found at the venue" in record.reject_reason
        assert adapter.lookups  # the unknown-outcome resolver looked it up
        kinds = query_db(env.db_path, "SELECT kind FROM reconcile_mismatches")
        assert ("pending_absent",) in kinds
        assert progress[-1].state == "done"
        assert len(adapter.submitted) == 1  # never re-sent
    finally:
        await env.close()


class _AnswersNothing(FakeTradingAdapter.for_venue(LIGHTER)):  # type: ignore[misc]
    """A broken adapter: its send ends with neither an order nor an error."""

    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        self.submitted.append(request)
        return None  # type: ignore[return-value]


async def test_a_send_that_answers_nothing_is_unknown_and_resolves(tmp_path: Path) -> None:
    # Review round 2: an ordinary pending order after its send ended is never resolved by
    # anything (the rung and the kill switch would wait for ever); unclear means unknown.
    scheduler = VirtualScheduler(T0)
    adapter = _AnswersNothing(clock=scheduler.now)
    env = await build_order_manager(
        tmp_path / "nothing.db", scheduler=scheduler, adapters={LIGHTER: adapter}
    )
    try:
        placed = await env.om.place(intent())
        assert placed.state == OrderState.PENDING
        assert placed.unknown_since == T0
        await env.advance(50)
        record = _record(env, placed.client_id)
        assert record.state == OrderState.REJECTED  # absent after its grace
        assert adapter.lookups
        assert len(adapter.submitted) == 1
    finally:
        await env.close()


# --------------------------------------------------------------------------- a commit that LANDED
# but reported an error (a lost COMMIT acknowledgement; review finding): the retry must still
# deliver the fill to its owner, exactly once.


def _lose_the_first_ack(env: OrderEnv, job_type: type[Job]) -> dict[str, int]:
    """The first commit of a ``job_type`` job lands, then the driver reports an error."""
    worker = env.om.workers()[KEY]
    original = worker._process
    seen = {"attempts": 0}

    async def flaky(job: Job) -> Any:
        outcome = await original(job)  # committed
        if isinstance(job, job_type):
            seen["attempts"] += 1
            if seen["attempts"] == 1:
                raise ConnectionResetError("connection lost while acknowledging COMMIT")
        return outcome

    worker._process = flaky  # type: ignore[method-assign]
    return seen


async def test_a_stream_fill_whose_commit_landed_but_failed_is_still_delivered_once(
    env: OrderEnv,
) -> None:
    owner_events = RecordingListener()
    env.om.register_owner(1, owner_events)
    placed = await env.om.place(intent())
    seen = _lose_the_first_ack(env, StreamFill)
    fill, _filled = await env.adapter.fill(placed.client_id, D("0.050"), emit=False)
    await env.adapter.emit_fill(fill)
    await env.settle()
    assert seen["attempts"] == 1  # the retry waits a second
    assert owner_events.fills == []
    await env.advance(1.1)
    assert seen["attempts"] == 2
    assert [f.fill_id for f in owner_events.fills] == [fill.fill_id]  # delivered by the retry
    assert owner_events.fills[0].owner is not None
    assert owner_events.fills[0].order_row_id == placed.row_id
    assert query_db(env.db_path, "SELECT COUNT(*) FROM fills")[0][0] == 1
    # A real duplicate later (the stream repeats itself) is still ignored silently.
    await env.adapter.emit_fill(fill)
    await env.settle()
    assert len(owner_events.fills) == 1


async def test_a_reconciliation_fill_whose_commit_landed_but_failed_is_still_delivered(
    env: OrderEnv,
) -> None:
    owner_events = RecordingListener()
    env.om.register_owner(1, owner_events)
    placed = await env.om.place(intent())
    await env.adapter.fill(placed.client_id, D("0.050"), emit=False)  # no stream news
    seen = _lose_the_first_ack(env, ReconcileInsertFill)
    task = asyncio.create_task(env.om.reconcile(LIGHTER, "main", "manual"))
    await env.settle()
    await env.advance(1.1)
    report = await asyncio.wait_for(task, 5)
    assert seen["attempts"] == 2
    assert len(owner_events.fills) == 1 and owner_events.fills[0].owner is not None
    assert "missed_fill" in [m.kind for m in report.mismatches]  # still reported as missed
    assert query_db(env.db_path, "SELECT COUNT(*) FROM fills")[0][0] == 1


async def test_a_late_attribution_whose_commit_landed_but_failed_is_still_delivered(
    env: OrderEnv,
) -> None:
    # The fill arrives first, with only the venue order id (owner-less); a stream update then
    # gives the record that id and attributes the fill in the same transaction, whose commit
    # landed but reported an error.
    owner_events = RecordingListener()
    env.om.register_owner(1, owner_events)
    env.adapter.script_place("block")  # the place answer has not come back yet
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
    request = env.adapter.submitted[0]
    resting = env.adapter._venue_order(request, OrderState.RESTING)
    env.adapter.set_order(resting)
    fill, _ = await env.adapter.fill(request.client_id, D("0.050"), emit=False)
    bare = fill.model_copy(update={"client_id": None, "venue_client_id": None})
    await env.adapter.emit_fill(bare)
    await env.settle()
    assert query_db(env.db_path, "SELECT grid_id FROM fills") == [(None,)]  # owner-less yet
    seen = _lose_the_first_ack(env, StreamOrder)
    await env.adapter.emit_order(resting)
    await env.settle()
    assert owner_events.fills == []
    await env.advance(1.1)
    assert seen["attempts"] == 2
    assert [f.fill_id for f in owner_events.fills] == [fill.fill_id]
    assert query_db(env.db_path, "SELECT grid_id FROM fills") == [(1,)]
    assert _record(env, request.client_id).venue_order_id == resting.venue_order_id
    env.adapter.release_block()
    await asyncio.wait_for(task, 5)
    assert len(owner_events.fills) == 1


# --------------------------------------------------------------------------- an InsertPending whose
# commit LANDED but reported an error (Phase 4 review, round 2). ``place()`` refused the order and
# sent nothing, but the row exists: left alone it is a "ghost" pending row the database views
# count, and the next boot would load it as an unknown order next to the rung's real one.


def _orders(env: OrderEnv) -> list[tuple[Any, ...]]:
    return query_db(env.db_path, "SELECT client_id, state, reject_reason FROM orders ORDER BY id")


async def test_an_insert_whose_commit_landed_but_failed_is_recorded_rejected(
    tmp_path: Path,
) -> None:
    db = tmp_path / "ghost.db"
    config = OrderManagerConfig(reconcile_interval_s=100_000)
    env = await build_order_manager(db, config=config)
    owner_events = RecordingListener()
    env.om.register_owner(1, owner_events)
    seen = _lose_the_first_ack(env, InsertPending)
    with pytest.raises(OrderRefused) as exc:
        await env.om.place(intent(rung=1))
    assert exc.value.reasons == (MSG_NOT_RECORDED,)
    await env.settle()
    assert seen["attempts"] == 1  # an insert is never retried
    assert env.adapter.submitted == []  # nothing was sent
    # The landed row is settled at once: rejected, in memory, nothing live.
    assert _orders(env) == [("1", "rejected", REJECT_REASON_UNSENT)]
    ghost = _record(env, "1")
    assert ghost.state == OrderState.REJECTED
    assert ghost.reject_reason == REJECT_REASON_UNSENT
    assert ghost.unknown_since is None
    assert ghost.closed_at == env.scheduler.now()
    assert env.om.open_orders() == []
    # Its owner hears about it like any other record that closed.
    assert [(o.client_id, o.state, prev) for o, prev in owner_events.orders] == [
        ("1", OrderState.REJECTED, OrderState.PENDING)
    ]
    # The runner bids the rung again; that order rests, and a restart finds ONE live order.
    placed = await env.om.place(intent(rung=1))
    assert (placed.client_id, placed.state) == ("2", OrderState.RESTING)
    await crash_order_manager(env)
    restarted = await build_order_manager(
        db, adapters={LIGHTER: env.adapter}, create=False, config=config
    )
    try:
        assert [(r.client_id, r.state) for r in restarted.om.open_orders()] == [
            ("2", OrderState.RESTING)
        ]
        assert _record(restarted, "1").state == OrderState.REJECTED
        assert len(env.adapter.submitted) == 1
    finally:
        await restarted.close()


async def test_a_landed_insert_is_settled_before_any_later_job_while_the_database_fails(
    env: OrderEnv,
) -> None:
    worker = env.om.workers()[KEY]
    original = worker._process
    counts = {"inserts": 0, "settles": 0}

    async def flaky(job: Job) -> Any:
        if isinstance(job, RejectUnsent):
            counts["settles"] += 1
            if counts["settles"] <= 3:
                raise ConnectionRefusedError("the database is restarting")
            return await original(job)
        outcome = await original(job)
        if isinstance(job, InsertPending):
            counts["inserts"] += 1
            if counts["inserts"] == 1:
                raise ConnectionResetError("connection lost while acknowledging COMMIT")
        return outcome

    worker._process = flaky  # type: ignore[method-assign]
    owner_events = RecordingListener()
    env.om.register_owner(1, owner_events)
    with pytest.raises(OrderRefused):
        await env.om.place(intent(rung=1))
    second = asyncio.create_task(env.om.place(intent(rung=1)))
    await env.settle()
    # The settle is retried in place, and nothing of this account is applied meanwhile: the
    # next order waits behind it (no moment where the ghost and a later order both exist).
    assert not second.done()
    assert _orders(env) == [("1", "pending", None)]
    for _ in range(3):
        await env.advance(1.1)
    placed = await asyncio.wait_for(second, 5)
    assert counts["settles"] == 4
    assert env.alerts.kinds().count("order_store_failed") == 1  # after the 3rd failure
    assert (placed.client_id, placed.state) == ("2", OrderState.RESTING)
    assert _orders(env) == [
        ("1", "rejected", REJECT_REASON_UNSENT),
        ("2", "resting", None),
    ]
    assert [r.client_id for r in env.adapter.submitted] == ["2"]
    # The settled row reaches the owner FIRST, and as a record that was pending (never as one
    # just created, ``previous = None``): the runner would take a ``None`` delivery for the
    # write-ahead row of its place action on that rung, which by now is the queued second one.
    events = [(o.client_id, o.state, prev) for o, prev in owner_events.orders]
    assert events[0] == ("1", OrderState.REJECTED, OrderState.PENDING)
    assert events[1] == ("2", OrderState.PENDING, None)
    assert all(prev is not None for cid, _state, prev in events if cid == "1")


async def test_a_settle_whose_own_commit_landed_but_failed_still_reaches_memory(
    env: OrderEnv,
) -> None:
    worker = env.om.workers()[KEY]
    original = worker._process
    counts = {"inserts": 0, "settles": 0}

    async def flaky(job: Job) -> Any:
        outcome = await original(job)
        if isinstance(job, InsertPending):
            counts["inserts"] += 1
            if counts["inserts"] == 1:
                raise ConnectionResetError("connection lost while acknowledging COMMIT")
        if isinstance(job, RejectUnsent):
            counts["settles"] += 1
            if counts["settles"] == 1:
                raise ConnectionResetError("connection lost while acknowledging COMMIT")
        return outcome

    worker._process = flaky  # type: ignore[method-assign]
    with pytest.raises(OrderRefused):
        await env.om.place(intent(rung=1))
    await env.settle()
    assert env.om.order(LIGHTER, "main", "1") is None  # not in memory yet
    await env.advance(1.1)
    assert counts["settles"] == 2
    ghost = _record(env, "1")
    assert (ghost.state, ghost.reject_reason) == (OrderState.REJECTED, REJECT_REASON_UNSENT)
    assert _orders(env) == [("1", "rejected", REJECT_REASON_UNSENT)]


async def test_an_insert_that_did_not_land_leaves_nothing_and_blocks_nothing(
    env: OrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = env.om.store(KEY)
    original = store.insert_order
    calls = {"n": 0}

    async def failing_once(session: Any, order: ManagedOrder) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk full")
        return await original(session, order)

    monkeypatch.setattr(store, "insert_order", failing_once)
    with pytest.raises(OrderRefused):
        await env.om.place(intent(rung=1))
    await env.settle()
    assert _orders(env) == []
    assert env.om.order(LIGHTER, "main", "1") is None
    placed = await env.om.place(intent(rung=1))  # the account goes on at once
    assert (placed.client_id, placed.state) == ("2", OrderState.RESTING)
    assert env.om.anomalies == 0


async def test_an_insert_refused_for_a_client_id_in_use_never_touches_that_order(
    env: OrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A counter behind the stored rows (a manual edit, a bad restore): the insert fails on the
    # unique client id. The row the settle finds by that id is ANOTHER, real order: untouched.
    first = await env.om.place(intent(rung=0))
    assert first.state == OrderState.RESTING

    async def behind(*_args: object) -> str:
        return first.client_id

    monkeypatch.setattr(env.om.allocator, "next", behind)
    with pytest.raises(OrderRefused) as exc:
        await env.om.place(intent(rung=1))
    assert exc.value.reasons == (MSG_NOT_RECORDED,)
    await env.settle()
    record = _record(env, first.client_id)
    assert (record.row_id, record.state) == (first.row_id, OrderState.RESTING)
    assert _orders(env) == [("1", "resting", None)]
    assert len(env.adapter.submitted) == 1
    assert env.om.anomalies == 1  # logged, and a reconciliation asked for


async def test_a_landed_insert_with_a_send_in_flight_is_unknown_never_rejected(
    env: OrderEnv,
) -> None:
    # Cannot happen (place() sends only after its insert succeeded), but the guard fails closed:
    # an unknown outcome the resolver settles, never a "rejected" order that might rest.
    worker = env.om.workers()[KEY]
    hooks = worker._hooks
    _lose_the_first_ack(env, InsertPending)
    worker._hooks = dataclasses.replace(hooks, send_in_flight=lambda row_id: True)
    with pytest.raises(OrderRefused):
        await env.om.place(intent(rung=1))
    await env.settle()
    record = _record(env, "1")
    assert record.state == OrderState.PENDING
    assert record.unknown_since == env.scheduler.now()
    worker._hooks = hooks
    await env.advance(50)
    record = _record(env, "1")
    assert record.state == OrderState.REJECTED
    assert record.reject_reason is not None
    assert record.reject_reason.startswith("not found at the venue ")
    assert env.adapter.submitted == []
