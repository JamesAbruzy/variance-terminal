"""The engine loop (contract §10.13): the status strip's numbers, the heartbeat, the lease.

Every second:
- ``last_loop_at`` (the heartbeat line's "engine loop Xs ago": a stuck loop shows at once);
- ``open_orders`` (live order records), ``grids_running`` and ``parked_exits`` (the runner's
  counters), ``rate_budget_remaining`` (the smallest engine-share remainder over every rate
  window), ``auto_resume`` (the re-arm switch), ``grids_total`` and the grid rows the
  WebSocket's ``grids_runtime`` message is built from;
- the "rate gate stuck for a minute" alert.

Every 10 seconds: ``engine_runs.last_alive_at`` (re-arm measures the downtime from it after a
crash) and the trading lease check (a lost lease disarms; a lost one is re-acquired). While
this run's ``engine_runs`` row is missing (``runs.begin()`` failed at start), it is inserted
again first (arming is refused until it exists).

An iteration that raises is logged and the loop goes on: a status number must never stop the
engine's heartbeat.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.scheduler import Scheduler, sleep_until
from app.db.models import GridRow
from app.engine.state import EngineState
from app.grid.status import GridStatus
from app.orders.store import BusyCounter
from app.venues.common.logthrottle import ThrottledLog

logger = logging.getLogger(__name__)

__all__ = ["EngineLoop", "GridRowState"]


@dataclass(frozen=True)
class GridRowState:
    """What the WebSocket needs about every saved grid besides its runtime summary."""

    id: int
    enabled: bool
    status: GridStatus


class EngineLoop:
    def __init__(
        self,
        *,
        state: EngineState,
        om: Any,
        supervisor: Any,
        controller: Any,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        scheduler: Scheduler,
        interval_s: float = 1.0,
        alive_every: int = 10,
    ) -> None:
        self._state = state
        self._om = om
        self._supervisor = supervisor
        self._controller = controller
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._scheduler = scheduler
        self._interval_s = interval_s
        self._alive_every = max(1, alive_every)
        self._log = ThrottledLog(logger)
        self.grid_rows: list[GridRowState] = []
        # One refresh of grid_rows at a time: the API refreshes right after a switch ON/OFF,
        # and a loop read that started before that switch must not land after it (it would
        # put the old ``enabled`` back for a second).
        self._rows_lock = asyncio.Lock()
        self.iterations = 0
        # Database work in progress: an idle probe for the replay harness, so virtual time
        # never runs ahead of the loop's reads and writes.
        self.db_busy = BusyCounter()
        add_probe = getattr(scheduler, "add_idle_probe", None)
        if callable(add_probe):
            add_probe(self.db_busy.idle)

    async def run(self) -> None:
        """Forever (cancelled at shutdown)."""
        while True:
            await self.tick()
            await sleep_until(
                self._scheduler, self._scheduler.now() + timedelta(seconds=self._interval_s)
            )

    async def tick(self) -> None:
        self.iterations += 1
        try:
            self._counters()
        except Exception:
            logger.exception("Engine loop: the counters could not be refreshed")
        try:
            await self.refresh_grid_rows()
        except Exception as exc:
            self._log.warning(
                "engine-loop-grids",
                "Engine loop: the grid list could not be read (%s)",
                type(exc).__name__,
            )
        try:
            self._controller.check_rate_gates()
        except Exception:
            logger.exception("Engine loop: the rate-gate check failed")
        if self.iterations % self._alive_every == 1 or self._alive_every == 1:
            await self._every_ten_seconds()

    def _counters(self) -> None:
        state = self._state
        state.last_loop_at = self._clock()
        state.open_orders = len(self._om.open_orders())
        counters = self._supervisor.counters()
        state.grids_running = int(getattr(counters, "running", 0))
        state.parked_exits = int(getattr(counters, "parked_exits", 0))
        remaining = [
            window.remaining for snap in self._om.rate_snapshot() for window in snap.windows
        ]
        state.rate_budget_remaining = min(remaining) if remaining else None
        state.auto_resume = bool(self._controller.store.auto_rearm)

    async def refresh_grid_rows(self) -> None:
        """Re-read every saved grid's id, ON switch and stored status (every second, and by
        the API right after a switch ON/OFF so the next WebSocket push agrees with its answer).
        Serialized: the newest read is always the one that stays. Raises on a database error
        (the caller logs it)."""
        async with self._rows_lock, self.db_busy.track():
            await self._refresh_grid_rows()

    async def _refresh_grid_rows(self) -> None:
        async with self._sessionmaker() as session:
            rows = (
                await session.execute(
                    select(GridRow.id, GridRow.enabled, GridRow.status).order_by(GridRow.id)
                )
            ).all()
        states: list[GridRowState] = []
        for grid_id, enabled, status in rows:
            try:
                parsed = GridStatus(status)
            except ValueError:
                parsed = GridStatus.ERROR  # an unknown stored status reads as the worst one
            states.append(GridRowState(id=int(grid_id), enabled=bool(enabled), status=parsed))
        self.grid_rows = states
        self._state.grids_total = len(states)

    async def _every_ten_seconds(self) -> None:
        controller = self._controller
        try:
            # A start whose engine_runs row could not be written: try again (arming stays
            # refused until it is there and the previous run was read).
            async with self.db_busy.track():
                await controller.ensure_run_recorded()
        except Exception:
            logger.exception("Engine loop: recording this engine run failed")
        try:
            async with self.db_busy.track():
                await controller.runs.alive(self._clock())
        except Exception as exc:
            self._log.warning(
                "engine-loop-alive",
                "Engine loop: last_alive_at could not be written (%s)",
                type(exc).__name__,
            )
        try:
            await controller.check_lease()
            await controller.reconcile_after_lease()
        except Exception:
            logger.exception("Engine loop: the lease check failed")
