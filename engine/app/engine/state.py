"""In-memory engine state: the global arm switch, the kill switch and the live counters.

Safety rule 1: the engine starts DISARMED on every restart. That is enforced by the type
itself: ``armed``, ``arm_state``, ``kill_state``, ``arm_generation`` and ``lease_held`` are
not constructor arguments (``init=False``), so no code path, config value or restored snapshot
can create an already-armed engine. ``EngineState(..., armed=True)`` raises ``TypeError``.

The only way to ARMED is ``begin_arm("ARM")`` followed by ``complete_arm`` with the same
generation (Phase 4 contract §10.5, D-132). Every begin_* bumps ``arm_generation``: a step that
finishes after a newer one began (an arm completing after a kill started) is a no-op. Who calls
these, and what is persisted before, is ``app.engine.control``.

The machine:

    DISARMED --begin_arm--> ARMING --complete_arm--> ARMED
       ^                      |  abort_arm               |
       |<---------------------+                          | begin_disarm
       |<--complete_disarm-- DISARMING <-----------------+
    begin_kill: from ANY state straight to DISARMED, with kill_state RUNNING until finish_kill.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from app.api.schemas import EngineStatus
from app.domain.enums import TradingMode

__all__ = [
    "MSG_ARM_CONFIRM",
    "MSG_STARTED_DISARMED",
    "ArmRefused",
    "ArmState",
    "EngineState",
    "KillRefused",
    "KillState",
]

MSG_STARTED_DISARMED = "Engine started (every start is DISARMED)."
MSG_ARM_CONFIRM = "Type ARM (in capitals) to arm the engine."
MSG_KILL_RUNNING = "The kill switch is still cancelling orders; arm again once it has finished."
MSG_ENGINE_BUSY = "The engine is {what}; try again in a moment."


class ArmState(StrEnum):
    DISARMED = "disarmed"
    ARMING = "arming"
    ARMED = "armed"
    DISARMING = "disarming"


class KillState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    DONE = "done"


class ArmRefused(Exception):
    """Arming was refused. ``code`` is the API error code, ``message`` one sentence for the
    operator, ``reasons`` any detail lines (for example every failing reconciliation)."""

    def __init__(self, code: str, message: str, reasons: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.reasons = tuple(reasons)


class KillRefused(Exception):
    """The kill switch was refused before it started (nothing was written, cancelled or
    alerted). Today only one case: this engine never held the trading lease, so it cannot
    reach the orders of the engine that trades (code ``no_trading_lease``)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class EngineState:
    trading_mode: TradingMode
    started_at: datetime
    armed: bool = field(default=False, init=False)  # True exactly when arm_state == ARMED
    armed_since: datetime | None = field(default=None, init=False)
    arm_state: ArmState = field(default=ArmState.DISARMED, init=False)
    kill_state: KillState = field(default=KillState.IDLE, init=False)
    # +1 on every begin_arm, begin_disarm and begin_kill (stale steps become no-ops).
    arm_generation: int = field(default=0, init=False)
    lease_held: bool = field(default=False, init=False)
    # True while a lease this engine held is lost and being re-acquired: its own orders exist
    # and its kill switch still reaches them. False with ``lease_held`` false means it never
    # held the lease (a second engine on the same database): its kill switch reaches nothing.
    lease_lost: bool = field(default=False, init=False)
    disarm_reason: str | None = field(default=MSG_STARTED_DISARMED, init=False)
    kill_started_at: datetime | None = field(default=None, init=False)
    kill_finished_at: datetime | None = field(default=None, init=False)
    auto_resume: bool = False
    grids_running: int = 0
    grids_total: int = 0
    open_orders: int = 0
    parked_exits: int = 0
    rate_budget_remaining: int | None = None
    last_loop_at: datetime | None = None
    last_venue_read_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.started_at.tzinfo is None:
            raise ValueError("started_at must be timezone-aware (UTC)")

    @classmethod
    def create(cls, trading_mode: TradingMode, now: datetime) -> EngineState:
        """A fresh, DISARMED engine state."""
        return cls(trading_mode=TradingMode(trading_mode), started_at=now)

    # ------------------------------------------------------------------ queries

    @property
    def kill_running(self) -> bool:
        return self.kill_state == KillState.RUNNING

    # ------------------------------------------------------------------ transitions

    def begin_arm(self, confirm_text: str) -> int:
        """Start arming: ``confirm_text`` must be exactly ``ARM`` (no trimming), the engine
        DISARMED and no kill running. Returns the new generation; ``ArmRefused`` otherwise."""
        if confirm_text != "ARM":
            raise ArmRefused("arm_confirm_mismatch", MSG_ARM_CONFIRM)
        if self.kill_state == KillState.RUNNING:
            raise ArmRefused("kill_in_progress", MSG_KILL_RUNNING)
        if self.arm_state != ArmState.DISARMED:
            what = {
                ArmState.ARMING: "arming",
                ArmState.ARMED: "armed already",
                ArmState.DISARMING: "disarming",
            }[self.arm_state]
            raise ArmRefused("engine_busy", MSG_ENGINE_BUSY.format(what=what))
        self.arm_generation += 1
        self.arm_state = ArmState.ARMING
        return self.arm_generation

    def complete_arm(self, generation: int, now: datetime) -> bool:
        """ARMING -> ARMED. False (and nothing changes) when a disarm or kill began since."""
        if self.arm_state != ArmState.ARMING or generation != self.arm_generation:
            return False
        if self.kill_state == KillState.RUNNING:
            return False
        self.arm_state = ArmState.ARMED
        self.armed = True
        self.armed_since = now
        self.disarm_reason = None
        return True

    def abort_arm(self, generation: int, reason: str) -> None:
        """ARMING -> DISARMED (a check failed while arming); a stale generation is a no-op."""
        if self.arm_state == ArmState.ARMING and generation == self.arm_generation:
            self.arm_state = ArmState.DISARMED
            self.armed = False
            self.armed_since = None
            self.disarm_reason = reason

    def begin_disarm(self, reason: str) -> int:
        """Start disarming: ``armed`` is False at once (the permit refuses from this instant).
        Allowed from every state but a running kill (which disarms by itself): from DISARMED
        it is the operator cancelling the grids' orders that rest from before a restart."""
        self.arm_generation += 1
        self.armed = False
        self.armed_since = None
        self.disarm_reason = reason
        if self.kill_state != KillState.RUNNING:
            self.arm_state = ArmState.DISARMING
        return self.arm_generation

    def complete_disarm(self, generation: int) -> bool:
        """DISARMING -> DISARMED. False on a stale generation (a newer step took over)."""
        if self.arm_state != ArmState.DISARMING or generation != self.arm_generation:
            return False
        self.arm_state = ArmState.DISARMED
        return True

    def begin_kill(self, now: datetime) -> int:
        """Any state -> DISARMED at once, kill RUNNING. Returns the new generation."""
        self.arm_generation += 1
        self.arm_state = ArmState.DISARMED
        self.armed = False
        self.armed_since = None
        self.disarm_reason = "Kill switch: every order is being cancelled."
        self.kill_state = KillState.RUNNING
        self.kill_started_at = now
        self.kill_finished_at = None
        return self.arm_generation

    def finish_kill(self, generation: int, now: datetime) -> None:
        """Kill RUNNING -> DONE (the engine stays DISARMED). ``generation`` is the kill's own;
        nothing can arm while a kill runs, so only a kill that is not running is ignored."""
        del generation  # kept for the contract's signature; see the docstring
        if self.kill_state == KillState.RUNNING:
            self.kill_state = KillState.DONE
            self.kill_finished_at = now
            self.disarm_reason = "Kill switch: done. Positions were NOT closed."

    def set_lease(self, held: bool, *, lost: bool = False) -> None:
        """``held``: this engine holds the trading lease now. ``lost``: it held it and lost it
        (only meaningful with ``held`` false)."""
        self.lease_held = bool(held)
        self.lease_lost = bool(lost) and not self.lease_held

    @property
    def kill_allowed(self) -> bool:
        """Whether this engine's kill switch can reach any order: it holds the lease, or held
        it and lost it. An engine that never held it refuses the kill (``no_trading_lease``)."""
        return self.lease_held or self.lease_lost

    # ------------------------------------------------------------------ views

    def snapshot(self) -> EngineStatus:
        """The ``engine`` object for /api/system/status."""
        return EngineStatus(
            armed=self.armed,
            armed_since=self.armed_since,
            started_at=self.started_at,
            auto_resume=self.auto_resume,
            grids_running=self.grids_running,
            grids_total=self.grids_total,
            open_orders=self.open_orders,
            parked_exits=self.parked_exits,
            rate_budget_remaining=self.rate_budget_remaining,
            last_loop_at=self.last_loop_at,
            last_venue_read_at=self.last_venue_read_at,
            arm_state=self.arm_state.value,
            kill_state=self.kill_state.value,
            lease_held=self.lease_held,
            lease_lost=self.lease_lost,
            kill_allowed=self.kill_allowed,
        )
