"""The engine controller: arm, disarm, the kill switch, boot resume and re-arm (contract §10).

This is the only code that moves the global arm switch. The rules it upholds:

- **Every start is DISARMED** (``EngineState`` cannot be built armed). Re-arm after a restart
  goes through the same ``arm`` path as the operator, after its own checks (§10.10).
- **Intent is persisted before action** (D-132): disarm and kill write ``armed = false`` and a
  pending flag to ``engine_runs`` before their first cancel (waiting at most 2 s; a broken
  database never delays a kill, the write is retried in the background and alerted; a write
  that hangs counts as a failed attempt too).
- **Shutdown fails closed** (review fix, round 2): ``stop()`` first makes one bounded final
  attempt at every intent write that has not landed, and the lifespan then records the run's
  final arm and kill facts (``record_run_end``): ``armed = false`` when the engine is not
  ARMED, and a pending kill or disarm when one was running or its write never landed. So a
  kill pressed just before stopping the engine can never be forgotten by the next start.
- **No arming without this run's own ``engine_runs`` row** (review fix, round 2): while it is
  missing (``runs.begin()`` failed at start), a kill or disarm could not be saved for the next
  start, and this start could not check the previous run for an unfinished kill or disarm.
- **Arming is synchronous**: the checks, the in-memory arm and activating the grids happen
  with no ``await`` in between, so a kill that lands meanwhile always wins (D-133).
- **Disarm** cancels every order the grids have open; positions stay (D-103).
- **The kill switch** disarms at once and cancels venue-wide until nothing can still rest
  (the order manager's loop, §6.12); it never closes a position. Its cancels start right after
  the bounded intent write: its event-log lines and alerts never hold them up. An engine that
  never held the trading lease refuses it (``no_trading_lease``): it could not reach the
  trading engine's orders, and "done" would be a false all-clear.
- **The trading lease**: without it nothing can arm; losing it disarms and halts the paper
  venues until it is back and the accounts were reconciled again (D-134).

It also owns the small engine-level views the API returns (``status()``) and the alerts that
are not raised elsewhere (fills, venue disconnects, a rate gate stuck for a minute).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.alerts.service import AlertService
from app.api.schemas import (
    ArmReportEntry,
    AutoRearmOut,
    BootOut,
    DisarmOut,
    DiscordLastTestOut,
    DiscordOut,
    EngineControlStatus,
    KillAccountOut,
    KillOut,
    LeaseOut,
    PaperEngineOut,
    PaperFeeOut,
    PaperHaltOut,
    RateBudgetOut,
    RateWindowOut,
    RateWindowUsedBy,
    RearmCheckOut,
    RearmThisStartOut,
)
from app.core.clock import Clock
from app.core.config import Settings
from app.core.scheduler import Cancellable, Scheduler, sleep_until
from app.db.event_log import log_event
from app.db.models import GridRow, GridRuntimeRow
from app.domain.enums import MarketType, OrderState, Timeframe, TradingMode, VenueId
from app.domain.symbols import parse_symbol
from app.domain.types import decimal_to_plain_str
from app.engine.lease import MSG_LEASE_NOT_HELD, EngineLease
from app.engine.rearm import (
    REARM_READY_WAIT_S,
    RESTART_WINDOW,
    AccountReconcileFacts,
    GridRearmFacts,
    RearmCheck,
    RearmDecision,
    RearmInputs,
    decide_rearm,
    downtime_extremes,
    expected_amount,
    problems_on_accounts,
    setting_off_decision,
)
from app.engine.runs import EngineRuns, PreviousRun
from app.engine.settings_store import EngineSettingsStore
from app.engine.state import (
    MSG_ARM_CONFIRM,
    ArmRefused,
    ArmState,
    EngineState,
    KillRefused,
    KillState,
)
from app.grid.maths import BookSnapshot, TickerPrices, reference_price
from app.grid.numeric import BPS, canon, fixed2, grid_context
from app.orders.kill import KillProgress
from app.orders.queries import mismatches as stored_mismatches
from app.orders.reconcile import ReconcileReport
from app.orders.records import FillRecord, ManagedOrder
from app.orders.store import BusyCounter
from app.orders.types import CancelReason, OrderOwner, OrderPurpose
from app.paper.config import DEFAULT_LATENCY_MS
from app.paper.fees import paper_fee_table
from app.venues.base import AdapterKey
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "MSG_LIVE_ARM",
    "MSG_NO_LEASE_ARM",
    "MSG_NO_LEASE_KILL",
    "MSG_NO_PAPER_ACCOUNTS",
    "EngineConfig",
    "EngineController",
    "EngineGateView",
    "PaperAccountsView",
    "ReadOnlySupervisor",
    "SupervisorPort",
]

# --- arm refusals (§10.7) -------------------------------------------------------------------
MSG_LIVE_ARM = (
    "Arming is refused while TRADING_MODE=live: live trading arrives in Phase 5. "
    "Set TRADING_MODE=paper to trade on paper."
)
MSG_NO_LEASE_ARM = (
    "This engine does not hold the trading lease: another engine is running on this database. "
    "Stop it first."
)
MSG_KILL_IN_PROGRESS = "The kill switch is still cancelling orders; arm again once it has finished."
MSG_BUSY = "The engine is {what}; try again in a moment."
MSG_MARKET_DATA_OFF = (
    "Market data is switched off (MARKET_DATA_ENABLED=false): there is nothing to trade against."
)
# Market data is on, but this engine has no paper account to trade on (no venue in
# MARKET_DATA_VENUES, or the paper venues failed to start). Same code as above (§10.7 step 6),
# its own sentence: "market data is off" would send the operator after the wrong setting.
MSG_NO_PAPER_ACCOUNTS = (
    "This engine has no paper account to trade on: no market-data venue is enabled "
    "(MARKET_DATA_VENUES), or the paper venues did not start (see the engine log; is the "
    "database migrated?)."
)
MSG_RECONCILE_PENDING = (
    "The engine is still reading its orders back from the venues; try again in a few seconds."
)
MSG_RECONCILE_FAILED = (
    "The engine could not read its orders back from {venues}; arm again once a reconciliation "
    "succeeds."
)
MSG_UNKNOWN_OWN = (
    "{n} open orders carry this engine's client IDs but have no record (a restored database?). "
    "Cancel them with the kill switch, then arm."
)
# --- operator actions that cancel this start's re-arm (§10.10) -------------------------------
MSG_OPERATOR_DISARM = "The operator disarmed or used the kill switch after the start."
MSG_OPERATOR_ARM = "The operator armed the engine after the start."
MSG_OPERATOR_REARM_OFF = "The operator switched re-arm off after the start."
MSG_STATE_UNSAVED = (
    "Could not record that the engine is DISARMED: a restart might re-arm it. Switch re-arm "
    "after restart off until this clears."
)
MSG_START_FAILED = (
    "The engine did not finish starting ({error}): see the engine log, then restart it."
)
# At shutdown: neither the intent write nor the run's final record landed (the database was
# down to the end). Raised only then: when the final record lands, it holds the safe facts.
MSG_STATE_UNSAVED_AT_STOP = (
    "The engine stopped without recording that it is DISARMED ({what} not saved): the next "
    "start might re-arm it. Switch re-arm after restart off before starting it again, and "
    "check the database."
)
# Arming while this run has no engine_runs row (runs.begin() failed at start), §10.7 step 6's
# "a part of the engine that failed to start" (engine_busy).
MSG_RUN_NOT_RECORDED = (
    "This engine run could not be recorded ({error}), so a kill switch or a disarm could not "
    "be saved for the next start. Arming is refused until it is recorded; the engine tries "
    "again every 10 s (see the engine log)."
)
MSG_PREVIOUS_UNREAD = (
    "The previous engine run could not be read at start (the database was unavailable), so a "
    "kill switch or disarm it had not finished may not have been resumed. Arming is refused "
    "until it is read; the engine tries again every 10 s."
)
MSG_PREVIOUS_UNFINISHED = (
    "The previous engine run's {what} had not finished, and this start could not resume it "
    "(the database was unavailable at start). Press the kill switch, or restart the engine to "
    "finish it, then arm."
)
MSG_RESUME_DISARM = "Resuming the disarm that had not finished before the restart."
MSG_LEASE_LOST = "trading lease lost"
NO_TRADING_ADAPTER = "no trading adapter: nothing to cancel"
# The kill switch of an engine that never held the trading lease (a second engine on the same
# database): it has no trading account, so it cannot reach the orders of the engine that trades.
# Refused before anything happens; reporting "done" would be a false all-clear.
MSG_NO_LEASE_KILL = (
    "This engine does not hold the trading lease, so it cannot reach the trading engine's "
    "orders. Use the kill switch on the engine that holds the lease."
)
NO_LEASE_UNREACHABLE = (
    "this engine does not hold the trading lease: it cannot reach the trading engine's orders"
)
# How long the kill switch's own end-of-kill writes (and its "started" log line) may hold the
# kill task up; past that they carry on in the background (a hung database never makes
# wait_kill() hang).
KILL_LOG_WAIT_S = 1.0


@dataclass(frozen=True)
class EngineConfig:
    """The controller's timings (tests shorten them)."""

    disarm_wait_s: float = 30.0  # a disarm waits at most this long for the grids' cancels
    disarm_poll_s: float = 0.25
    # Disarm and kill wait this long for their intent write; an attempt still unanswered after
    # this long counts as a failed attempt (a hang must raise the alert too).
    intent_write_timeout_s: float = 2.0
    intent_retry_s: float = 1.0  # then retry it in the background this often
    intent_alert_after: int = 3  # failed attempts before the engine_state_unsaved alert
    # At shutdown: the run's final record waits at most this long (above SQLite's 5 s busy
    # timeout, so a briefly locked database still gets it).
    shutdown_write_timeout_s: float = 6.0
    kill_slow_after_s: float = 10.0
    # After the first kill_slow check, accounts are checked again this often while the kill
    # runs: one that reports nothing, or stops being done, is alerted too (once per kill).
    kill_slow_recheck_s: float = 2.0
    loop_interval_s: float = 1.0
    alive_every: int = 10  # loop iterations between engine_runs.alive and lease checks
    rearm_ready_wait_s: float = REARM_READY_WAIT_S
    rearm_poll_s: float = 1.0
    venue_down_alert_s: float = 30.0  # a venue disconnected this long raises an alert
    rate_wait_alert_s: float = 60.0  # a rate gate waiting this long raises an alert
    fill_alert_every_s: float = 30.0  # at most one paper_fills message per grid this often


# =============================================================================================
# What the controller needs from the grid supervisor (RUNNER, contract §9.2)
# =============================================================================================


class SupervisorPort(Protocol):
    """The ``GridSupervisor`` methods the control layer calls (§9.2). The runner's own class
    implements it; ``ReadOnlySupervisor`` is the fail-closed stand-in."""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def enable(self, grid_id: int) -> Any: ...

    async def disable(self, grid_id: int, *, reason: str) -> None: ...

    def reload_guard(self, grid_id: int) -> AbstractAsyncContextManager[None]: ...

    async def reload(self, grid_id: int, record: Any) -> None: ...

    def on_engine_armed(self) -> Mapping[int, Any]: ...

    async def on_engine_disarm(self) -> None: ...

    def halt_for_kill(self) -> None: ...

    def grid_gate(self, owner: OrderOwner) -> str | None: ...

    def rung_facts(self, owner: OrderOwner) -> Any: ...

    def exposure(self) -> Any: ...

    def expected_positions(self, venue: VenueId, account: str) -> Mapping[str, Decimal | None]: ...

    def blocking_mismatch(self, grid_id: int) -> str | None: ...

    def stop_check(self, grid_id: int, record: Any | None = None) -> str | None: ...

    def summaries(self) -> Mapping[int, Any]: ...

    def detail(self, grid_id: int) -> Any: ...

    def counters(self) -> Any: ...

    async def reset_inventory(self, venue: VenueId | None) -> None: ...

    async def adopt_position(self, grid_id: int) -> None: ...


@dataclass(frozen=True)
class _Refusal:
    """An ``EnableResult``-shaped refusal (the runner's class has the same attributes)."""

    ok: bool
    mode: Any
    reasons: tuple[str, ...]
    issues: tuple[Any, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _NoExposure:
    inventory_value_usd: Decimal = Decimal("0")
    unsettled_buy_cost_usd: Decimal = Decimal("0")


@dataclass(frozen=True)
class _Counters:
    running: int = 0
    enabled: int = 0
    parked_exits: int = 0
    settling: int = 0


class ReadOnlySupervisor:
    """A supervisor that runs nothing (fail closed). Used when this engine does not hold the
    trading lease, or when the grid runner is not installed: every grid gate refuses, nothing
    can be switched on, and switching off only clears the flag and cancels the grid's orders
    (when this engine has a trading adapter for them)."""

    def __init__(
        self,
        *,
        reason: str,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        om: Any | None = None,
    ) -> None:
        self.reason = reason
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._om = om

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def enable(self, grid_id: int) -> Any:
        return _Refusal(ok=False, mode=None, reasons=(self.reason,))

    async def disable(self, grid_id: int, *, reason: str) -> None:
        async with self._sessionmaker() as session:
            await session.execute(
                update(GridRow)
                .where(GridRow.id == grid_id)
                .values(enabled=False, status="stopped", updated_at=self._clock())
            )
            await session.commit()
        if self._om is not None:
            await self._om.cancel_owned(grid_id, reason=CancelReason.STOPPING, detail=reason)

    @asynccontextmanager
    async def reload_guard(self, grid_id: int) -> AsyncIterator[None]:
        yield

    async def reload(self, grid_id: int, record: Any) -> None:
        return None

    def on_engine_armed(self) -> Mapping[int, Any]:
        return {}

    async def on_engine_disarm(self) -> None:
        return None

    def halt_for_kill(self) -> None:
        return None

    def grid_gate(self, owner: OrderOwner) -> str | None:
        return self.reason

    def rung_facts(self, owner: OrderOwner) -> Any:
        return None

    def exposure(self) -> Any:
        return _NoExposure()

    def expected_positions(self, venue: VenueId, account: str) -> Mapping[str, Decimal | None]:
        return {}

    def blocking_mismatch(self, grid_id: int) -> str | None:
        return None

    def stop_check(self, grid_id: int, record: Any | None = None) -> str | None:
        return None  # it runs nothing: no reload, no switch-on, so no stop can fire here

    def summaries(self) -> Mapping[int, Any]:
        return {}

    def detail(self, grid_id: int) -> Any:
        raise LookupError(grid_id)

    def counters(self) -> Any:
        return _Counters()

    async def reset_inventory(self, venue: VenueId | None) -> None:
        return None

    async def adopt_position(self, grid_id: int) -> None:
        raise ValueError(self.reason)


# =============================================================================================
# Small views the runner and the API need (§9.1)
# =============================================================================================


class EngineGateView:
    """``EngineGate`` (§9.1) over the engine state and the lease."""

    def __init__(self, state: EngineState, lease_held: Callable[[], bool]) -> None:
        self._state = state
        self._lease_held = lease_held

    def is_armed(self) -> bool:
        return self._state.armed and self._state.arm_state == ArmState.ARMED

    def kill_running(self) -> bool:
        return self._state.kill_state == KillState.RUNNING

    def lease_held(self) -> bool:
        return bool(self._lease_held()) and self._state.lease_held


class PaperAccountsView:
    """``PaperAccounts`` (§9.1): what a paper account has available, None when unknown."""

    def __init__(self, broker: Any | None) -> None:
        self._broker = broker

    def available(self, venue: VenueId, account: str, asset: str) -> Decimal | None:
        if self._broker is None:
            return None
        try:
            view = self._broker.account_view(venue, account)
        except Exception:
            return None
        for balance in view.balances:
            if balance.asset == asset:
                return Decimal(balance.available)
        return Decimal("0")


# =============================================================================================
# The controller
# =============================================================================================


@dataclass
class _ThisStart:
    result: Literal["off", "pending", "rearmed", "stayed_disarmed"] = "pending"
    decided_at: datetime | None = None
    reasons: tuple[str, ...] = ()
    checks: tuple[RearmCheck, ...] = ()


@dataclass(frozen=True)
class _BootRuntime:
    """A grid's runtime row as the PREVIOUS run left it (read before the runners start)."""

    last_ref_price: Decimal | None
    stop_state: str
    stop_price: Decimal | None


@dataclass
class _FillBatch:
    fills: list[FillRecord] = field(default_factory=list)
    timer: Cancellable | None = None
    last_sent: datetime | None = None


@dataclass(frozen=True, eq=False)
class _UnsavedIntent:
    """A kill's or a disarm's intent write that has not landed yet (it failed, or did not
    answer within ``intent_write_timeout_s``). Kept until an attempt lands; read at shutdown.
    Compared by identity: a newer kill or disarm replaces the entry, and the older one's retry
    must not remove the newer one."""

    write: Callable[[], Awaitable[bool]]
    started_at: datetime  # when the kill or disarm began (the kill's ``kill_started_at``)


@dataclass(frozen=True)
class FinalRunFacts:
    """What the run's last ``engine_runs`` write records at shutdown (``EngineRuns.end``),
    read after ``EngineController.stop()``."""

    disarmed: bool  # the engine is not ARMED: armed = false
    kill_started_at: datetime | None  # a kill was running, or its intent write never landed
    disarm_pending: bool  # a disarm was running, or its intent write never landed
    unsaved: bool  # an intent write had still not landed when the engine stopped


def _venue_name(venue: VenueId | str) -> str:
    try:
        return get_venue(VenueId(venue)).name
    except ValueError:
        return str(venue)


def _position_key(symbol: str, market_type: MarketType) -> str:
    if MarketType(market_type) == MarketType.SPOT:
        return f"spot:{parse_symbol(symbol).base}"
    return symbol


class EngineController:
    def __init__(
        self,
        *,
        settings: Settings,
        state: EngineState,
        lease: EngineLease,
        runs: EngineRuns,
        store: EngineSettingsStore,
        alerts: AlertService,
        om: Any,
        supervisor: SupervisorPort,
        broker: Any | None,
        market: Any,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        scheduler: Scheduler,
        previous: PreviousRun | None,
        config: EngineConfig | None = None,
    ) -> None:
        self.settings = settings
        self.state = state
        self.lease = lease
        self.runs = runs
        self.store = store
        self.alerts = alerts
        self.om = om
        self.supervisor = supervisor
        self.broker = broker
        self.market = market
        self.sessionmaker = sessionmaker
        self.clock = clock
        self.scheduler = scheduler
        self.previous = previous
        self.config = config if config is not None else EngineConfig()
        # This start's operator actions, boot facts and re-arm decision.
        self.rearm_cancelled_reason: str | None = None
        self.this_start = _ThisStart()
        self.boot_resumed: Literal["kill", "disarm"] | None = None
        self.boot_resume_running = False
        self.boot_reconciled_at: datetime | None = None
        self.orders_from_previous_run = 0
        self.boot_runtime: dict[int, _BootRuntime] = {}
        # The kill switch.
        self.kill_progress: dict[AdapterKey, KillProgress] = {}
        self._kill_task: asyncio.Task[None] | None = None
        self._kill_started_log: asyncio.Task[Any] | None = None  # "Kill switch: started"
        self._kill_slow: Cancellable | None = None
        self._kill_slow_alerted: set[AdapterKey] = set()  # accounts alerted in this kill
        self._kill_slow_checked = False  # the first check of this kill has run
        # Disarm in progress.
        self._disarm_task: asyncio.Task[None] | None = None
        # The lease: lost, and whether the accounts were reconciled again since it came back.
        self.lease_lost = False
        self.lease_reconciled = True
        # Reconciliation reports per account (the latest), for errors and boot timing.
        self.last_reports: dict[AdapterKey, ReconcileReport] = {}
        # Alerts this controller raises itself.
        self._fills: dict[int, _FillBatch] = {}
        self._venue_down: dict[VenueId, Cancellable | None] = {}
        self._venue_alerted: set[VenueId] = set()
        self._rate_alerted: set[AdapterKey] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._boot_resume_done = asyncio.Event()
        self.last_arm_report: dict[int, Any] = {}
        self.engine_loop: Any | None = None  # app.engine.loop.EngineLoop, set by the lifespan
        # Database work of this controller in progress: an idle probe for the replay harness
        # (``VirtualScheduler``), so virtual time never runs ahead of a write.
        self.db_busy = BusyCounter()
        add_probe = getattr(scheduler, "add_idle_probe", None)
        if callable(add_probe):
            add_probe(self.db_busy.idle)
        # Set when the order manager or the runners failed to start: nothing can arm.
        self.startup_error: str | None = None
        # Why this run's engine_runs row could not be written at start (runs.begin() failed),
        # for the arm refusal; the row itself is retried by ensure_run_recorded().
        self.run_record_error: str | None = None
        # The previous run had an unfinished kill or disarm that this start could not resume
        # (it was read only after a failed start): "kill switch" or "disarm"; cleared by a kill.
        self.previous_unfinished: str | None = None
        # Intent writes ("kill", "disarm") that have not landed yet (§10.6).
        self._unsaved_intents: dict[str, _UnsavedIntent] = {}
        self._stopped = False

    # ------------------------------------------------------------------ lifecycle

    def spawn(self, coro: Awaitable[Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        task.set_name(name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "Engine task %s failed",
                task.get_name(),
                exc_info=task.exception(),
            )

    async def load_boot_facts(self) -> None:
        """Before the order manager and the runners start: what the previous run left behind.
        The runners overwrite ``last_ref_price`` within seconds, so it is read first."""
        try:
            async with self.db_busy.track(), self.sessionmaker() as session:
                rows = (await session.scalars(select(GridRuntimeRow))).all()
        except Exception as exc:
            logger.error("Could not read the grids' runtime at start (%s)", type(exc).__name__)
            return
        self.boot_runtime = {
            row.grid_id: _BootRuntime(
                last_ref_price=row.last_ref_price,
                stop_state=row.stop_state,
                stop_price=row.stop_price,
            )
            for row in rows
        }

    def after_order_manager_start(self) -> None:
        """Right after ``om.start()``: the grid orders still resting from the previous run."""
        self.orders_from_previous_run = len(self._grid_live())

    async def start(self) -> None:
        """The engine loop, then the boot resume and the re-arm task (in the background)."""
        if self.engine_loop is not None:
            await self.engine_loop.tick()  # real counters before the first request
            self.spawn(self.engine_loop.run(), "engine:loop")
        self.spawn(self._boot_sequence(), "engine:boot")

    async def stop(self) -> None:
        """Stop the controller's tasks. First, before anything is cancelled, one bounded final
        attempt at every kill or disarm intent write that has not landed (``flush_intents``);
        the lifespan then calls ``record_run_end``, which records whatever is still unsaved."""
        self._stopped = True
        try:
            await self.flush_intents()
        except Exception:
            logger.exception("The unsaved engine state could not be flushed at shutdown")
        for timer in [b.timer for b in self._fills.values()] + list(self._venue_down.values()):
            if timer is not None:
                timer.cancel()
        if self._kill_slow is not None:
            self._kill_slow.cancel()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def flush_intents(self, timeout_s: float | None = None) -> bool:
        """One final attempt at every intent write that has not landed, all at once, waiting at
        most ``timeout_s`` (default ``intent_write_timeout_s``) of real time. True when nothing
        is left unsaved. An attempt still running then is cancelled (the run's final record,
        ``record_run_end``, writes the same safe facts)."""
        pending = dict(self._unsaved_intents)
        if not pending:
            return True
        timeout = self.config.intent_write_timeout_s if timeout_s is None else timeout_s
        attempts = {
            what: asyncio.ensure_future(self._db(entry.write())) for what, entry in pending.items()
        }
        await asyncio.wait(set(attempts.values()), timeout=timeout)
        late: list[asyncio.Future[Any]] = []
        for what, attempt in attempts.items():
            if not attempt.done():
                attempt.cancel()
                late.append(attempt)
            elif attempt.cancelled():
                continue
            elif attempt.exception() is None:
                self._intent_landed(what, pending[what])
        if late:
            await asyncio.gather(*late, return_exceptions=True)
        left = sorted(what for what in pending if what in self._unsaved_intents)
        if left:
            logger.error(
                "At shutdown, the %s intent could still not be recorded: the engine run's final "
                "record will try to store it",
                " and ".join(left),
            )
        return not left

    def final_run_facts(self) -> FinalRunFacts:
        """The arm and kill facts the run's last write records (read after ``stop()``)."""
        state = self.state
        kill = self._unsaved_intents.get("kill")
        kill_started_at: datetime | None = None
        if state.kill_state == KillState.RUNNING:
            kill_started_at = state.kill_started_at or (
                kill.started_at if kill is not None else self.clock()
            )
        elif kill is not None:
            kill_started_at = kill.started_at
        return FinalRunFacts(
            disarmed=not (state.armed and state.arm_state == ArmState.ARMED),
            kill_started_at=kill_started_at,
            disarm_pending=state.arm_state == ArmState.DISARMING
            or "disarm" in self._unsaved_intents,
            unsaved=bool(self._unsaved_intents),
        )

    async def record_run_end(self, now: datetime) -> bool:
        """The lifespan's shutdown step right after ``stop()``: this run's last
        ``engine_runs`` write, with ``final_run_facts()`` (bounded by
        ``shutdown_write_timeout_s``). When it fails while a kill or disarm intent is still
        unsaved, the database may still say "armed": the ``engine_state_unsaved`` alert says
        so (the alert service is stopped after this step, so it is still sent)."""
        facts = self.final_run_facts()
        try:
            landed = bool(
                await asyncio.wait_for(
                    self._db(
                        self.runs.end(
                            now,
                            clean=not facts.unsaved,
                            disarmed=facts.disarmed,
                            kill_started_at=facts.kill_started_at,
                            disarm_pending=facts.disarm_pending,
                        )
                    ),
                    timeout=self.config.shutdown_write_timeout_s,
                )
            )
        except Exception as exc:
            logger.error("Could not record the end of this engine run (%s)", type(exc).__name__)
            landed = False
        if not landed and facts.unsaved:
            what = " and ".join(sorted(self._unsaved_intents))
            logger.error(
                "The engine stopped without recording that it is DISARMED (%s not saved): the "
                "next start might re-arm it",
                what,
            )
            self.alerts.alert(
                "engine_state_unsaved",
                "error",
                "Engine state not saved at shutdown",
                MSG_STATE_UNSAVED_AT_STOP.format(what=what),
            )
        return landed

    # ------------------------------------------------------------------ helpers

    def lease_held(self) -> bool:
        return self.lease.held and self.state.lease_held and not self.lease_lost

    def _grid_live(self) -> list[ManagedOrder]:
        return [r for r in self.om.open_orders() if r.owner.grid_id is not None]

    def _operator_action(self, message: str) -> None:
        if self.rearm_cancelled_reason is None:
            self.rearm_cancelled_reason = message

    async def _event(self, level: str, message: str, data: dict[str, Any] | None = None) -> None:
        async with self.db_busy.track():
            await log_event(self.sessionmaker, level, "engine", message, data, now=self.clock())

    async def _db(self, work: Awaitable[Any]) -> Any:
        """Await database work, counted as busy for the replay harness."""
        async with self.db_busy.track():
            return await work

    async def _record_quietly(self, work: Awaitable[Any], what: str) -> None:
        """Database work whose failure is only logged (type name only: a driver message can
        echo stored values)."""
        try:
            await self._db(work)
        except Exception as exc:
            logger.error("Could not record %s (%s)", what, type(exc).__name__)

    async def _wait_at_most(self, task: asyncio.Future[Any], seconds: float) -> None:
        """Wait for ``task`` at most ``seconds`` of REAL time, never cancelling it: a write that
        is late carries on in the background. Used where a hung database must not hold up the
        kill switch or the disarm (contract §10.6: cancels are never delayed by a broken
        database)."""
        await asyncio.wait({task}, timeout=seconds)

    async def _sleep(self, seconds: float) -> None:
        await sleep_until(self.scheduler, self.scheduler.now() + timedelta(seconds=seconds))

    async def _persist_intent(
        self, write: Callable[[], Awaitable[bool]], what: str, *, started_at: datetime
    ) -> None:
        """Write the intent, waiting at most ``intent_write_timeout_s`` (real time): the cancels
        start after that whatever happened. A failed or late write is remembered as unsaved
        (``final_run_facts`` reads it at shutdown) and retried in the background every second;
        after 3 failed attempts (a hang counts), the ``engine_state_unsaved`` alert.

        A write that returns False landed too: no row changed only because a newer arm,
        disarm or kill is already stored (the generation guard), which supersedes it."""
        entry = _UnsavedIntent(write=write, started_at=started_at)
        task = asyncio.ensure_future(self._db(write()))
        done, _ = await asyncio.wait({task}, timeout=self.config.intent_write_timeout_s)
        if task in done and not task.cancelled() and task.exception() is None:
            return
        self._unsaved_intents[what] = entry  # replaces an older kill's or disarm's entry
        self.spawn(self._retry_intent(task, entry, what), f"engine:intent:{what}")

    def _intent_landed(self, what: str, entry: _UnsavedIntent) -> None:
        if self._unsaved_intents.get(what) is entry:
            del self._unsaved_intents[what]

    async def _retry_intent(
        self, first: asyncio.Future[bool], entry: _UnsavedIntent, what: str
    ) -> None:
        """Retry ``entry`` until an attempt lands. ``first`` failed, or did not answer within
        ``intent_write_timeout_s``. Every failure counts, and so does every further
        ``intent_write_timeout_s`` an attempt stays unanswered (a hung database must raise the
        alert as surely as a failing one); a hung attempt is waited for, never doubled."""
        failures = 0
        attempt: asyncio.Future[bool] = first
        try:
            while True:
                if attempt.done():
                    error: BaseException | None = (
                        asyncio.CancelledError() if attempt.cancelled() else attempt.exception()
                    )
                    if error is None:
                        self._intent_landed(what, entry)
                        if failures >= self.config.intent_alert_after:
                            logger.warning(
                                "The %s is recorded now, after %d attempts", what, failures
                            )
                        return
                    failures += 1
                    logger.error(
                        "Recording the %s failed (%s), attempt %d",
                        what,
                        type(error).__name__,
                        failures,
                    )
                    self._unsaved_alert(failures)
                    await self._sleep(self.config.intent_retry_s)
                    attempt = asyncio.ensure_future(self._db(entry.write()))
                else:
                    failures += 1
                    logger.error(
                        "Recording the %s has not answered for %g s, attempt %d",
                        what,
                        self.config.intent_write_timeout_s,
                        failures,
                    )
                    self._unsaved_alert(failures)
                await asyncio.wait({attempt}, timeout=self.config.intent_write_timeout_s)
        finally:
            # Cancelled (shutdown): never leave a hung attempt running behind the controller.
            if not attempt.done():
                attempt.cancel()

    def _unsaved_alert(self, failures: int) -> None:
        if failures == self.config.intent_alert_after:
            self.alerts.alert(
                "engine_state_unsaved",
                "error",
                "Engine state not saved",
                MSG_STATE_UNSAVED,
                key="engine_state_unsaved",
            )

    # ------------------------------------------------------------------ arm (§10.7)

    def arm_now(self, confirm_text: str, *, by: Literal["operator", "auto"]) -> int | None:
        """Every arm check, then the arm and the grids' activation, with NO await (a kill that
        lands during an await could otherwise be undone). Returns the arm generation, or None
        when the engine was armed already. Raises ``ArmRefused``."""
        state = self.state
        if by == "operator" and confirm_text != "ARM":
            raise ArmRefused("arm_confirm_mismatch", MSG_ARM_CONFIRM)
        if state.trading_mode == TradingMode.LIVE:
            raise ArmRefused("live_mode_not_supported", MSG_LIVE_ARM)
        if not self.lease_held():
            raise ArmRefused("no_trading_lease", MSG_NO_LEASE_ARM)
        if self.startup_error is not None:
            raise ArmRefused("engine_busy", MSG_START_FAILED.format(error=self.startup_error))
        not_recorded = self._run_record_refusal()
        if not_recorded is not None:
            raise ArmRefused("engine_busy", not_recorded)
        if state.kill_state == KillState.RUNNING:
            raise ArmRefused("kill_in_progress", MSG_KILL_IN_PROGRESS)
        if state.arm_state == ArmState.ARMED:
            return None
        if state.arm_state != ArmState.DISARMED or self.boot_resume_running:
            what = {
                ArmState.ARMING: "arming",
                ArmState.DISARMING: "disarming",
            }.get(state.arm_state, "finishing a kill or disarm from before the restart")
            raise ArmRefused("engine_busy", MSG_BUSY.format(what=what))
        if not self.settings.market_data_enabled:
            raise ArmRefused("market_data_disabled", MSG_MARKET_DATA_OFF)
        if not self.om.trading_adapters():
            raise ArmRefused("market_data_disabled", MSG_NO_PAPER_ACCOUNTS)
        if not self.om.boot_reconciled or not self.lease_reconciled:
            raise ArmRefused("reconciliation_pending", MSG_RECONCILE_PENDING)
        failed = [key for key in self.om.trading_adapters() if not self.om.boot_reconciled_ok(*key)]
        if failed:
            reasons = tuple(
                f"{_venue_name(venue)} {account}: {self._report_error((venue, account))}"
                for venue, account in failed
            )
            venues = ", ".join(_venue_name(venue) for venue, _ in failed)
            raise ArmRefused(
                "reconciliation_failed", MSG_RECONCILE_FAILED.format(venues=venues), reasons
            )
        unknown = self.om.open_mismatches(kinds=frozenset({"unknown_own_order"}))
        if unknown:
            raise ArmRefused(
                "unknown_own_orders",
                MSG_UNKNOWN_OWN.format(n=len(unknown)),
                tuple(m.message for m in unknown),
            )
        # --- from here to the end: synchronous, no await --------------------------------------
        generation = state.begin_arm("ARM")
        if not state.complete_arm(generation, self.clock()):
            state.abort_arm(generation, "The arm did not complete.")
            raise ArmRefused("engine_busy", MSG_BUSY.format(what="arming"))
        try:
            self.last_arm_report = dict(self.supervisor.on_engine_armed())
        except Exception:
            # The engine stays armed; a grid that did not activate stays in OBSERVE (it places
            # nothing), which is the safe side. The log says what failed.
            logger.exception("Activating the grids after the arm failed")
            self.last_arm_report = {}
        if by == "operator":
            self._operator_action(MSG_OPERATOR_ARM)
        return generation

    def _run_record_refusal(self) -> str | None:
        """Why this start may not arm because of its own ``engine_runs`` record, or None.
        Without this run's row, a kill or disarm could not be saved for the next start (and
        the next start would read the run before this one); without the previous run, this
        start could not resume a kill or disarm it had not finished."""
        if self.runs.run_id is None:
            return MSG_RUN_NOT_RECORDED.format(
                error=self.run_record_error or "the database did not answer"
            )
        if not self.runs.previous_read:
            return MSG_PREVIOUS_UNREAD
        if self.previous_unfinished is not None:
            return MSG_PREVIOUS_UNFINISHED.format(what=self.previous_unfinished)
        return None

    async def ensure_run_recorded(self) -> None:
        """The engine loop, every 10 s, while ``runs.begin()`` has not fully succeeded: insert
        this run's row and read the previous run. Arming is possible again once both are done,
        unless the previous run had a kill or disarm this start could not resume at boot (then
        a kill, or a restart, finishes it first)."""
        runs = self.runs
        if runs.run_id is not None and runs.previous_read:
            return
        try:
            await self._db(runs.ensure_row())
            previous = await self._db(runs.read_previous())
        except Exception as exc:
            logger.warning(
                "This engine run could still not be recorded (%s); arming stays refused",
                type(exc).__name__,
            )
            return
        if previous is not None and (previous.kill_pending or previous.disarm_pending):
            what = "kill switch" if previous.kill_pending else "disarm"
            self.previous_unfinished = what
            text = (
                f"The previous engine run's {what} had not finished and could not be resumed "
                "at start: arming is refused until the kill switch runs or the engine restarts"
            )
            logger.error(text)
            await self._record_quietly(self._event("error", text), "the unfinished previous run")
            return
        self.run_record_error = None
        logger.warning("This engine run is recorded now: arming is possible again")
        await self._record_quietly(
            self._event("warning", "Engine run recorded after a database error at start"),
            "the recorded engine run",
        )

    def _report_error(self, key: AdapterKey) -> str:
        report = self.last_reports.get(key)
        if report is not None and report.error:
            return report.error
        return "the last reconciliation did not succeed"

    async def arm(self, confirm_text: str, *, by: Literal["operator", "auto"]) -> Mapping[int, Any]:
        """Arm (raises ``ArmRefused``). Returns what each switched-on grid did."""
        self.last_arm_report = {}
        generation = self.arm_now(confirm_text, by=by)
        if generation is None:
            return {}
        report = self.last_arm_report
        await self._after_arm(generation, by)
        return report

    async def _after_arm(self, generation: int, by: str) -> None:
        now = self.clock()
        try:
            # Dropped when a kill or disarm is newer (the arm generation).
            if not await self._db(self.runs.write_arm(generation, now)):
                logger.warning(
                    "The arm was not recorded: a newer kill or disarm is stored (generation %d)",
                    generation,
                )
        except Exception as exc:
            # Fail closed: the database says "not armed", so a restart will not re-arm.
            logger.error("Could not record the arm (%s)", type(exc).__name__)
        how = "by operator" if by == "operator" else "re-armed after restart"
        await self._event("warning", f"Engine ARMED ({how})")
        self.alerts.alert(
            "engine_armed",
            "info",
            "Engine ARMED",
            f"The engine was armed ({how}). Switched-on grids trade on paper now.",
        )

    # ------------------------------------------------------------------ disarm (§10.8)

    async def disarm(self, reason: str, *, by: Literal["operator", "system"]) -> None:
        """Disarm: the permit refuses from this instant; the intent is written; every grid
        order is cancelled; the engine is DISARMED once they are gone or after 30 s (their
        cancel requests stay and the order manager keeps sending them). Positions stay."""
        if by == "operator":
            self._operator_action(MSG_OPERATOR_DISARM)
        state = self.state
        if state.kill_state == KillState.RUNNING:
            return  # the kill disarms by itself
        if state.arm_state == ArmState.DISARMING:
            return  # already in progress
        if state.arm_state == ArmState.DISARMED and not self._grid_live():
            return
        generation = state.begin_disarm(reason)
        now = self.clock()
        # Intent first (§10.6), at most intent_write_timeout_s.
        await self._persist_intent(
            lambda: self.runs.write_disarm(generation, now, reason), "disarm", started_at=now
        )
        # The runners stop placing and request their own cancels. Their hook waits for the
        # supervisor's lock (a reload or a range move may hold it, possibly on a slow database),
        # so it is bounded too: the controller's own sweep below covers every live grid order
        # anyway (the cancel requests are idempotent), and must not wait behind it.
        hook = self.spawn(self._tell_supervisor_disarm(), "engine:disarm:grids")
        await self._wait_at_most(hook, self.config.intent_write_timeout_s)
        # The controller's own sweep is bounded the same way. ``om.cancel`` returns only once
        # its request is committed and its first attempt got a rate-gate slot (§6.5): with a
        # database that refuses writes, or Lighter's shared window full, awaiting it here would
        # hold POST /api/engine/disarm (and a lost lease's disarm) for a minute or more. The
        # requests carry on in the background; the order manager keeps every persisted one
        # until its order is terminal, and _finish_disarm waits for the orders to be gone.
        sweep = self.spawn(
            self._cancel_grid_orders(CancelReason.DISARM, reason), "engine:disarm:cancels"
        )
        await self._wait_at_most(sweep, self.config.intent_write_timeout_s)
        self._disarm_task = self.spawn(self._finish_disarm(generation, reason), "engine:disarm")

    async def _tell_supervisor_disarm(self) -> None:
        try:
            await self.supervisor.on_engine_disarm()
        except Exception:
            logger.exception("The grids could not all be told about the disarm")

    async def _cancel_grid_orders(self, reason: CancelReason, detail: str) -> None:
        """A persisted cancel request for every live grid order (idempotent: a record that
        already has one answers ``requested``). Covers grids with no runner too."""
        records = self._grid_live()
        if not records:
            return
        results = await asyncio.gather(
            *(
                self.om.cancel(r.venue, r.account, r.client_id, reason=reason, detail=detail)
                for r in records
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.warning("A disarm cancel failed (%s); it is retried", type(result).__name__)

    async def _wait_grid_orders_gone(self) -> int:
        """Wait until no grid order is live, at most ``disarm_wait_s``; returns how many are
        still live."""
        rounds = max(1, int(self.config.disarm_wait_s / self.config.disarm_poll_s))
        for _ in range(rounds):
            if not self._grid_live():
                return 0
            await self._sleep(self.config.disarm_poll_s)
        return len(self._grid_live())

    async def _finish_disarm(self, generation: int, reason: str) -> None:
        remaining = await self._wait_grid_orders_gone()
        self.state.complete_disarm(generation)
        try:
            await self._db(self.runs.clear_disarm_pending())
        except Exception as exc:
            logger.error("Could not clear the pending disarm (%s)", type(exc).__name__)
        message = f"Engine DISARMED: {reason}"
        if remaining:
            message += f"; {remaining} orders were still being cancelled"
            # Never "cancelled" while some still rest: they can fill until the venue drops them
            # (their cancel requests are persisted and the order manager keeps sending them).
            detail = (
                f"{reason}. {remaining} grid orders are still being cancelled (they can still "
                "fill until then); positions stay open."
            )
        else:
            detail = f"{reason}. The grids' orders are cancelled; positions stay open."
        await self._event("warning", message)
        self.alerts.alert("engine_disarmed", "warning", "Engine DISARMED", detail)

    async def wait_disarm(self) -> None:
        """Wait for a running disarm to finish (tests, boot resume)."""
        task = self._disarm_task
        if task is not None:
            await asyncio.shield(task)

    # ------------------------------------------------------------------ kill (§10.9)

    def never_held_lease(self) -> bool:
        """True for an engine that started without the trading lease (a second engine on the
        same database). Not ``not lease_held()``: that is also true while a lease this engine
        held is lost and being re-acquired, and then this engine's own orders exist and must
        stay killable."""
        return not self.lease.held and not self.lease_lost

    async def kill(self, *, by: Literal["operator", "resume"]) -> None:
        """Start the kill switch (idempotent while it runs): DISARMED at once, the runners
        stop at once, the intent is written (at most 2 s), then venue-wide cancels run in the
        background until nothing can still rest. Positions are never closed.

        Raises ``KillRefused`` (``no_trading_lease``) for an operator kill on an engine that
        never held the trading lease: it has no trading account, so a kill there would cancel
        nothing and report "done" while the trading engine keeps its orders."""
        state = self.state
        if state.kill_state == KillState.RUNNING:
            return
        if by == "operator" and self.never_held_lease():
            # Before anything: no state change, no intent write, no event, no alert.
            raise KillRefused("no_trading_lease", MSG_NO_LEASE_KILL)
        now = self.clock()
        generation = state.begin_kill(now)
        try:
            self.supervisor.halt_for_kill()
        except Exception:
            logger.exception("The grids could not all be halted for the kill switch")
        if by == "operator":
            self._operator_action(MSG_OPERATOR_DISARM)
        self.kill_progress = {}
        self._kill_slow_alerted = set()
        self._kill_slow_checked = False
        # Intent first (§10.6): waits at most intent_write_timeout_s, then carries on.
        await self._persist_intent(
            lambda: self.runs.write_kill(generation, now), "kill", started_at=now
        )
        # The cancels start NOW. The event-log line is queued, never awaited here: on a hung
        # database (SQLite's busy timeout, a Postgres pool or connection that never answers)
        # it would otherwise hold the emergency cancel back (§10.6, D-132). The kill task waits
        # for it (bounded) before writing "done", so a healthy log stays in order.
        self._kill_task = self.spawn(self._run_kill(generation, now), "engine:kill")
        self._kill_started_log = self.spawn(
            self._event("error", "Kill switch: started"), "engine:kill:event"
        )
        self.alerts.alert(  # never blocks
            "kill_started",
            "error",
            "Kill switch started",
            "Every open order on every venue and account is being cancelled; the engine is "
            "DISARMED. Positions are NOT closed.",
        )

    async def _run_kill(self, generation: int, started: datetime) -> None:
        trading = set(self.om.trading_adapters())
        # Defence in depth: an engine that never held the lease cannot reach the trading
        # engine's orders (kill() refuses the operator there; a boot resume needs the lease).
        unreachable = not trading and self.never_held_lease()
        for venue in self.market.venues:
            if not any(key[0] == venue for key in trading):
                self.kill_progress[(venue, "main")] = KillProgress(
                    venue=venue,
                    account="main",
                    state="done",
                    open_orders=0,
                    in_flight=0,
                    unresolved=0,
                    last_error=None,
                    reason=NO_LEASE_UNREACHABLE if unreachable else NO_TRADING_ADAPTER,
                )
        self._kill_slow = self.scheduler.call_at(
            self.scheduler.now() + timedelta(seconds=self.config.kill_slow_after_s),
            self._kill_slow_alert,
        )
        await self.om.kill_cancel_all(on_progress=self._on_kill_progress)
        if self._kill_slow is not None:
            self._kill_slow.cancel()
            self._kill_slow = None
        now = self.clock()
        self.state.finish_kill(generation, now)
        if trading:
            # A finished kill cancelled venue-wide on every trading account: it covers an
            # unfinished kill or disarm of the previous run this start could not resume.
            self.previous_unfinished = None
        cancelled = self._killed_count(started)
        accounts = len(trading)
        if unreachable:
            log_text = (
                "Kill switch: done; this engine does not hold the trading lease, so no order "
                "was reachable from it; engine DISARMED"
            )
            alert_text = (
                "This engine does not hold the trading lease: no order was reachable from it, "
                "and the engine that holds the lease keeps its orders. Use the kill switch "
                "there."
            )
        else:
            log_text = (
                f"Kill switch: done ({cancelled} orders cancelled on {accounts} accounts); "
                "engine DISARMED; positions were NOT closed"
            )
            alert_text = (
                f"{cancelled} orders cancelled on {accounts} accounts. The engine is DISARMED. "
                "Positions were NOT closed: close them yourself if you need to."
            )
        self.alerts.alert("kill_done", "error", "Kill switch done", alert_text)
        # The end-of-kill writes come after the cancels, so they cannot delay them; each is
        # bounded so wait_kill() never hangs on a stalled database (they finish in the
        # background, or fail and are logged: a kill_pending flag left behind only makes the
        # next boot run the kill again, the safe side).
        finish = self.spawn(
            self._record_quietly(
                self.runs.finish_kill(now, started_at=started), "the end of the kill"
            ),
            "engine:kill:finish",
        )
        await self._wait_at_most(finish, self.config.intent_write_timeout_s)
        started_log = self._kill_started_log
        if started_log is not None:  # keep "started" before "done" in the event log
            await self._wait_at_most(started_log, KILL_LOG_WAIT_S)
        done_log = self.spawn(self._event("error", log_text), "engine:kill:event")
        await self._wait_at_most(done_log, KILL_LOG_WAIT_S)

    def _on_kill_progress(self, progress: KillProgress) -> None:
        self.kill_progress[(progress.venue, progress.account)] = progress

    def _kill_slow_alert(self) -> None:
        """``kill_slow`` once per account and kill: at ``kill_slow_after_s`` for every account
        that is not done, then every ``kill_slow_recheck_s`` for any account that becomes
        not done later. Defence in depth: every trading account counts, also one that has
        reported no progress at all (the kill loop reports at the start of every round, so
        that should never happen, but a silent account must never look finished)."""
        first = not self._kill_slow_checked  # the check at kill_slow_after_s
        self._kill_slow_checked = True
        self._kill_slow = None
        if self.state.kill_state != KillState.RUNNING:
            return
        try:
            trading = set(self.om.trading_adapters())
        except Exception:
            logger.exception("The kill switch could not list the trading accounts")
            trading = set()
        after = f"{self.config.kill_slow_after_s:g} s"
        for key in sorted(set(self.kill_progress) | trading):
            if key in self._kill_slow_alerted:
                continue
            progress = self.kill_progress.get(key)
            if progress is not None and progress.state == "done":
                continue
            if progress is None:
                why = "no progress reported yet"
            else:
                why = progress.reason or "still cancelling"
            venue, account = key
            self._kill_slow_alerted.add(key)
            self.alerts.alert(
                "kill_slow",
                "error",
                "Kill switch is slow",
                f"Kill switch not complete after {after if first else 'more than ' + after}: "
                f"{_venue_name(venue)} {account}: {why}",
                key=f"kill_slow:{venue}:{account}",
            )
        self._kill_slow = self.scheduler.call_at(
            self.scheduler.now() + timedelta(seconds=self.config.kill_slow_recheck_s),
            self._kill_slow_alert,
        )

    def _killed_count(self, started: datetime) -> int:
        """Our orders that ended cancelled since the kill started (by its cancel-all or by
        its own cancel requests). Foreign orders the cancel-all removed are not counted."""
        count = 0
        for worker in self.om.workers().values():
            for record in worker.records():
                if (
                    record.state == OrderState.CANCELLED
                    and record.closed_at is not None
                    and record.closed_at >= started
                ):
                    count += 1
        return count

    async def wait_kill(self) -> None:
        task = self._kill_task
        if task is not None:
            await asyncio.shield(task)

    # ------------------------------------------------------------------ boot resume + re-arm

    async def _boot_sequence(self) -> None:
        try:
            await self._boot_resume()
        finally:
            self._boot_resume_done.set()
        await self._rearm()

    async def _boot_resume(self) -> None:
        """Resume the previous run's unfinished kill or disarm (§10.10), before anything can
        arm. Only with the lease: without it, the "previous run" may be the engine that holds
        it right now."""
        previous = self.previous
        if previous is None or not self.lease_held():
            return
        if previous.kill_pending:
            self.boot_resumed = "kill"
            self.alerts.alert(
                "kill_resumed",
                "error",
                "Kill switch resumed",
                "The kill switch had not finished when the engine stopped; it runs again now.",
            )
            await self.kill(by="resume")
        elif previous.disarm_pending:
            self.boot_resumed = "disarm"
            self.boot_resume_running = True
            try:
                await self.disarm(MSG_RESUME_DISARM, by="system")
                await self.wait_disarm()
            finally:
                self.boot_resume_running = False
            self.alerts.alert(
                "disarm_resumed",
                "warning",
                "Disarm resumed",
                "A disarm had not finished when the engine stopped; the grids' orders were "
                "cancelled again.",
            )

    def cancel_rearm_by_setting(self) -> None:
        """The operator switched re-arm off."""
        self._operator_action(MSG_OPERATOR_REARM_OFF)

    async def _rearm(self) -> None:
        """Re-arm after restart, once per boot (§10.10)."""
        if not self.store.auto_rearm:
            self._record_decision(setting_off_decision(), "off")
            await self._event("info", "Re-arm after restart: off")
            await self._store_decision(setting_off_decision())
            return
        self.this_start = _ThisStart(result="pending")
        await self._wait_rearm_ready()
        inputs = await self.gather_rearm_inputs()
        decision = decide_rearm(inputs)
        result: Literal["rearmed", "stayed_disarmed"] = "stayed_disarmed"
        if decision.rearm:
            decision, result = await self._try_rearm(decision)
        self._record_decision(decision, result)
        await self._store_decision(decision)
        if result == "rearmed":
            text = "Re-armed after restart: every check passed."
            level = "warning"
        else:
            text = "Stayed DISARMED after restart: " + "; ".join(decision.reasons)
            level = "warning"
        await self._event(level, text)
        self.alerts.alert("rearm", "info" if result == "rearmed" else "warning", "Re-arm", text)

    async def _try_rearm(self, decision: RearmDecision) -> tuple[RearmDecision, Any]:
        # The final check, synchronous with the arm (no await in between): an operator action
        # or a kill since the decision keeps the engine disarmed. The setting is read again
        # too (belt and braces: the API cancels this start's re-arm before it writes "off").
        if (
            self.rearm_cancelled_reason is not None
            or not self.store.auto_rearm
            or self.state.kill_state != KillState.IDLE
            or self.state.arm_state != ArmState.DISARMED
            or not self.lease_held()
        ):
            detail = self.rearm_cancelled_reason or (
                MSG_OPERATOR_REARM_OFF
                if not self.store.auto_rearm
                else "The operator or the engine acted just before the re-arm."
            )
            return _with_failed(decision, "operator_action", detail), "stayed_disarmed"
        try:
            generation = self.arm_now("ARM", by="auto")
        except ArmRefused as refused:
            detail = " ".join((refused.message, *refused.reasons))
            return _with_failed(decision, "operator_action", detail), "stayed_disarmed"
        if generation is not None:
            await self._after_arm(generation, "auto")
        return decision, "rearmed"

    def _record_decision(self, decision: RearmDecision, result: Any) -> None:
        self.this_start = _ThisStart(
            result=result,
            decided_at=self.clock(),
            reasons=decision.reasons,
            checks=decision.checks,
        )

    async def _store_decision(self, decision: RearmDecision) -> None:
        try:
            await self._db(self.runs.store_rearm(decision))
        except Exception as exc:
            logger.error("Could not store the re-arm decision (%s)", type(exc).__name__)

    async def _enabled_grids(self) -> list[GridRow]:
        async with self.db_busy.track(), self.sessionmaker() as session:
            return list(
                (
                    await session.scalars(
                        select(GridRow).where(GridRow.enabled.is_(True)).order_by(GridRow.id)
                    )
                ).all()
            )

    async def _wait_rearm_ready(self) -> None:
        """At most ``rearm_ready_wait_s``: the boot reconciliation, a live book for every
        switched-on grid, and no fill still being applied."""
        rounds = max(1, int(self.config.rearm_ready_wait_s / self.config.rearm_poll_s))
        for _ in range(rounds):
            if await self._rearm_ready():
                return
            await self._sleep(self.config.rearm_poll_s)

    async def _rearm_ready(self) -> bool:
        if not self.om.boot_reconciled:
            return False
        try:
            grids = await self._enabled_grids()
        except Exception:
            return False
        for grid in grids:
            if self.market.live_book(VenueId(grid.venue), grid.symbol) is None:
                return False
        summaries = self.supervisor.summaries()
        return all(getattr(s, "settling_rungs", 0) == 0 for s in summaries.values())

    async def gather_rearm_inputs(self) -> RearmInputs:
        """Everything ``decide_rearm`` needs, read now (fail closed on every read error)."""
        now = self.clock()
        previous = self.previous
        try:
            earlier = await self._db(self.runs.lease_starts_since(now - RESTART_WINDOW))
        except Exception:
            earlier = 10**6  # unknown: fail the restart-loop check
        accounts = tuple(
            AccountReconcileFacts(
                venue=venue,
                account=account,
                ok=self.om.boot_reconciled_ok(venue, account),
                error=self._report_error((venue, account)),
            )
            for venue, account in self.om.trading_adapters()
        )
        problems: tuple[str, ...] = ()
        try:
            grids = await self._enabled_grids()
        except Exception:
            grids = []
            problems = ("The switched-on grids could not be read.",)
        grid_accounts = {(VenueId(g.venue), g.account) for g in grids}
        try:
            open_rows = await self._db(
                stored_mismatches(self.sessionmaker, open_only=True, limit=500)
            )
            problems = (*problems, *problems_on_accounts(open_rows, grid_accounts))
        except Exception:
            problems = (*problems, "The open reconciliation problems could not be read.")
        summaries = self.supervisor.summaries()
        stopped_at = (previous.ended_at or previous.last_alive_at) if previous is not None else now
        since = stopped_at - timedelta(minutes=1)
        candle_cache: dict[tuple[VenueId, str], list[Any] | None] = {}
        facts: list[GridRearmFacts] = []
        in_transit = any(getattr(s, "settling_rungs", 0) for s in summaries.values())
        for grid in grids:
            venue = VenueId(grid.venue)
            market_type = MarketType(grid.market_type)
            key = _position_key(grid.symbol, market_type)
            summary = summaries.get(grid.id)
            inventory = Decimal(getattr(summary, "inventory_size", 0) or 0)
            live = [r for r in self._grid_live() if r.owner.grid_id == grid.id]
            live_bids = sum(1 for r in live if r.owner.purpose == OrderPurpose.BID)
            has_orders_or_inventory = bool(live) or inventory > 0
            has_exposure = inventory > 0 or live_bids > 0
            boot = self.boot_runtime.get(grid.id)
            stop_state = getattr(summary, "stop_state", None) or (
                boot.stop_state if boot else "none"
            )
            if boot is not None and boot.stop_state in ("exiting", "hit"):
                stop_state = boot.stop_state
            stop_price = getattr(summary, "stop_price", None)
            if stop_price is None and boot is not None:
                stop_price = boot.stop_price
            try:
                expected_map = self.supervisor.expected_positions(venue, grid.account)
                expected = expected_amount(expected_map, key)
            except Exception:
                expected = None
            if expected is None:
                in_transit = True
            current = self._current_price(venue, grid.symbol)
            high = low = None
            if has_orders_or_inventory or (stop_price is not None and has_exposure):
                candles = await self._downtime_candles(venue, grid.symbol, candle_cache)
                if candles is not None:
                    # (None, None) unless the candles cover the whole downtime, minute by
                    # minute: a partial or empty answer fails price_move and stop_loss closed.
                    high, low = downtime_extremes(candles, current, since=since, now=now)
            facts.append(
                GridRearmFacts(
                    grid_id=grid.id,
                    venue=venue,
                    account=grid.account,
                    symbol=grid.symbol,
                    position_key=key,
                    market_ready=self.market.live_book(venue, grid.symbol) is not None,
                    has_orders_or_inventory=has_orders_or_inventory,
                    has_exposure=has_exposure,
                    last_ref_price=boot.last_ref_price if boot is not None else None,
                    stop_state=str(stop_state),
                    stop_price=stop_price,
                    venue_position=self._venue_position(venue, grid.account, key),
                    expected_position=expected,
                    downtime_high=high,
                    downtime_low=low,
                    current_price=current,
                )
            )
        return RearmInputs(
            now=now,
            setting_on=self.store.auto_rearm,
            mode=self.state.trading_mode,
            lease_held=self.lease_held(),
            previous=previous,
            rearm_cancelled_reason=self.rearm_cancelled_reason,
            earlier_starts=earlier,
            accounts=accounts,
            problems=problems,
            fills_in_transit=in_transit,
            grids=tuple(facts),
        )

    def _current_price(self, venue: VenueId, symbol: str) -> Decimal | None:
        try:
            book = self.market.live_book(venue, symbol)
            ticker = self.market.live_ticker(venue, symbol)
            return reference_price(
                BookSnapshot.from_order_book(book) if book is not None else None,
                TickerPrices(mid=ticker.mid, last=ticker.last, mark=ticker.mark)
                if ticker is not None
                else None,
            )
        except Exception:
            return None

    async def _downtime_candles(
        self,
        venue: VenueId,
        symbol: str,
        cache: dict[tuple[VenueId, str], list[Any] | None],
    ) -> list[Any] | None:
        if (venue, symbol) in cache:
            return cache[(venue, symbol)]
        try:
            # The newest 32 one-minute candles: the downtime is under 30 min (else the
            # downtime check fails anyway), so with the 1-minute margin they cover it when the
            # venue sends every minute; downtime_extremes checks that they really do.
            candles: list[Any] | None = list(
                await self.market.candles(venue, symbol, Timeframe.M1, limit=32)
            )
        except Exception as exc:
            logger.warning(
                "Re-arm could not read %s %s candles (%s)", venue.value, symbol, type(exc).__name__
            )
            candles = None
        cache[(venue, symbol)] = candles
        return candles

    def _venue_position(self, venue: VenueId, account: str, key: str) -> Decimal | None:
        """The paper account's amount on ``key`` (perp size, or the spot base balance)."""
        if self.broker is None:
            return None
        try:
            view = self.broker.account_view(venue, account)
        except Exception:
            return None
        if key.startswith("spot:"):
            base = key.split(":", 1)[1]
            for balance in view.balances:
                if balance.asset == base:
                    return Decimal(balance.total)
            return Decimal("0")
        for position in view.positions:
            if position.symbol == key and position.market_type == MarketType.PERP:
                return Decimal(position.size)
        return Decimal("0")

    # ------------------------------------------------------------------ the lease (§10.2)

    async def check_lease(self) -> None:
        """Every 10 s (the engine loop): notice a lost lease, and try to get it back."""
        if not self.lease.held and not self.lease_lost:
            return  # never held at start: market data only until a restart
        if not self.lease_lost:
            if await self.lease.check():
                return
            await self._on_lease_lost()
            return
        if await self.lease.acquire():
            await self._on_lease_regained()

    async def _on_lease_lost(self) -> None:
        self.lease_lost = True
        self.lease_reconciled = False
        self.state.set_lease(False, lost=True)
        logger.error("The trading lease was lost: disarming and halting the paper venues")
        self.alerts.alert(
            "lease_lost",
            "error",
            "Trading lease lost",
            "This engine lost its trading lease on the database. It is DISARMED and its paper "
            "venues halt until the lease is back.",
        )
        # The disarm (and its cancels) first; the event-log line is queued, never awaited
        # before it: a lost lease often means a database in trouble, and an event-log write
        # that hangs there must not hold the cancels back (§10.6, the same rule as the kill).
        self.spawn(
            self._event("error", "Trading lease lost: engine DISARMED, paper venues halted"),
            "engine:lease:event",
        )
        await self.disarm(MSG_LEASE_LOST, by="system")

    async def _on_lease_regained(self) -> None:
        self.lease_lost = False
        self.state.set_lease(True)
        self.alerts.alert(
            "lease_regained",
            "warning",
            "Trading lease regained",
            "This engine holds its trading lease again. The paper venues reload from the store "
            "and every account is reconciled before arming is possible.",
        )
        await self._event("warning", "Trading lease regained")
        await self.reconcile_after_lease()

    async def reconcile_after_lease(self) -> None:
        """After the lease came back: arming waits for one fully successful reconciliation."""
        if self.lease_reconciled or self.lease_lost:
            return
        try:
            reports = await self.om.reconcile_all("boot")
        except Exception as exc:
            logger.error("Reconciliation after the lease came back failed (%s)", type(exc).__name__)
            return
        if all(report.ok for report in reports):
            self.lease_reconciled = True

    # ------------------------------------------------------------------ order listener

    def on_order(self, order: ManagedOrder, previous: OrderState | None) -> None:
        return None

    def on_fill(self, fill: FillRecord) -> None:
        """Batch the fills of each grid into one ``paper_fills`` alert at most every 30 s."""
        owner = fill.owner
        if owner is None or owner.grid_id is None or self._stopped:
            return
        batch = self._fills.setdefault(owner.grid_id, _FillBatch())
        batch.fills.append(fill)
        if batch.timer is not None:
            return
        now = self.scheduler.now()
        when = now + timedelta(seconds=1)
        if batch.last_sent is not None:
            when = max(when, batch.last_sent + timedelta(seconds=self.config.fill_alert_every_s))
        grid_id = owner.grid_id
        batch.timer = self.scheduler.call_at(when, lambda: self._flush_fills(grid_id))

    def _flush_fills(self, grid_id: int) -> None:
        batch = self._fills.get(grid_id)
        if batch is None:
            return
        batch.timer = None
        fills, batch.fills = batch.fills, []
        if not fills:
            return
        batch.last_sent = self.scheduler.now()
        shown = [
            f"{f.side.value} {decimal_to_plain_str(f.size)} @ {decimal_to_plain_str(f.price)}"
            for f in fills[:10]
        ]
        if len(fills) > 10:
            shown.append(f"and {len(fills) - 10} more")
        summary = self.supervisor.summaries().get(grid_id)
        tail = ""
        if summary is not None:
            realised = Decimal(getattr(summary, "realised_pnl_usd", 0) or 0)
            tail = f"; cycles {getattr(summary, 'cycles', 0)}, realised ${fixed2(realised)}"
        self.alerts.alert(
            "paper_fills",
            "info",
            f"Grid {grid_id} fills",
            f"{len(fills)} fills: {', '.join(shown)}{tail}",
            grid_id=grid_id,
        )

    def on_reconciled(self, report: ReconcileReport) -> None:
        key = (report.venue, report.account)
        self.last_reports[key] = report
        if report.trigger == "boot" and self.boot_reconciled_at is None and self.om.boot_reconciled:
            self.boot_reconciled_at = report.finished_at

    # ------------------------------------------------------------------ venue connection alerts

    def on_venue_connection(self, venue: VenueId, connected: bool, reason: str | None) -> None:
        """From the hub (at its debounced connected / disconnected points)."""
        if self._stopped:
            return
        venue = VenueId(venue)
        timer = self._venue_down.pop(venue, None)
        if timer is not None:
            timer.cancel()
        if connected:
            if venue in self._venue_alerted:
                self._venue_alerted.discard(venue)
                self.alerts.alert(
                    "venue_reconnected",
                    "info",
                    f"{_venue_name(venue)} reconnected",
                    f"{_venue_name(venue)} market data is back.",
                    key=f"venue_reconnected:{venue.value}",
                )
            return

        def fire() -> None:
            self._venue_down.pop(venue, None)
            self._venue_alerted.add(venue)
            self.alerts.alert(
                "venue_disconnected",
                "warning",
                f"{_venue_name(venue)} disconnected",
                f"{_venue_name(venue)} market data has been disconnected for more than "
                f"{self.config.venue_down_alert_s:g} s ({reason or 'no reason given'}). Grids "
                "there place nothing new.",
                key=f"venue_disconnected:{venue.value}",
            )

        self._venue_down[venue] = self.scheduler.call_at(
            self.scheduler.now() + timedelta(seconds=self.config.venue_down_alert_s), fire
        )

    def check_rate_gates(self) -> None:
        """The engine loop: a rate gate whose oldest request waited more than a minute."""
        for snapshot in self.om.rate_snapshot():
            key = (snapshot.venue, snapshot.account)
            waited = snapshot.oldest_wait_s
            if waited is not None and waited > self.config.rate_wait_alert_s:
                if key not in self._rate_alerted:
                    self._rate_alerted.add(key)
                    self.alerts.alert(
                        "rate_limited",
                        "warning",
                        f"{_venue_name(snapshot.venue)} rate limit",
                        f"Requests to {_venue_name(snapshot.venue)} {snapshot.account} have "
                        f"waited {waited:.0f} s for the rate budget.",
                        key=f"rate_limited:{snapshot.venue.value}:{snapshot.account}",
                    )
            else:
                self._rate_alerted.discard(key)

    # ------------------------------------------------------------------ status (§11.1)

    def status(self, arm_report: Mapping[int, Any] | None = None) -> EngineControlStatus:
        state = self.state
        settings = self.settings
        return EngineControlStatus(
            trading_mode=state.trading_mode,
            arm_state=state.arm_state.value,
            armed_since=state.armed_since,
            disarm_reason=state.disarm_reason,
            lease=LeaseOut(
                held=self.lease_held(),
                kind=self.lease.kind,
                message=None if self.lease_held() else self._lease_message(),
                lost=self.lease_lost,
            ),
            kill=KillOut(
                state=state.kill_state.value,
                kill_allowed=not self.never_held_lease(),
                started_at=state.kill_started_at,
                finished_at=state.kill_finished_at,
                accounts=[
                    KillAccountOut(
                        venue=p.venue,
                        account=p.account,
                        state=p.state,
                        open_orders=p.open_orders,
                        in_flight=p.in_flight,
                        unresolved=p.unresolved,
                        last_error=p.last_error,
                        reason=p.reason,
                    )
                    for _, p in sorted(self.kill_progress.items())
                ],
            ),
            disarm=DisarmOut(
                cancelling=sum(
                    1 for r in self._grid_live() if r.cancel_reason == CancelReason.DISARM
                )
            ),
            boot=BootOut(
                reconciled=bool(self.om.boot_reconciled),
                ok=self._boot_ok(),
                reconciled_at=self.boot_reconciled_at,
                orders_from_previous_run=self.orders_from_previous_run,
                resumed=self.boot_resumed,
            ),
            auto_rearm=AutoRearmOut(
                enabled=self.store.auto_rearm,
                this_start=RearmThisStartOut(
                    result=self.this_start.result,
                    decided_at=self.this_start.decided_at,
                    reasons=list(self.this_start.reasons),
                    checks=[
                        RearmCheckOut(name=c.name, ok=c.ok, detail=c.detail)
                        for c in self.this_start.checks
                    ],
                ),
            ),
            park_far_exits_bps=self.store.park_far_exits_bps,
            discord=self._discord_out(),
            paper=PaperEngineOut(
                fees=[
                    PaperFeeOut(
                        venue=row.venue,
                        market_type=row.market_type,
                        maker_bps=_bps(row.maker),
                        taker_bps=_bps(row.taker),
                        overridden=row.overridden,
                        below_default=row.below_default,
                    )
                    for row in paper_fee_table(settings)
                ]
                if state.trading_mode == TradingMode.PAPER
                else [],
                halted=self._halted(),
                latency_ms=settings.paper_latency_ms,
                latency_below_default=settings.paper_latency_ms < DEFAULT_LATENCY_MS,
            ),
            rate_budgets=[
                RateBudgetOut(
                    venue=snap.venue,
                    account=snap.account,
                    waiting=snap.waiting,
                    oldest_wait_s=snap.oldest_wait_s,
                    windows=[
                        RateWindowOut(
                            name=w.name,
                            window_seconds=w.window_seconds,
                            limit=w.limit,
                            venue_limit=w.venue_limit,
                            used=w.used,
                            used_by=RateWindowUsedBy(
                                orders=int(w.used_by.get("orders", 0)),
                                cancels=int(w.used_by.get("cancels", 0)),
                                reads=int(w.used_by.get("reads", 0)),
                            ),
                            remaining=w.remaining,
                        )
                        for w in snap.windows
                    ],
                )
                for snap in self.om.rate_snapshot()
            ],
            open_orders=state.open_orders,
            grids_running=state.grids_running,
            grids_total=state.grids_total,
            parked_exits=state.parked_exits,
            arm_report=None if arm_report is None else _arm_report(arm_report),
            server_time=self.clock(),
        )

    def _lease_message(self) -> str:
        if self.lease_lost:
            return "This engine lost its trading lease; it is trying to get it back."
        return MSG_LEASE_NOT_HELD

    def _boot_ok(self) -> bool | None:
        keys = list(self.om.trading_adapters())
        if not keys:
            return None
        if not self.om.boot_reconciled:
            return None
        return all(self.om.boot_reconciled_ok(*key) for key in keys)

    def _discord_out(self) -> DiscordOut:
        status = self.alerts.status()
        last = status.last_test
        return DiscordOut(
            configured=status.configured,
            source=status.source,
            hint=status.hint,
            failing=status.failing,
            last_test=None
            if last is None
            else DiscordLastTestOut(ok=last.ok, at=last.at, message=last.message),
        )

    def _halted(self) -> list[PaperHaltOut]:
        if self.broker is None:
            return []
        try:
            halted = self.broker.halted()
        except Exception:
            return []
        return [
            PaperHaltOut(venue=venue, reason=reason, since=self.broker.halted_since(venue))
            for venue, reason in sorted(halted.items())
        ]


def _bps(fraction: Decimal) -> Decimal:
    with grid_context():
        return Decimal(canon(fraction * BPS))


def _arm_report(report: Mapping[int, Any]) -> list[ArmReportEntry]:
    entries: list[ArmReportEntry] = []
    for grid_id, result in sorted(report.items()):
        mode = getattr(result, "mode", None)
        entries.append(
            ArmReportEntry(
                grid_id=int(grid_id),
                started=bool(getattr(result, "ok", False)),
                mode=getattr(mode, "value", mode),
                reasons=[str(r) for r in getattr(result, "reasons", ())],
                warnings=[str(w) for w in getattr(result, "warnings", ())],
            )
        )
    return entries


def _with_failed(decision: RearmDecision, name: str, detail: str) -> RearmDecision:
    """``decision`` with check ``name`` failed (the final synchronous check before arming)."""
    checks = tuple(
        replace(check, ok=False, detail=detail) if check.name == name else check
        for check in decision.checks
    )
    reasons = tuple(check.detail for check in checks if not check.ok)
    return RearmDecision(rearm=False, checks=checks, reasons=reasons)
