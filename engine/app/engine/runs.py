"""Engine runs: one ``engine_runs`` row per start, and intent persisted before action (§10.6).

Why this table exists (D-132): after a restart, the engine must know whether the previous run
was armed, whether a kill or a disarm was still in progress, and whether it stopped cleanly.
Re-arm after restart (§10.10) reads exactly that, so these writes must be in the database
BEFORE the action they describe:

- ``write_disarm`` and ``write_kill`` set ``armed = false`` and a pending flag before the
  first cancel; ``write_arm`` sets ``armed = true`` right after the in-memory arm.
- Each write carries the arm generation of the step it records and runs as
  ``UPDATE ... WHERE id = :run AND arm_generation < :g``. A stale write (an arm whose commit
  lands after a kill's) matches no row and is dropped, so it can never overwrite the kill.
- Clearing a pending flag is unconditional.

**No write is ever dropped for want of a row** (review fix, round 2). If ``begin()`` failed at
startup (the database was down), this run has no row yet. Every later write first inserts it
(``ensure_row``: DISARMED, generation 0, the start time ``begin()`` was given) and raises when
that fails. So a kill's or a disarm's intent either lands on this run's own row (the generation
guard still works: the inserted row stores generation 0) or raises, which sends it through the
controller's retry loop and its ``engine_state_unsaved`` alert. Before this, such a write
returned False, the controller took it for "written", and the next start read the run BEFORE
this one (typically armed, after a crash) and could re-arm after the operator's kill switch.
The controller also refuses to arm while this run has no row (``EngineController.arm_now``).

**The end of a run records its final arm and kill facts** (review fix, round 2): ``end()``
writes ``armed = false`` when the engine is not ARMED, and ``kill_pending`` / ``disarm_pending``
when a kill or disarm was running or its intent write never landed. It never writes
``armed = true``. Those values are always the safe side, so they need no generation guard.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import EngineRunRow
from app.domain.enums import TradingMode

logger = logging.getLogger(__name__)

__all__ = ["EngineRuns", "PreviousRun", "RunNotBegun"]


@dataclass(frozen=True)
class PreviousRun:
    id: int
    started_at: datetime
    last_alive_at: datetime
    ended_at: datetime | None
    clean_shutdown: bool
    armed: bool
    last_arm_at: datetime | None
    disarm_pending: bool
    kill_pending: bool
    kill_started_at: datetime | None


def _previous(row: EngineRunRow) -> PreviousRun:
    return PreviousRun(
        id=row.id,
        started_at=row.started_at,
        last_alive_at=row.last_alive_at,
        ended_at=row.ended_at,
        clean_shutdown=row.clean_shutdown,
        armed=row.armed,
        last_arm_at=row.last_arm_at,
        disarm_pending=row.disarm_pending,
        kill_pending=row.kill_pending,
        kill_started_at=row.kill_started_at,
    )


@dataclass(frozen=True)
class _RunIdentity:
    """What this run's row is inserted with (kept so a failed ``begin()`` can insert it later)."""

    started_at: datetime
    lease_held: bool
    version: str
    mode: str


class RunNotBegun(RuntimeError):
    """A write on an ``EngineRuns`` whose ``begin()`` was never called: there is nothing to
    insert the row from. It raises (never "no row changed"), so the intent is retried and
    alerted like any failed write."""


class EngineRuns:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker
        self.run_id: int | None = None
        # True once the previous lease-holding run was read (by begin(), or later by
        # read_previous() when begin() failed). Until then this start could not check for an
        # unfinished kill or disarm of the run before it, so the controller refuses to arm.
        self.previous_read = False
        self._identity: _RunIdentity | None = None
        self._insert_lock = asyncio.Lock()  # one late insert at a time (never two rows)

    def _new_row(self, identity: _RunIdentity) -> EngineRunRow:
        return EngineRunRow(
            started_at=identity.started_at,
            last_alive_at=identity.started_at,
            clean_shutdown=False,
            lease_held=identity.lease_held,
            armed=False,
            arm_generation=0,
            disarm_pending=False,
            kill_pending=False,
            version=identity.version,
            trading_mode=identity.mode,
        )

    async def begin(
        self, now: datetime, *, lease_held: bool, version: str, mode: TradingMode
    ) -> PreviousRun | None:
        """Insert this run (DISARMED, nothing pending) and return the latest EARLIER run that
        held the lease (None when there is none). Raises when the database cannot be used; the
        row is then inserted by the first later write (``ensure_row``)."""
        identity = _RunIdentity(
            started_at=now,
            lease_held=lease_held,
            version=version[:16],
            mode=TradingMode(mode).value,
        )
        self._identity = identity
        async with self._insert_lock, self._sessionmaker() as session:
            previous_row = (
                await session.scalars(
                    select(EngineRunRow)
                    .where(EngineRunRow.lease_held.is_(True))
                    .order_by(desc(EngineRunRow.id))
                    .limit(1)
                )
            ).first()
            previous = _previous(previous_row) if previous_row is not None else None
            row = self._new_row(identity)
            session.add(row)
            await session.commit()
            self.run_id = row.id
        self.previous_read = True
        return previous

    async def ensure_row(self) -> int:
        """This run's row id, inserting the row first when ``begin()`` could not (DISARMED,
        generation 0, the start time ``begin()`` was given). Raises when the insert fails, or
        ``RunNotBegun`` when ``begin()`` was never called."""
        if self.run_id is not None:
            return self.run_id
        async with self._insert_lock:
            if self.run_id is not None:
                return self.run_id
            identity = self._identity
            if identity is None:
                raise RunNotBegun("This engine run was never begun: it has no row to write to.")
            async with self._sessionmaker() as session:
                row = self._new_row(identity)
                session.add(row)
                await session.commit()
                self.run_id = row.id
            logger.warning(
                "This engine run is recorded now (engine_runs id %d); its row could not be "
                "written at start",
                row.id,
            )
            return row.id

    async def read_previous(self) -> PreviousRun | None:
        """The latest lease-holding run before this one (``begin()`` reads it at start; this is
        for a start whose ``begin()`` failed). Needs this run's row; sets ``previous_read``."""
        run_id = await self.ensure_row()
        async with self._sessionmaker() as session:
            previous_row = (
                await session.scalars(
                    select(EngineRunRow)
                    .where(EngineRunRow.lease_held.is_(True), EngineRunRow.id < run_id)
                    .order_by(desc(EngineRunRow.id))
                    .limit(1)
                )
            ).first()
        self.previous_read = True
        return _previous(previous_row) if previous_row is not None else None

    async def _update(self, values: dict[str, Any], *, generation: int | None = None) -> bool:
        """One UPDATE of this run's row (inserted first when ``begin()`` could not); with
        ``generation``, only when it is newer than the stored one. True when a row changed
        (False only for a stale generation). Raises on a database error."""
        run_id = await self.ensure_row()
        statement = update(EngineRunRow).where(EngineRunRow.id == run_id)
        if generation is not None:
            statement = statement.where(EngineRunRow.arm_generation < generation)
            values = {**values, "arm_generation": generation}
        async with self._sessionmaker() as session:
            result = await session.execute(statement.values(**values))
            await session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def write_arm(self, generation: int, now: datetime) -> bool:
        return await self._update({"armed": True, "last_arm_at": now}, generation=generation)

    async def write_disarm(self, generation: int, now: datetime, reason: str) -> bool:
        return await self._update(
            {
                "armed": False,
                "disarm_pending": True,
                "last_disarm_at": now,
                "disarm_reason": reason[:2000],
            },
            generation=generation,
        )

    async def write_kill(self, generation: int, now: datetime) -> bool:
        return await self._update(
            {"armed": False, "kill_pending": True, "kill_started_at": now},
            generation=generation,
        )

    async def clear_disarm_pending(self) -> None:
        await self._update({"disarm_pending": False})

    async def finish_kill(self, now: datetime, *, started_at: datetime | None = None) -> None:
        """Clear ``kill_pending``. With ``started_at`` (the kill's own start), only while the
        row still describes THAT kill: this write may land late (it never holds up the kill
        switch, D-132), and must not clear the flag of a newer kill started meanwhile."""
        if started_at is None:
            await self._update({"kill_pending": False, "kill_finished_at": now})
            return
        run_id = await self.ensure_row()
        statement = (
            update(EngineRunRow)
            .where(EngineRunRow.id == run_id, EngineRunRow.kill_started_at == started_at)
            .values(kill_pending=False, kill_finished_at=now)
        )
        async with self._sessionmaker() as session:
            await session.execute(statement)
            await session.commit()

    async def alive(self, now: datetime) -> None:
        await self._update({"last_alive_at": now})

    async def end(
        self,
        now: datetime,
        *,
        clean: bool,
        disarmed: bool,
        kill_started_at: datetime | None,
        disarm_pending: bool,
    ) -> bool:
        """The run's last write, at shutdown, with its final arm and kill facts (the controller's
        ``final_run_facts()``, read after it stopped):

        - ``disarmed``: the engine is not ARMED, so ``armed = false`` (never ``true`` here: an
          arm is recorded only by ``write_arm``, under the generation guard);
        - ``kill_started_at``: a kill was running, or its intent write never landed, so
          ``kill_pending = true`` and its start (the next start resumes it, and re-arm fails);
        - ``disarm_pending``: a disarm was running, or its intent write never landed.

        No generation guard: each of these values is the safe side. True when the row changed.
        Raises on a database error."""
        values: dict[str, Any] = {"ended_at": now, "last_alive_at": now, "clean_shutdown": clean}
        if disarmed:
            values["armed"] = False
        if kill_started_at is not None:
            values["kill_pending"] = True
            values["kill_started_at"] = kill_started_at
        if disarm_pending:
            values["disarm_pending"] = True
        return await self._update(values)

    async def store_rearm(self, decision: Any) -> None:
        """Store the re-arm decision of this start (a ``RearmDecision``) as JSON."""
        checks = [
            {"name": check.name, "ok": check.ok, "detail": check.detail}
            for check in decision.checks
        ]
        await self._update(
            {
                "rearm": {
                    "rearm": bool(decision.rearm),
                    "reasons": list(decision.reasons),
                    "checks": checks,
                }
            }
        )

    async def lease_starts_since(self, since: datetime) -> int:
        """Earlier runs that held the lease and started at or after ``since`` (this run is not
        counted): the restart-loop check of re-arm (§10.10)."""
        async with self._sessionmaker() as session:
            query = select(func.count(EngineRunRow.id)).where(
                EngineRunRow.lease_held.is_(True), EngineRunRow.started_at >= since
            )
            if self.run_id is not None:
                query = query.where(EngineRunRow.id != self.run_id)
            return int((await session.scalar(query)) or 0)
