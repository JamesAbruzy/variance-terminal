"""The grid supervisor: every grid's runner, and what the rest of the engine asks about grids
(Phase 4 contract §9.2, §9.12, §9.13; D-110, D-127, D-133).

The control layer and the API talk to grids only through this class:

- **switching**: ``enable`` (the arm check first), ``disable`` (cancels the grid's orders),
  ``reload`` inside ``reload_guard`` (saving a running grid applies the new settings at once);
- **the engine's switches**: ``on_engine_armed`` (synchronous: activates every switched-on
  grid), ``on_engine_disarm`` (every grid's orders are cancelled, positions stay),
  ``halt_for_kill`` (synchronous: everything stops placing at once; the kill switch cancels
  venue-wide itself);
- **gates for the trading permit and the risk engine**: ``grid_gate``, ``rung_facts``,
  ``exposure``, ``expected_positions`` (reconciliation), ``blocking_mismatch``;
- **views**: ``summaries``, ``detail``, ``counters``, ``delete_check``, ``rearm_facts``;
- **maintenance**: ``reset_inventory`` (paper reset), ``adopt_position``.

``enable``, ``disable``, ``reload`` (with its guard), ``reset_inventory``, ``adopt_position``
and ``on_engine_disarm`` run under ONE supervisor lock, so a double-clicked switch cannot pass
the one-grid-per-market check twice. ``on_engine_armed`` and ``halt_for_kill`` are synchronous
and take no lock: a kill must never wait behind anything.

Without the trading lease (another engine trades this database, D-134) the supervisor is
READ-ONLY: it loads and reports the stored figures, applies nothing and starts no runner.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.core.money import computed_notional
from app.core.scheduler import Scheduler, sleep_until
from app.db.models import GridRow
from app.domain.enums import MarketType, OrderState, TradingMode, VenueId
from app.engine.market_data.listeners import MarketView
from app.grid.config import GridConfig
from app.grid.numeric import grid_context
from app.grid.store import (
    GridNotFound,
    GridRecord,
    GridRowInvalid,
    abort_stop_exit,
    get_grid,
    grid_label,
    set_enabled,
)
from app.orders.manager import OrderManager
from app.orders.store import BusyCounter
from app.orders.types import (
    AlertSink,
    CancelReason,
    OrderOwner,
    OrderPurpose,
    Priority,
    RequestKind,
)
from app.paper.broker import PaperBroker
from app.paper.config import PAPER_COLLATERAL
from app.paper.fees import paper_fee_table
from app.strategies.grid.checks import (
    MSG_LEASE,
    MSG_LIVE_MODE,
    ArmCheckInputs,
    EnableResult,
    arm_check,
)
from app.strategies.grid.inventory import unrealised
from app.strategies.grid.planner import position_cap
from app.strategies.grid.protocols import AccountFees, EngineGate, PaperAccounts
from app.strategies.grid.runner import AdoptPrice, GridBusy, GridRunner, RunnerConfig
from app.strategies.grid.snapshot import GridRuntimeDetail, GridRuntimeSummary
from app.strategies.grid.status import RunnerMode
from app.strategies.grid.stoploss import StopPriceUnknown
from app.strategies.grid.store import GridRuntime, RunnerStore
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "BLOCKING_MISMATCH_KINDS",
    "AdoptRefused",
    "DeleteCheck",
    "EnableResult",
    "GridBusy",
    "GridExposure",
    "GridExposureEntry",
    "GridRearmFacts",
    "GridSupervisor",
    "NoPositionMismatch",
    "RungFacts",
    "RunnerConfig",
    "RunnerMode",
    "SupervisorCounters",
]

_T = TypeVar("_T")
ZERO = Decimal(0)
# An open mismatch of one of these kinds naming a grid pauses its bids (D-117).
BLOCKING_MISMATCH_KINDS: frozenset[str] = frozenset(
    {"position_mismatch", "terminal_but_open", "fills_missing"}
)
RUNNING_MODES = frozenset({RunnerMode.ACTIVE, RunnerMode.REBALANCING, RunnerMode.STOP_EXIT})


# --------------------------------------------------------------------------- answers


@dataclass(frozen=True)
class RungFacts:
    """What the risk engine's provenance check (§10.4 check 9) needs about one order's rung.

    ``price``/``size``/``tp_price`` are the rung's (current ladder or carry-over row); None when
    the rung does not exist. ``held`` is what the rung holds from APPLIED fills (a settling rung
    has fills in transit: ``settling``). ``live_client_ids`` are the rung's live orders in the
    order manager's records."""

    grid_id: int
    venue: VenueId
    account: str
    symbol: str
    market_type: MarketType
    mode: RunnerMode
    current_epoch: int
    epoch: int | None
    index: int | None
    known: bool
    carry_over: bool
    price: Decimal | None
    size: Decimal | None
    tp_price: Decimal | None
    lot_floor: Decimal | None  # the take-profit floor of lots bought above the rung (D-136)
    held: Decimal
    settling: bool
    live_client_ids: tuple[str, ...]
    grid_open_qty: Decimal  # every open lot of the grid (a stop exit sells at most this)
    rest_cap: int | None  # the grid's order cap (max open orders, the venue's cap)
    position_cap: Decimal  # max_position_usd, or total_usd (D-111)
    held_cost: Decimal  # Σ qty_open × price over the grid's open lots
    unsettled_buy_cost: Decimal  # Σ unsettled × price over its buy orders
    post_only_cushion_bps: Decimal
    take_profit_bps: Decimal


@dataclass(frozen=True)
class GridExposureEntry:
    grid_id: int
    venue: VenueId
    account: str
    symbol: str
    held_cost: Decimal
    unsettled_buy_cost: Decimal
    inventory_value: Decimal  # Σ qty_open × the reference price (held cost without a price)
    position_cap: Decimal


@dataclass(frozen=True)
class GridExposure:
    """Every grid's inventory figures (risk checks 14 and 16)."""

    grids: Mapping[int, GridExposureEntry]

    @property
    def inventory_value_usd(self) -> Decimal:
        total = ZERO
        for entry in self.grids.values():
            total += entry.inventory_value
        return total


@dataclass(frozen=True)
class SupervisorCounters:
    running: int  # grids in ACTIVE, REBALANCING or STOP_EXIT
    enabled: int  # grids switched on
    parked_exits: int  # PARKED rungs over every grid
    settling: int  # SETTLING rungs over every grid


@dataclass(frozen=True)
class DeleteCheck:
    """May the grid be deleted? (§11.3: 409 grid_running / grid_has_inventory)."""

    grid_id: int
    enabled: bool
    open_orders: int
    unsettled_fills: bool
    inventory: Decimal
    base: str

    @property
    def running(self) -> bool:
        """Switched on, or orders still open, or fills not applied yet: refuse."""
        return self.enabled or self.open_orders > 0 or self.unsettled_fills

    @property
    def has_inventory(self) -> bool:
        return self.inventory > 0


@dataclass(frozen=True)
class GridRearmFacts:
    """What re-arm after a restart (§10.10) checks per switched-on grid."""

    grid_id: int
    venue: VenueId
    account: str
    symbol: str
    market_type: MarketType
    position_key: str
    enabled: bool
    live_orders: int
    open_qty: Decimal
    settling: bool
    has_exposure: bool
    stop_state: str
    stop_price: Decimal | None
    last_ref_price: Decimal | None
    last_ref_at: datetime | None


class AdoptRefused(Exception):
    def __init__(self, reasons: list[str] | tuple[str, ...]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


class NoPositionMismatch(Exception):
    def __init__(self, grid_id: int) -> None:
        super().__init__(f"Grid {grid_id} has no open position mismatch to adopt.")
        self.grid_id = grid_id


# --------------------------------------------------------------------------- the supervisor


class GridSupervisor:
    def __init__(
        self,
        *,
        om: OrderManager,
        market: MarketView,
        paper: PaperBroker | None,
        accounts: PaperAccounts,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        scheduler: Scheduler,
        settings: Settings,
        engine: EngineGate,
        alerts: AlertSink,
        fees: AccountFees,
        config: RunnerConfig = RunnerConfig(),
    ) -> None:
        self.om = om
        self.market = market
        self.paper = paper
        self.accounts = accounts
        self.sessionmaker = sessionmaker
        self.clock = clock
        self.scheduler = scheduler
        self.settings = settings
        self.engine = engine
        self.alerts = alerts
        self.fees = fees
        self.config = config
        self.busy = BusyCounter()
        self.store = RunnerStore(sessionmaker, mode=om.mode, busy=self.busy)
        self._runners: dict[int, GridRunner] = {}
        self._lock = asyncio.Lock()
        self._guarded: int | None = None
        self.read_only = False
        self._started = False
        self.counters_version = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        probe = getattr(scheduler, "add_idle_probe", None)
        if callable(probe):
            probe(self.idle)

    # ------------------------------------------------------------------ lifecycle

    def idle(self) -> bool:
        """For the replay harness: no database work and no runner with work queued."""
        return self.busy.idle() and all(runner.idle() for runner in list(self._runners.values()))

    async def start(self) -> None:
        """Load every grid; a runner (OBSERVE) per switched-on grid, STOPPING for a switched-off
        grid with live orders; apply every owned fill without a marker. Read-only without the
        trading lease."""
        if self._started:
            return
        self._started = True
        self.read_only = not self.engine.lease_held()
        if self.read_only:
            logger.warning("Grid supervisor is read-only: this engine does not hold the lease")
        for grid_id in await self._grid_ids():
            try:
                record = await self._db(get_grid(self.sessionmaker, grid_id))
            except GridRowInvalid:
                logger.error("Grid %d cannot run: its stored settings do not validate", grid_id)
                continue
            except GridNotFound:
                continue
            await self._add_runner(record)

    async def _grid_ids(self) -> list[int]:
        async with self.busy.track(), self.sessionmaker() as session:
            return [
                int(i)
                for i in (await session.scalars(select(GridRow.id).order_by(GridRow.id))).all()
            ]

    async def _add_runner(self, record: GridRecord) -> GridRunner:
        now = self.scheduler.now()
        loaded = await self.store.load(record.id, now)
        runtime: GridRuntime | None = loaded.runtime
        if runtime is None:
            if self.read_only:
                runtime = GridRuntime(grid_id=record.id, config_revision=record.revision)
            else:
                runtime = await self.store.create_runtime(record.id, record.revision, now)
        live = [o for o in self.om.owned(record.id) if o.live]
        if record.enabled:
            mode = RunnerMode.OBSERVE
        elif live:
            mode = RunnerMode.STOPPING
        else:
            mode = RunnerMode.STOPPED
        runner = GridRunner(
            self, record, loaded, runtime, initial_mode=mode, read_only=self.read_only
        )
        self._runners[record.id] = runner
        await runner.start()
        return runner

    async def stop(self) -> None:
        """Runners stop planning; their orders are NOT cancelled (D-103)."""
        for runner in list(self._runners.values()):
            await runner.stop()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _db(self, work: Awaitable[_T]) -> _T:
        """Database work of the supervisor itself, counted as busy (the replay harness waits
        for it before moving virtual time)."""
        async with self.busy.track():
            return await work

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """A background task of the supervisor itself, in a fresh context."""
        task = asyncio.get_running_loop().create_task(coro, context=contextvars.Context())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def runner(self, grid_id: int) -> GridRunner | None:
        return self._runners.get(grid_id)

    def runners(self) -> list[GridRunner]:
        return list(self._runners.values())

    def counters_changed(self) -> None:
        self.counters_version += 1

    async def forget(self, grid_id: int) -> None:
        """The grid was deleted: stop following it (its runtime rows are gone with it)."""
        async with self._lock:
            runner = self._runners.pop(grid_id, None)
            if runner is not None:
                await runner.stop()

    async def drop_if_deleted(self, grid_id: int) -> None:
        """A runner found its runtime row gone. A deleted grid is forgotten; if the grid still
        exists the runner's state is broken and it goes to ERROR (fail closed)."""
        try:
            await self._db(grid_label(self.sessionmaker, grid_id))
        except GridNotFound:
            runner = self._runners.pop(grid_id, None)
            if runner is not None:
                await runner.stop()
            logger.info("Grid %d was deleted: no longer followed", grid_id)
            return
        runner = self._runners.get(grid_id)
        if runner is not None:
            runner._enter_error("The grid's runtime record is missing from the database.")

    # ------------------------------------------------------------------ switching

    async def enable(self, grid_id: int) -> EnableResult:
        """Switch a grid on: the arm check (whether or not the engine is armed), then the
        switch, then the activation (§9.12). Refused grids stay off."""
        async with self._lock:
            if self.read_only or not self.engine.lease_held():
                return EnableResult(False, None, (MSG_LEASE,))
            if self.settings.trading_mode != TradingMode.PAPER:
                return EnableResult(False, None, (MSG_LIVE_MODE,))
            record = await self._db(get_grid(self.sessionmaker, grid_id))
            runner = self._runners.get(grid_id)
            if runner is None:
                runner = await self._add_runner(record)
            if runner.mode == RunnerMode.STOPPING:
                return EnableResult(
                    False,
                    runner.mode,
                    (
                        f"Grid {grid_id} is still switching off (cancelling its orders); switch "
                        "it on again once that has finished.",
                    ),
                )
            if runner.record.enabled and runner.mode != RunnerMode.STOPPED:
                return EnableResult(True, runner.mode)
            if record.revision != runner.record.revision:
                runner.pending_record = record
            check = self.arm_check(grid_id)
            if not check.ok:
                return check
            stored = await self._db(
                set_enabled(self.sessionmaker, grid_id, True, self.scheduler.now())
            )
            runner.on_enabled(stored)
            result = runner.activate()
            await runner.ensure_subscriptions()
            self.counters_changed()
            return EnableResult(
                ok=True,
                mode=runner.mode,
                reasons=result.reasons if not result.ok else (),
                issues=check.issues,
                warnings=check.warnings,
            )

    async def disable(self, grid_id: int, *, reason: str) -> None:
        """Switch a grid off: its orders are cancelled (STOPPING, then STOPPED); positions
        stay. During a stop exit the exit is abandoned (``stop_state = hit``).

        Fail closed (Phase 4 review, round 2): the runner is switched off IN MEMORY first,
        before this waits for the supervisor's lock (a reload can hold it for 30 s) or the
        database: from that moment the permit refuses its orders and it cancels what rests.
        Then the switch is stored. A write that fails is retried in the background (an alert
        after 3 failures) while the grid stays off in memory, and the error is raised to the
        caller; a restart before it lands boots the grid DISARMED, so it places nothing."""
        first = self._runners.get(grid_id)
        first_on = first is not None and (first.record.enabled or first.mode != RunnerMode.STOPPED)
        first_aborting = False
        if first is not None and first_on:
            first_aborting = first.stop_state_for_disable()
            first.on_disabled(stop_aborted=first_aborting)
            self.counters_changed()
        async with self._lock:
            runner = self._runners.get(grid_id)
            if runner is None:
                record = await self._db(get_grid(self.sessionmaker, grid_id))
                if record.enabled:
                    await self._db(
                        set_enabled(self.sessionmaker, grid_id, False, self.scheduler.now())
                    )
                return
            same = runner is first
            needs_write = same and first_on
            aborting = same and first_aborting
            if runner.record.enabled or runner.mode not in (
                RunnerMode.STOPPED,
                RunnerMode.STOPPING,
            ):
                # Switched on again while this waited for the lock: off again, now.
                aborting = aborting or runner.stop_state_for_disable()
                runner.on_disabled(stop_aborted=aborting)
                needs_write = True
            if not needs_write:
                return  # it was already off
            try:
                await self._store_switch_off(grid_id, aborting=aborting)
            except GridNotFound:
                raise
            except Exception:
                self._retry_switch_off(grid_id, aborting=aborting)
                raise
            self._after_switch_off(runner, aborting=aborting)
            runner._log("info", f"Grid {grid_id} switched off: {reason}")
            self.counters_changed()

    async def _store_switch_off(self, grid_id: int, *, aborting: bool) -> None:
        now = self.scheduler.now()
        if aborting:
            await self._db(abort_stop_exit(self.sessionmaker, grid_id, now))
        else:
            await self._db(set_enabled(self.sessionmaker, grid_id, False, now))

    def _after_switch_off(self, runner: GridRunner, *, aborting: bool) -> None:
        if not aborting:
            return
        left = runner.open_qty()
        runner._alert(
            "grid_stop_loss",
            "warning",
            f"Grid {runner.grid_id}: stop exit stopped",
            f"Grid {runner.grid_id}: the stop exit was stopped by switching the grid off; "
            f"{left.normalize():f} {runner.base} are left on the account.",
        )

    def _retry_switch_off(self, grid_id: int, *, aborting: bool) -> None:
        """Keep storing a switch-off whose write failed (the grid is already off in memory):
        every ``writer_retry_s`` until it lands, the grid is switched on again or deleted, with
        one alert after 3 failures in a row."""

        async def retry() -> None:
            failures = 1
            while True:
                await sleep_until(
                    self.scheduler,
                    self.scheduler.now() + timedelta(seconds=self.config.writer_retry_s),
                )
                runner = self._runners.get(grid_id)
                if runner is None or runner.record.enabled:
                    return  # deleted, or switched on again (that write wins)
                try:
                    async with self._lock:
                        runner = self._runners.get(grid_id)
                        if runner is None or runner.record.enabled:
                            return
                        await self._store_switch_off(grid_id, aborting=aborting)
                        self._after_switch_off(runner, aborting=aborting)
                        runner._log("info", f"Grid {grid_id} switched off (stored on retry).")
                    return
                except GridNotFound:
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    logger.error(
                        "Grid %d: storing the switch-off failed (%s), attempt %d",
                        grid_id,
                        type(exc).__name__,
                        failures,
                    )
                    if failures == 3 and runner is not None:
                        runner._alert(
                            "grid_error",
                            "error",
                            f"Grid {grid_id} switched off, but not saved",
                            f"Grid {grid_id} is switched off and cancels its orders, but the "
                            f"database refused to store the switch {failures} times "
                            f"({type(exc).__name__}); it keeps retrying. If the engine restarts "
                            "first, the grid comes back switched on with the engine DISARMED.",
                            key=f"grid_switch_off:{grid_id}",
                        )

        self.spawn(retry())

    @asynccontextmanager
    async def reload_guard(self, grid_id: int) -> AsyncIterator[None]:
        """Hold this around ``update_grid`` + ``reload`` (§9.10): raises ``GridBusy`` while the
        grid finishes its stop loss or switches off; waits while a range move holds the
        runner's lock, so the reload never interleaves with a move."""
        async with self._lock:
            runner = self._runners.get(grid_id)
            if runner is None:
                yield
                return
            while True:
                if runner.mode in (RunnerMode.STOP_EXIT, RunnerMode.STOPPING):
                    raise GridBusy(runner.busy_reason())
                move = runner.move_task()
                if move is None:
                    break
                await asyncio.wait({move})
            async with runner.run_in_lock():
                if runner.mode in (RunnerMode.STOP_EXIT, RunnerMode.STOPPING):
                    raise GridBusy(runner.busy_reason())
                self._guarded = grid_id
                try:
                    yield
                finally:
                    self._guarded = None

    async def reload(self, grid_id: int, record: GridRecord) -> None:
        """Apply a grid's newly saved settings at once: bids cancelled, a new ladder epoch, held
        rungs keep their take-profits (D-127). Call it inside ``reload_guard``."""
        runner = self._runners.get(grid_id)
        if runner is None:
            return  # not running: the saved settings apply when it is switched on
        if self._guarded == grid_id:
            await runner.reload_locked(record)
            return
        async with self.reload_guard(grid_id):
            await runner.reload_locked(record)

    # ------------------------------------------------------------------ the engine's switches

    def on_engine_armed(self) -> dict[int, EnableResult]:
        """Synchronous (D-132): activate every switched-on grid (§9.2): a stop exit resumes,
        the arm check decides ACTIVE or ERROR."""
        results: dict[int, EnableResult] = {}
        for grid_id, runner in list(self._runners.items()):
            if not runner.record.enabled:
                continue
            runner.disarm_cancelling = False
            results[grid_id] = runner.activate()
        self.counters_changed()
        return results

    async def on_engine_disarm(self) -> None:
        """Every runner stops placing at once (OBSERVE), then requests a cancel of all its
        orders (URGENT, reason ``disarm``); the order manager keeps the requests until each
        order is terminal. Positions stay (D-103)."""
        for runner in list(self._runners.values()):
            runner.halt("disarm")
            if runner._live_orders():
                runner.disarm_cancelling = True
        async with self._lock:
            await asyncio.gather(
                *(runner.cancel_all(CancelReason.DISARM) for runner in list(self._runners.values()))
            )
        self.counters_changed()

    def halt_for_kill(self) -> None:
        """Synchronous: every runner in ACTIVE, REBALANCING or STOP_EXIT goes to OBSERVE at once.
        No cancels here: the kill switch cancels venue-wide."""
        for runner in list(self._runners.values()):
            runner.halt("kill switch")
        self.counters_changed()

    # ------------------------------------------------------------------ gates

    def grid_gate(self, owner: OrderOwner) -> str | None:
        """For the trading permit (§10.3): why this grid may not send this order now, or None."""
        grid_id = owner.grid_id
        runner = self._runners.get(grid_id) if grid_id is not None else None
        if runner is None or not runner.record.enabled:
            return f"Grid {grid_id} is switched off."
        mode = runner.mode
        if owner.purpose == OrderPurpose.BID:
            if mode != RunnerMode.ACTIVE:
                return f"Grid {grid_id} cannot place bids now ({mode.value})."
            epoch = runner.rt.ladder_epoch
            if owner.ladder_epoch != epoch:
                return (
                    f"Grid {grid_id}'s ladder has moved to epoch {epoch}; this bid belongs to "
                    f"epoch {owner.ladder_epoch}."
                )
            kind = self.blocking_mismatch(runner.grid_id)
            if kind is not None:
                return f"Grid {grid_id} is paused by a reconciliation mismatch ({kind})."
            return None
        if owner.purpose == OrderPurpose.TAKE_PROFIT:
            if mode not in (RunnerMode.ACTIVE, RunnerMode.REBALANCING):
                return f"Grid {grid_id} cannot place take-profits now ({mode.value})."
            return None
        if owner.purpose == OrderPurpose.STOP_EXIT:
            if mode != RunnerMode.STOP_EXIT:
                return f"Grid {grid_id} cannot send a stop exit now ({mode.value})."
            return None
        return f"Grid {grid_id}: unknown order purpose."

    def blocking_mismatch(self, grid_id: int) -> str | None:
        """The kind of an open mismatch pausing this grid's bids, or None (D-117)."""
        try:
            found = self.om.open_mismatches(grid_id=grid_id, kinds=BLOCKING_MISMATCH_KINDS)
        except Exception:
            return None
        return found[0].kind if found else None

    def rung_facts(self, owner: OrderOwner) -> RungFacts | None:
        runner = self._runners.get(owner.grid_id) if owner.grid_id is not None else None
        if runner is None:
            return None
        key = (
            (owner.ladder_epoch, owner.rung_index)
            if owner.ladder_epoch is not None and owner.rung_index is not None
            else None
        )
        spec = runner.rung_spec(key) if key is not None else None
        ladder = runner.ladder
        config = runner.config
        return RungFacts(
            grid_id=runner.grid_id,
            venue=runner.venue,
            account=runner.account,
            symbol=runner.symbol,
            market_type=runner.market_type,
            mode=runner.mode,
            current_epoch=runner.rt.ladder_epoch,
            epoch=owner.ladder_epoch,
            index=owner.rung_index,
            known=spec is not None,
            carry_over=spec.carry_over if spec is not None else False,
            price=spec.price if spec is not None else None,
            size=spec.size if spec is not None else None,
            tp_price=spec.tp_price if spec is not None else None,
            lot_floor=runner.rung_lot_floor(key) if key is not None else None,
            held=runner.rung_held(key) if key is not None else ZERO,
            settling=runner.rung_settling(key) if key is not None else runner.has_unsettled(),
            live_client_ids=tuple(o.client_id for o in runner.rung_live_orders(key))
            if key is not None
            else (),
            grid_open_qty=runner.open_qty(),
            rest_cap=ladder.rest_cap if ladder is not None else None,
            position_cap=position_cap(config),
            held_cost=runner.held_cost(),
            unsettled_buy_cost=runner.unsettled_buy_cost(),
            post_only_cushion_bps=config.risk.post_only_cushion_bps,
            take_profit_bps=config.take_profit_bps,
        )

    def exposure(self) -> GridExposure:
        entries: dict[int, GridExposureEntry] = {}
        for grid_id, runner in self._runners.items():
            cost = runner.held_cost()
            ref = runner._ref
            value = runner.open_qty() * ref if ref is not None else cost
            entries[grid_id] = GridExposureEntry(
                grid_id=grid_id,
                venue=runner.venue,
                account=runner.account,
                symbol=runner.symbol,
                held_cost=cost,
                unsettled_buy_cost=runner.unsettled_buy_cost(),
                inventory_value=value,
                position_cap=position_cap(runner.config),
            )
        return GridExposure(entries)

    def expected_positions(self, venue: VenueId, account: str) -> Mapping[str, Decimal | None]:
        """For reconciliation (§6.9 step 6): per perp symbol and per ``spot:{BASE}``, the open
        lots of EVERY grid on this venue and account (switched off or not); None where any of
        them has fills in transit (the key is skipped that run)."""
        venue = VenueId(venue)
        expected: dict[str, Decimal | None] = {}
        for runner in self._runners.values():
            if runner.venue != venue or runner.account != account:
                continue
            key = runner.position_key()
            if runner.has_unsettled():
                expected[key] = None
                continue
            current = expected.get(key, ZERO)
            if current is None:
                continue
            expected[key] = current + runner.open_qty()
        return expected

    # ------------------------------------------------------------------ views

    def summaries(self) -> dict[int, GridRuntimeSummary]:
        return {grid_id: runner.summary() for grid_id, runner in self._runners.items()}

    def summaries_version(self) -> int:
        """Grows whenever any grid's figures change (a cheap check for the ``grids_runtime``
        push: compare it with the last value sent; the reference price moves without it)."""
        return self.counters_version + sum(r.summary_version for r in self._runners.values())

    def detail(self, grid_id: int) -> GridRuntimeDetail:
        runner = self._runners.get(grid_id)
        if runner is None:
            raise GridNotFound(grid_id)
        return runner.detail()

    def counters(self) -> SupervisorCounters:
        running = enabled = parked = settling = 0
        for runner in self._runners.values():
            if runner.mode in RUNNING_MODES:
                running += 1
            if runner.record.enabled:
                enabled += 1
            summary = runner.summary()
            parked += summary.parked_exits
            settling += summary.settling_rungs
        return SupervisorCounters(running, enabled, parked, settling)

    def arm_check(self, grid_id: int) -> EnableResult:
        runner = self._runners.get(grid_id)
        if runner is None:
            return EnableResult(False, None, (f"Grid {grid_id} is not loaded.",))
        target = runner.pending_record or runner.record
        config: GridConfig = target.config if runner.pending_record is not None else runner.config
        meta = None
        meta_error: str | None = None
        try:
            meta = self.market.market_meta(config.venue, config.symbol)
        except Exception as exc:
            meta_error = str(exc) or type(exc).__name__
        others = [
            (other_id, other.config)
            for other_id, other in self._runners.items()
            if other_id != grid_id and other.record.enabled
        ]
        available: Decimal | None = None
        if meta is not None:
            try:
                available = self.accounts.available(config.venue, config.account, meta.quote)
            except Exception:
                available = None
        try:
            fee_rows = paper_fee_table(self.settings)
        except Exception:
            fee_rows = []
        # The grid's own bids that the venue has accepted already hold their reservation (the
        # paper venue reserves every bid's notional): a grid whose bids kept resting across a
        # restart (D-103) or a quick re-arm must not count them as money it still needs. Bids
        # not yet accepted (pending) hold nothing yet and are not counted (fail closed).
        own_bids = ZERO
        for order in runner._live_orders(OrderPurpose.BID):
            if order.reduce_only or order.price is None:
                continue
            if order.state not in (OrderState.RESTING, OrderState.PARTIALLY_FILLED):
                continue
            own_bids += computed_notional(order.price, order.remaining)
        inputs = ArmCheckInputs(
            grid_id=grid_id,
            config=config,
            trading_mode=self.settings.trading_mode,
            lease_held=self.engine.lease_held(),
            meta=meta,
            meta_error=meta_error,
            has_paper_adapter=(config.venue, config.account) in self.om.trading_adapters(),
            other_enabled=others,
            venue_order_cap=self.fees.venue_order_cap(config.venue),
            maker_fee=self.fees.maker_fee(config.venue, config.market_type),
            max_order_notional=Decimal(self.settings.risk_max_order_notional_usd),
            held_cost=runner.held_cost(),
            available=available,
            fee_rows=fee_rows,
            lighter_tier=self.settings.lighter_account_tier,
            own_bids_reserved=own_bids,
        )
        try:
            return arm_check(inputs)
        except Exception as exc:  # fail closed: a check that could not run refuses
            logger.exception("Grid %d: the arm check failed", grid_id)
            return EnableResult(
                False, None, (f"The arm check could not run ({type(exc).__name__}).",)
            )

    def stop_check(self, grid_id: int, record: GridRecord | None = None) -> str | None:
        """Would applying ``record`` (default: the settings the next switch-on applies) put the
        grid's stop loss at or above the current reference price while it holds inventory? Then
        the stop would fire at once and sell the position although the price did not move:
        the sentence to show (``PUT /api/grids/{id}`` and switching on can refuse or ask for
        confirmation), else None. None when the grid has no runner (nothing loaded can fire) or
        holds nothing (a stop then sells nothing).

        Fails closed while the grid holds something: raises ``StopPriceUnknown`` when there is
        no live price to compare the stop with, and lets any error of the check itself
        propagate. Never None for "could not tell": the API turns both into a question for
        the operator (409 ``grid_stop_would_fire`` unless ``confirm_stop=true``)."""
        runner = self._runners.get(grid_id)
        if runner is None:
            return None
        target = record or runner.pending_record or runner.record
        qty = runner.open_qty()
        if qty <= 0 and runner.unsettled_buy_cost() <= 0:
            return None
        stop, ref = runner.stop_preview(target)  # an error propagates: the API asks first
        if stop is None:
            return None  # no stop loss with these settings: nothing can fire
        if ref is None:
            raise StopPriceUnknown(f"grid {grid_id}: no live price to check the stop against")
        if ref > stop:
            return None
        return (
            f"Grid {grid_id}: with these settings the stop loss would be "
            f"{stop.normalize():f}, at or above the price {ref.normalize():f}: it would fire "
            f"at once and sell the {qty.normalize():f} {runner.base} the grid holds."
        )

    def delete_check(self, grid_id: int) -> DeleteCheck:
        runner = self._runners.get(grid_id)
        if runner is None:
            return DeleteCheck(grid_id, False, len(self.om.owned(grid_id)), False, ZERO, "")
        return DeleteCheck(
            grid_id=grid_id,
            enabled=runner.record.enabled,
            open_orders=len(runner._live_orders()),
            unsettled_fills=runner.has_unsettled() or bool(runner.held_back),
            inventory=runner.open_qty(),
            base=runner.base,
        )

    def rearm_facts(self) -> list[GridRearmFacts]:
        facts: list[GridRearmFacts] = []
        for grid_id, runner in sorted(self._runners.items()):
            if not runner.record.enabled:
                continue
            facts.append(
                GridRearmFacts(
                    grid_id=grid_id,
                    venue=runner.venue,
                    account=runner.account,
                    symbol=runner.symbol,
                    market_type=runner.market_type,
                    position_key=runner.position_key(),
                    enabled=True,
                    live_orders=len(runner._live_orders()),
                    open_qty=runner.open_qty(),
                    settling=runner.has_unsettled(),
                    has_exposure=runner.has_exposure(),
                    stop_state=runner.rt.stop_state,
                    stop_price=runner.rt.stop_price,
                    last_ref_price=runner.rt.last_ref_price,
                    last_ref_at=runner.rt.last_ref_at,
                )
            )
        return facts

    # ------------------------------------------------------------------ maintenance

    async def reset_inventory(self, venue: VenueId | None) -> None:
        """Paper reset (§9.13): for the grids on ``venue`` (all when None) their lots, rung rows
        and funding are deleted, counters zeroed, the stop state cleared; the ladder epoch, the
        epochs and the applied-fill markers stay. The control layer checks the preconditions
        (DISARMED, every grid off, no live order) first."""
        async with self._lock:
            for runner in list(self._runners.values()):
                if venue is not None and runner.venue != VenueId(venue):
                    continue
                await runner.reset_inventory()
        self.counters_changed()

    async def adopt_position(self, grid_id: int) -> None:
        """Make the grid's inventory match the account (§9.13), after a ``position_mismatch``:
        more on the account than the grids expect becomes one ADOPTED lot (fee 0) on the
        current ladder's nearest rung; less shrinks the grid's newest lots (no PnL). Refused
        with fills in transit, on a short account, and for a spot grid whose base asset another
        grid holds or trades on the same account.

        **The adopted price** (Phase 4 review, round 2). The venue's average entry is the
        average of the WHOLE position, not what the missing coins cost: next to lots bought at
        other prices it understated them, so the take-profit could sell them below cost while
        booking a profitable cycle (D-136), and the grid's PnL no longer tied out with the
        account (§9.7).

        - A paper account that is this grid's alone (no other grid on it, no fill on it since
          its reset that is not this grid's): the price that makes the tie-out hold exactly at
          one mark ``m``, ``m − (ledger total − grid total) ÷ adopted quantity`` (ledger total =
          equity − starting collateral − applied funding; grid total = realised + unrealised of
          its lots at ``m``). That is what the lost coins cost (their buy fees included).
        - Otherwise (and for live accounts, Phase 5): an ESTIMATE, the larger of the venue's
          average entry and the implied cost ``(size × entry − Σ qty_open × price over every
          grid's lots on the key) ÷ adopted quantity``: it leans to a higher take-profit floor
          and a lower PnL, never the other way. The grid then carries ``pnl_estimated``."""
        async with self._lock:
            runner = self._runners.get(grid_id)
            if runner is None:
                raise GridNotFound(grid_id)
            if not self.om.open_mismatches(grid_id=grid_id, kinds=frozenset({"position_mismatch"})):
                raise NoPositionMismatch(grid_id)
            reasons: list[str] = []
            if runner.has_unsettled() or runner.held_back:
                reasons.append("Fills are still in transit; try again in a few seconds.")
            key = runner.position_key()
            if runner.market_type == MarketType.SPOT:
                for other in self._runners.values():
                    if other.grid_id == grid_id or other.venue != runner.venue:
                        continue
                    if other.account != runner.account or other.position_key() != key:
                        continue
                    if other.record.enabled or other.open_qty() > 0:
                        reasons.append(
                            f"Grid {other.grid_id} also holds or trades {runner.base} spot on "
                            f"{get_venue(runner.venue).name}: the account's {runner.base} cannot "
                            "be split between grids."
                        )
            amount, entry = await self._venue_position(runner)
            if amount < 0:
                reasons.append(
                    f"The account is short {runner.symbol}: a long-only grid cannot adopt it."
                )
            if reasons:
                raise AdoptRefused(reasons)
            others = ZERO
            for other in self._runners.values():
                if other.grid_id == grid_id or other.venue != runner.venue:
                    continue
                if other.account == runner.account and other.position_key() == key:
                    others += other.open_qty()
            target = amount - others
            if target < 0:
                raise AdoptRefused(
                    ["The other grids on this account already expect more than it holds."]
                )
            price_for = None
            if target > runner.open_qty():
                if runner.ladder is None or not runner.ladder.rungs or not runner.ladder_known():
                    raise AdoptRefused(["The grid's ladder is not built yet (no market rules)."])
                alone = await self._account_is_grids_alone(runner)
                if not alone and (entry is None or entry <= 0):
                    raise AdoptRefused([f"The account reports no entry price for {runner.symbol}."])
                price_for = self._adopt_pricer(runner, alone=alone, amount=amount, entry=entry)
            try:
                await runner.adopt_to(target, price_for)
            except ValueError as exc:
                raise AdoptRefused([str(exc)]) from None
        self.counters_changed()

    async def _account_is_grids_alone(self, runner: GridRunner) -> bool:
        """Is the paper (venue, account) this grid's alone, so its ledger prices the missing
        coins exactly? No other grid is loaded on it, and no fill on it since the account's
        reset is not this grid's (a deleted grid's, an order no grid owns). The condition the
        §9.7 tie-out holds under."""
        if self.paper is None or self.om.mode != TradingMode.PAPER:
            return False
        for other in self._runners.values():
            if other.grid_id == runner.grid_id:
                continue
            if other.venue == runner.venue and other.account == runner.account:
                return False
        try:
            view = self.paper.account_view(runner.venue, runner.account)
        except Exception:
            return False
        symbols = await self.store.traded_symbols(venue=runner.venue.value, account=runner.account)
        return not await self.store.others_traded(
            runner.grid_id,
            venue=runner.venue.value,
            account=runner.account,
            symbols=symbols,
            since=view.reset_at,
        )

    def _adopt_pricer(
        self, runner: GridRunner, *, alone: bool, amount: Decimal, entry: Decimal | None
    ) -> Callable[[Decimal], AdoptPrice]:
        """``price_for(quantity)`` for ``GridRunner.adopt_to`` (evaluated inside its writer, so
        the grid's lots and the ledger are read at the same moment). Raises ``ValueError``
        (the API's ``adopt_refused``) when the coins cannot be priced."""

        def exact(qty: Decimal) -> AdoptPrice:
            paper = self.paper
            if paper is None:
                raise ValueError("No paper venue to price the adopted coins from.")
            view = paper.account_view(runner.venue, runner.account)
            if view.equity_note and "no live price" in view.equity_note:
                raise ValueError(
                    "The paper account cannot value every position right now (no live price); "
                    "try again in a moment."
                )
            mark = paper.worker(runner.venue).mark(runner.symbol)
            if mark is None:
                raise ValueError(f"No live price for {runner.symbol}: try again in a moment.")
            with grid_context():
                start = view.starting_balance * len(PAPER_COLLATERAL[VenueId(runner.venue)])
                ledger_total = view.equity_usd - start - view.funding_pnl_usd
                grid_total = runner.rt.realized_pnl + unrealised(runner.lots, mark)
                gap = ledger_total - grid_total
                price = mark - gap / qty
            if price <= 0:
                raise ValueError(
                    f"The paper account's figures give the missing {runner.base} a price of "
                    f"{price.normalize():f}: they cannot be the grid's lost coins."
                )
            return AdoptPrice(price=price, exact=True, entry=entry)

        def estimate(qty: Decimal) -> AdoptPrice:
            if entry is None or entry <= 0:
                raise ValueError(f"The account reports no entry price for {runner.symbol}.")
            key = runner.position_key()
            with grid_context():
                held = ZERO
                for other in self._runners.values():
                    if other.venue != runner.venue or other.account != runner.account:
                        continue
                    if other.position_key() != key:
                        continue
                    held = held + other.held_cost()
                whole = amount * entry
                implied = (whole - held) / qty
            price = implied if implied > entry else entry
            return AdoptPrice(price=price, exact=False, entry=entry)

        return exact if alone else estimate

    async def _venue_position(self, runner: GridRunner) -> tuple[Decimal, Decimal | None]:
        """(the account's amount on the grid's key, its entry price) from the paper venue."""
        key = (runner.venue, runner.account)
        adapter = self.om.trading_adapters().get(key)
        if adapter is None:
            raise AdoptRefused(
                [f"No paper account for {get_venue(runner.venue).name} {runner.account}."]
            )
        gate = self.om.gate(key)
        if runner.market_type == MarketType.PERP:
            await gate.acquire(RequestKind.READ_POSITIONS, Priority.EXIT)
            for position in await adapter.get_positions():
                if position.symbol == runner.symbol:
                    return position.size, position.entry_price
            return ZERO, None
        await gate.acquire(RequestKind.READ_BALANCES, Priority.EXIT)
        amount = ZERO
        for balance in await adapter.get_balances():
            if balance.asset == runner.base:
                amount += balance.total
        entry: Decimal | None = None
        if self.paper is not None:
            view = self.paper.account_view(runner.venue, runner.account)
            for position in view.positions:
                if position.symbol == runner.symbol:
                    entry = position.entry_price
        return amount, entry
