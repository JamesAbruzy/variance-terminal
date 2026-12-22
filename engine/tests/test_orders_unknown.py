"""Unknown outcomes (Part 5 §6.8, D-131): boot, lookups with backoff, the absent grace, the
re-opening of an order that turns up later."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from helpers import query_db
from orders_fakes import (
    OrderEnv,
    build_order_manager,
    crash_order_manager,
    intent,
    wait_for,
)

from app.domain.enums import OrderState, VenueId
from app.orders.kill import KillProgress
from app.orders.manager import OrderManagerConfig
from app.orders.records import ManagedOrder

D = Decimal
LIGHTER = VenueId.LIGHTER


def _record(env: OrderEnv, client_id: str = "1") -> ManagedOrder:
    record = env.om.order(LIGHTER, "main", client_id)
    assert record is not None
    return record


def _timed_lookups(env: OrderEnv, times: list[datetime]) -> None:
    original = env.adapter.get_order

    async def timed(symbol: str, **kwargs: Any) -> Any:
        times.append(env.scheduler.now())
        return await original(symbol, **kwargs)

    env.adapter.get_order = timed  # type: ignore[method-assign]


async def test_every_pending_row_is_unknown_after_a_boot(tmp_path: Path) -> None:
    # A crash between the row's commit and the send leaves a pending row; the next boot
    # treats it as unknown, whatever its columns held, and resolves it.
    db = tmp_path / "boot.db"
    env = await build_order_manager(db, absent_grace_s=None)
    adapter = env.adapter
    adapter.script_place("block")
    task = asyncio.create_task(env.om.place(intent()))
    await asyncio.wait_for(adapter.submit_entered.wait(), 5)
    assert _record(env).unknown_since is None
    await crash_order_manager(env)
    task.cancel()
    restarted = await build_order_manager(db, adapters={LIGHTER: adapter}, create=False)
    try:
        record = _record(restarted)
        assert record.state == OrderState.PENDING
        assert record.unknown_since == restarted.scheduler.now()  # the boot time
        stored = query_db(db, "SELECT unknown_since FROM orders")
        assert stored[0][0] is not None
        assert len(adapter.submitted) == 1  # never re-sent
    finally:
        await restarted.close()


async def test_lookups_back_off_and_the_order_is_never_re_sent(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "backoff.db", absent_grace_s=None)
    try:
        env.adapter.script_place("pending_absent")
        placed = await env.om.place(intent())
        assert placed.unknown_since is not None
        times: list[datetime] = []
        _timed_lookups(env, times)
        for _ in range(85):
            await env.advance(1)
        offsets = [(t - placed.unknown_since).total_seconds() for t in times]
        expected = [1, 3, 8, 18, 48, 78]
        assert len(offsets) == len(expected)
        for got, want in zip(offsets, expected, strict=True):
            assert want <= got <= want + 1  # the scan runs every second
        # Real adapters have no absent grace: the order stays pending, its rung blocked.
        assert _record(env).state == OrderState.PENDING
        assert len(env.adapter.submitted) == 1
    finally:
        await env.close()


async def test_a_lookup_that_finds_the_order_applies_it(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "found.db")
    try:
        env.adapter.script_place("raise_rests")  # unclear answer, but it is resting
        placed = await env.om.place(intent())
        assert placed.state == OrderState.PENDING and placed.unknown_since is not None
        await env.advance(1.5)
        record = _record(env)
        assert record.state == OrderState.RESTING
        assert record.unknown_since is None
        assert record.venue_order_id is not None
    finally:
        await env.close()


async def test_absent_needs_the_grace_and_a_fresh_open_orders_read(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "absent.db", absent_grace_s=30.0)
    try:
        env.adapter.script_place("raise_absent")
        placed = await env.om.place(intent(grid_id=6))
        reads_before = env.adapter.reads["get_open_orders"]
        await env.advance(29)
        assert _record(env).state == OrderState.PENDING  # the venue may still execute it
        assert env.adapter.reads["get_open_orders"] == reads_before
        # Lookups run at 1, 3, 8, 18 and 48 s: the first one after the 30 s grace decides.
        await env.advance(18)
        assert _record(env).state == OrderState.PENDING
        await env.advance(2)
        record = _record(env)
        assert record.state == OrderState.REJECTED
        assert record.reject_reason is not None
        assert record.reject_reason.startswith("not found at the venue ")
        assert record.reject_reason.endswith(" s after it was sent")
        assert env.adapter.reads["get_open_orders"] > reads_before
        await env.settle()
        rows = query_db(env.db_path, "SELECT kind, severity, client_id FROM reconcile_mismatches")
        assert ("pending_absent", "info", placed.client_id) in rows
        assert len(env.adapter.submitted) == 1
    finally:
        await env.close()


async def test_absent_is_refused_while_a_fill_references_the_order(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "fillref.db")
    try:
        env.adapter.script_place("raise_rests")
        await env.om.place(intent())
        # The venue filled it and the fill arrived, but lookups say "no record" (a lagging
        # venue): the fill proves it existed, so it is never called absent.
        fill, _ = await env.adapter.fill("1", D("0.200"), emit=False)
        await env.adapter.emit_fill(fill)
        env.adapter.lookup_overrides["1"] = None
        env.adapter.venue_orders.clear()
        await env.advance(40)
        assert _record(env).state == OrderState.PENDING
    finally:
        await env.close()


async def test_absent_is_refused_while_the_send_is_still_in_flight(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "inflight.db")
    try:
        env.adapter.script_place("block")
        task = asyncio.create_task(env.om.place(intent()))
        await asyncio.wait_for(env.adapter.submit_entered.wait(), 5)
        await env.advance(60)  # past the deadline and past the grace
        await task
        assert _record(env).state == OrderState.PENDING
        assert env.om.in_flight(LIGHTER, "main") == 1
        env.adapter.release_block()
        await wait_for(lambda: _record(env).state == OrderState.RESTING, env)
    finally:
        await env.close()


async def test_a_failing_lookup_keeps_the_order_pending(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "failing.db")
    try:
        env.adapter.script_place("raise_rests")
        await env.om.place(intent())
        env.adapter.read_errors["get_order"] = TimeoutError("venue timeout")
        await env.advance(40)
        assert _record(env).state == OrderState.PENDING
        del env.adapter.read_errors["get_order"]
        await env.advance(31)
        assert _record(env).state == OrderState.RESTING
    finally:
        await env.close()


async def test_an_order_unresolved_for_60_s_alerts_once(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "alert.db", absent_grace_s=None)
    try:
        env.adapter.script_place("pending_absent")
        await env.om.place(intent(grid_id=2))
        await env.advance(59)
        assert "order_unknown" not in env.alerts.kinds()
        await env.advance(2)
        await env.advance(120)
        alerts = [a for a in env.alerts.alerts if a.kind == "order_unknown"]
        assert len(alerts) == 1
        assert alerts[0].severity == "warning" and alerts[0].grid_id == 2
    finally:
        await env.close()


async def test_an_absent_order_that_turns_up_later_is_reopened(tmp_path: Path) -> None:
    env = await build_order_manager(tmp_path / "late.db")
    try:
        env.adapter.script_place("raise_absent")
        placed = await env.om.place(intent(grid_id=8, rung=5))
        await env.advance(50)
        assert _record(env).state == OrderState.REJECTED
        # A transaction that sat in the venue's sequencer executes after all.
        request = env.adapter.submitted[0]
        env.adapter.set_order(env.adapter._venue_order(request, OrderState.RESTING))
        report = await env.om.reconcile(LIGHTER, "main", "manual")
        record = _record(env)
        assert record.state == OrderState.RESTING  # the venue is the truth
        # A resting order no longer shows the reason it was closed with ("not found ...").
        assert record.reject_reason is None
        assert query_db(env.db_path, "SELECT reject_reason FROM orders") == [(None,)]
        kinds = [(m.kind, m.severity, m.grid_ids) for m in report.mismatches]
        assert ("terminal_but_open", "error", (8,)) in kinds
        assert any(m.kind == "terminal_but_open" for m in env.om.open_mismatches(grid_id=8))
        assert placed.client_id == record.client_id
    finally:
        await env.close()


# --------------------------------------------------------------------------- reconciliation
# replacing a record with the venue's PENDING version (Phase 4 review, round 2). The record is
# then pending with no send in flight; unless it is an unknown outcome again, nothing ever
# resolves it once the venue drops the order without a stream event: its rung stays blocked
# and the kill switch never reports done.


async def _run_kill(env: OrderEnv, progress: list[KillProgress], *, limit_s: int) -> None:
    kill = asyncio.create_task(env.om.kill_cancel_all(on_progress=progress.append))
    for _ in range(limit_s):
        await env.advance(1)
        if kill.done():
            break
    await asyncio.wait_for(kill, 5)


async def test_an_absent_order_that_turns_up_pending_is_resolved_again_when_it_goes(
    tmp_path: Path,
) -> None:
    env = await build_order_manager(tmp_path / "reopen_pending.db")
    try:
        env.adapter.script_place("pending_absent")
        placed = await env.om.place(intent(grid_id=8, rung=5))
        await env.advance(50)
        assert _record(env).state == OrderState.REJECTED  # resolved absent
        # The transaction was still in the venue's sequencer: the venue now lists it, pending.
        request = env.adapter.submitted[0]
        env.adapter.set_order(env.adapter._venue_order(request, OrderState.PENDING))
        report = await env.om.reconcile(LIGHTER, "main", "manual")
        assert "terminal_but_open" in [m.kind for m in report.mismatches]
        reopened = _record(env)
        now = env.scheduler.now()
        assert reopened.state == OrderState.PENDING
        assert reopened.reject_reason is None  # open again: not "not found at the venue"
        assert reopened.unknown_since == now  # an unknown outcome again
        # A full grace again from now: the venue just showed it can still execute it.
        assert reopened.resolve_absent_after == now + timedelta(seconds=30)
        stored = query_db(env.db_path, "SELECT state, unknown_since FROM orders")
        assert stored[0][0] == "pending" and stored[0][1] is not None
        # The venue then drops it with no stream event (it expired in the sequencer).
        del env.adapter.venue_orders[placed.client_id]
        lookups = len(env.adapter.lookups)
        progress: list[KillProgress] = []
        kill = asyncio.create_task(env.om.kill_cancel_all(on_progress=progress.append))
        await env.advance(29)
        assert _record(env).state == OrderState.PENDING  # still within its fresh grace
        assert len(env.adapter.lookups) > lookups  # the resolver is looking it up
        for _ in range(60):
            await env.advance(1)
            if kill.done():
                break
        await asyncio.wait_for(kill, 5)
        record = _record(env)
        assert record.state == OrderState.REJECTED
        assert record.reject_reason is not None
        assert record.reject_reason.startswith("not found at the venue ")
        assert progress[-1].state == "done"  # the kill finishes
        assert len(env.adapter.submitted) == 1  # never re-sent
        assert env.om.open_orders() == []  # the rung is free again
    finally:
        await env.close()


async def test_a_resting_order_the_venue_lists_as_pending_is_unknown_and_resolves(
    tmp_path: Path,
) -> None:
    env = await build_order_manager(tmp_path / "resting_pending.db")
    try:
        placed = await env.om.place(intent(grid_id=4, rung=2))
        assert placed.state == OrderState.RESTING
        await env.advance(40)  # well past the order's first grace
        await env.adapter.change(placed.client_id, state=OrderState.PENDING)
        report = await env.om.reconcile(LIGHTER, "main", "manual")
        assert "order_field_mismatch" in [m.kind for m in report.mismatches]
        replaced = _record(env)
        now = env.scheduler.now()
        assert replaced.state == OrderState.PENDING
        assert replaced.unknown_since == now
        assert replaced.resolve_absent_after == now + timedelta(seconds=30)
        del env.adapter.venue_orders[placed.client_id]  # then gone, with no stream event
        await env.advance(29)
        assert _record(env).state == OrderState.PENDING
        progress: list[KillProgress] = []
        await _run_kill(env, progress, limit_s=60)
        record = _record(env)
        assert record.state == OrderState.REJECTED
        assert record.reject_reason is not None
        assert record.reject_reason.startswith("not found at the venue ")
        assert progress[-1].state == "done"
        assert len(env.adapter.submitted) == 1
    finally:
        await env.close()


async def test_an_order_reopened_before_the_next_scan_starts_a_fresh_unknown_episode(
    tmp_path: Path,
) -> None:
    # The resolver keeps an order's lookup state until its next scan. An order resolved absent
    # and reopened (pending) by reconciliation before that scan is still a NEW unknown episode:
    # lookups start again at 1 s, not at the old episode's 30 s, and it alerts again.
    env = await build_order_manager(
        tmp_path / "reopen_fresh.db",
        absent_grace_s=70,
        config=OrderManagerConfig(reconcile_interval_s=100_000),
    )
    try:
        env.adapter.script_place("pending_absent")
        await env.om.place(intent(grid_id=8, rung=5))
        for _ in range(120):
            await env.advance(1)
            if _record(env).state == OrderState.REJECTED:
                break
        assert _record(env).state == OrderState.REJECTED  # absent after its 70 s grace
        assert env.alerts.kinds().count("order_unknown") == 1  # unresolved for 60 s first
        request = env.adapter.submitted[0]
        env.adapter.set_order(env.adapter._venue_order(request, OrderState.PENDING))
        await env.om.reconcile(LIGHTER, "main", "manual")  # the same instant: no scan between
        reopened_at = env.scheduler.now()
        assert _record(env).unknown_since == reopened_at
        times: list[datetime] = []
        _timed_lookups(env, times)
        await env.advance(3.5)
        assert [(t - reopened_at).total_seconds() for t in times] == [1, 3]
        await env.advance(60)
        assert env.alerts.kinds().count("order_unknown") == 2  # the new episode's own alert
        assert _record(env).state == OrderState.PENDING  # the venue still lists it
        assert len(env.adapter.submitted) == 1  # never re-sent
    finally:
        await env.close()


async def test_a_reopened_pending_order_that_rests_is_merged(tmp_path: Path) -> None:
    # The other way out of the reopened unknown state: the venue executes it after all.
    env = await build_order_manager(tmp_path / "reopen_rests.db")
    try:
        env.adapter.script_place("pending_absent")
        placed = await env.om.place(intent(grid_id=8, rung=5))
        await env.advance(50)
        request = env.adapter.submitted[0]
        env.adapter.set_order(env.adapter._venue_order(request, OrderState.PENDING))
        await env.om.reconcile(LIGHTER, "main", "manual")
        assert _record(env).state == OrderState.PENDING
        await env.adapter.change(placed.client_id, state=OrderState.RESTING)
        await env.advance(4)  # the resolver's lookups (1 s, then 2 s later) find it resting
        record = _record(env)
        assert record.state == OrderState.RESTING
        assert record.unknown_since is None
        assert len(env.adapter.submitted) == 1
    finally:
        await env.close()


async def test_an_adapter_with_no_absent_grace_keeps_none_when_reopened_pending(
    tmp_path: Path,
) -> None:
    # Real adapters keep "never automatic" (None) until Phase 5: the reopened order is an
    # unknown outcome (looked up, alerted after 60 s), never resolved absent by itself.
    env = await build_order_manager(tmp_path / "reopen_none.db", absent_grace_s=None)
    try:
        placed = await env.om.place(intent(grid_id=3))
        await env.advance(5)
        await env.adapter.change(placed.client_id, state=OrderState.PENDING)
        await env.om.reconcile(LIGHTER, "main", "manual")
        replaced = _record(env)
        assert replaced.state == OrderState.PENDING
        assert replaced.unknown_since == env.scheduler.now()
        assert replaced.resolve_absent_after is None
        lookups = len(env.adapter.lookups)
        await env.advance(61)
        assert len(env.adapter.lookups) > lookups
        assert "order_unknown" in env.alerts.kinds()
        assert _record(env).state == OrderState.PENDING
    finally:
        await env.close()
