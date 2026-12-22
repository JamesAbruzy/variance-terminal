"""The engine loop (Phase 4 contract §10.13): the status strip's counters every second, the
grid rows for the WebSocket, and the 10-second jobs (last_alive_at, the lease check)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from control_fakes import FakeCounters, build_control
from grid_helpers import grid_config
from helpers import query_db
from orders_fakes import T0, intent

from app.engine.loop import EngineLoop
from app.grid.store import create_grid, set_enabled


def loop_for(env: Any, **kwargs: Any) -> EngineLoop:
    return EngineLoop(
        state=env.state,
        om=env.om,
        supervisor=env.supervisor,
        controller=env.controller,
        sessionmaker=env.orders.sessionmaker,
        clock=env.scheduler.now,
        scheduler=env.scheduler,
        **kwargs,
    )


async def test_one_tick_fills_the_counters(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "loop.db")
    try:
        await env.controller.arm("ARM", by="operator")
        await env.om.place(intent(rung=0))
        await env.om.place(intent(rung=1))
        env.supervisor.counters_value = FakeCounters(running=2, enabled=3, parked_exits=1)
        await env.store.set_auto_rearm(True)
        record = await create_grid(env.orders.sessionmaker, grid_config(), T0)
        await set_enabled(env.orders.sessionmaker, record.id, True, T0)
        loop = loop_for(env)
        await loop.tick()
        state = env.state
        assert state.last_loop_at == env.scheduler.now()
        assert state.open_orders == 2
        assert (state.grids_running, state.parked_exits) == (2, 1)
        assert state.grids_total == 1
        assert state.auto_resume is True
        # Lighter Standard's shared window: 30 for the engine; the boot reconciliation's four
        # reads and the two places used six.
        lowest = min(w.remaining for snap in env.om.rate_snapshot() for w in snap.windows)
        assert state.rate_budget_remaining == lowest == 24
        assert [(r.id, r.enabled, r.status.value) for r in loop.grid_rows] == [
            (record.id, True, "stopped")
        ]
    finally:
        await env.close()


async def test_every_ten_seconds_alive_and_lease(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "alive.db")
    try:
        loop = loop_for(env, interval_s=1.0, alive_every=10)
        checks: list[int] = []
        original = env.controller.check_lease

        async def counting() -> None:
            checks.append(loop.iterations)
            await original()

        env.controller.check_lease = counting  # type: ignore[method-assign]
        for _ in range(21):
            await loop.tick()
        assert checks == [1, 11, 21]
        alive = query_db(env.db_path, "SELECT last_alive_at FROM engine_runs")[0][0]
        assert alive is not None
    finally:
        await env.close()


async def test_a_failing_step_does_not_stop_the_loop(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "broken.db")
    try:

        def broken() -> Any:
            raise RuntimeError("runner bug")

        env.supervisor.counters = broken  # type: ignore[method-assign]
        loop = loop_for(env)
        await loop.tick()
        await loop.tick()
        assert loop.iterations == 2
    finally:
        await env.close()


async def test_the_loop_runs_on_the_scheduler(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "run.db")
    try:
        loop = loop_for(env)
        env.controller.engine_loop = loop
        await env.controller.start()
        await env.settle()
        first = loop.iterations
        await env.advance(3, step=0.5)
        assert loop.iterations >= first + 3
        assert env.state.last_loop_at is not None
        assert env.state.last_loop_at >= T0 + timedelta(seconds=2)
    finally:
        await env.close()


async def test_a_stuck_rate_gate_alerts_once(tmp_path: Path) -> None:
    env = await build_control(tmp_path / "rate.db")
    try:

        class Snap:
            venue = env.adapter.venue_id
            account = "main"
            windows = ()
            waiting = 1
            oldest_wait_s = 61.0

        env.om.rate_snapshot = lambda: [Snap()]  # type: ignore[method-assign]
        env.controller.check_rate_gates()
        env.controller.check_rate_gates()
        assert env.alerts.kinds().count("rate_limited") == 1
    finally:
        await env.close()
