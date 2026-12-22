"""One grid, trading (Phase 4 contract §9.2 to §9.11; D-111 to D-116, D-127, D-133).

A ``GridRunner`` owns one saved grid while the engine runs. It listens to three things:

- its market (books and prints, through the market data hub's engine listener, D-128);
- its orders and fills (the order manager calls ``on_order`` / ``on_fill`` for this grid only);
- a 1 s timer on the injectable scheduler (so replays are deterministic).

Each of those asks for a **tick**. A tick is SYNCHRONOUS: it reads the in-memory state and
starts each action (a place or a cancel through the order manager) as its own task, recorded
in the "in flight" set first, so a rung never gets a second action while one is on its way.
Fills are applied to the grid's inventory by a serial writer (one database transaction per
fill, exactly once), and only then to memory.

**Modes** (``status.RunnerMode``) change only by compare-and-set (``set_mode``) along the
allowed transitions; entering ACTIVE or STOP_EXIT also requires, at that instant, an armed
engine, no kill switch running and the trading lease (D-133).

**The tick**, in this order (§9.4):

1. STOPPED: nothing. STOPPING: cancel every live order, then STOPPED.
2. Read the market: rules, book, ticker, reference price.
3. Duplicates and orphans: a rung with two live orders keeps one; an old-ladder bid is
   cancelled.
4. The fill barrier's timers (fills in transit: reconcile at 10 s, a mismatch at 30 s).
5. The stop loss (in every mode where the grid has exposure).
6. OBSERVE, ERROR: stop here. 7. STOP_EXIT: the exit step; stop here.
8. No live book or price: place nothing. 9. Paused by a reconciliation mismatch: no new bids.
10. REBALANCING: the move or reload runs in its own task. A dynamic move that is due starts.
11. Plan: the bid plan (Phase 3's resting rule plus runtime adjustments) and the exits.
12. Act: drop bids out of the plan, place take-profits, unpark, place bids, park one exit.

Nothing here touches a venue directly: every order goes through the order manager (risk
checks, the rate gate, the write-ahead record, the trading permit).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from app.core.money import (
    computed_notional,
    round_computed_price_to_tick,
    round_computed_size_to_lot,
)
from app.core.precision import pro_rata
from app.core.scheduler import Cancellable, sleep_until
from app.db.event_log import log_event
from app.domain.enums import MarketType, OrderState, RoundingMode, Side, TimeInForce
from app.domain.funding import FUNDING_UNIT_CONFIRMED
from app.domain.models import MarketMeta, OrderBook, Ticker, Trade
from app.domain.symbols import parse_symbol
from app.domain.types import decimal_to_plain_str
from app.grid import store as grid_store
from app.grid.config import GridConfig
from app.grid.maths import (
    ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS,
    BookSnapshot,
    Ladder,
    TickerPrices,
    build_ladder,
    reference_price,
)
from app.grid.numeric import (
    BPS,
    CEILING,
    HALF_EVEN,
    canon,
    grid_context,
    q,
    snap,
    step_decimals,
)
from app.grid.status import GridStatus
from app.grid.store import GridRecord
from app.orders.manager import OrderRefused
from app.orders.reconcile import Mismatch, ReconcileReport
from app.orders.records import LIVE_STATES, FillRecord, ManagedOrder
from app.orders.types import CancelReason, OrderOwner, OrderPurpose, PlaceIntent, Priority
from app.paper.matching import best_opposite_estimate
from app.strategies.grid import dynamic as dyn
from app.strategies.grid.checks import EnableResult
from app.strategies.grid.funding import GridFundingTracker, funding_entry
from app.strategies.grid.inventory import (
    Insufficient,
    Lot,
    apply_buy,
    apply_sell,
    avg_entry,
    held_cost,
    open_lot_fees,
    open_qty,
    unrealised,
)
from app.strategies.grid.planner import (
    ExitSlotView,
    PlanInputs,
    PlanResult,
    RungView,
    exit_slots,
    plan_bids,
    position_cap,
)
from app.strategies.grid.prices import lot_floor, tp_order_price
from app.strategies.grid.rungs import (
    RungKey,
    RungPhase,
    RungSpec,
    derive_phase,
    placeable,
    unsettled,
)
from app.strategies.grid.snapshot import (
    GridRuntimeDetail,
    GridRuntimeSummary,
    RungRuntime,
    display_amount,
    fill_out,
    order_out,
)
from app.strategies.grid.status import (
    ALLOWED_TRANSITIONS,
    ERROR_FALLBACK,
    RunnerMode,
    StatusInputs,
    derive_status,
)
from app.strategies.grid.stoploss import grid_stop_price, stop_triggered
from app.strategies.grid.store import (
    EpochInfo,
    FillChange,
    GridRuntime,
    GridRuntimeMissing,
    LoadedGrid,
    MarkedFill,
    RetaggedLot,
    RungFlags,
)
from app.venues.registry import get_venue

if TYPE_CHECKING:
    from app.strategies.grid.supervisor import GridSupervisor

logger = logging.getLogger(__name__)

__all__ = ["AdoptPrice", "GridBusy", "GridRunner", "RunnerConfig"]

ZERO = Decimal(0)
ONE = Decimal(1)
BLOCKING_MISMATCHES = frozenset({"position_mismatch", "terminal_but_open", "fills_missing"})
ANY_MODE = frozenset(RunnerMode)
RUNNING_MODES = frozenset({RunnerMode.ACTIVE, RunnerMode.REBALANCING, RunnerMode.STOP_EXIT})
RECENT_FILLS = 20
FUNDING_FILLS_KEPT = timedelta(hours=2)
DUPLICATE_ALERT_EVERY = timedelta(hours=1)
WRITER_ALERT_AFTER = 3
CANCEL_REQUEST_WAIT_S = 2.0  # cancel_all: how long storing the requests may take (real time)
# Which in-flight action kinds an order of each purpose answers.
_KINDS_BY_PURPOSE: Mapping[OrderPurpose, tuple[str, ...]] = MappingProxyType(
    {
        OrderPurpose.BID: ("bid",),
        OrderPurpose.TAKE_PROFIT: ("take_profit", "unpark"),
        OrderPurpose.STOP_EXIT: ("stop_exit",),
    }
)
# The ladder fingerprint of a ladder that does not match what its epoch built (the market's
# rules changed while the engine was down): never equal to a real one, so the tick reloads.
_UNVERIFIED: tuple[Any, ...] = ("unverified",)


def _text(value: Decimal | None) -> str:
    return canon(value) if value is not None else "none"


def _venue_evidence(order: ManagedOrder) -> bool:
    """The venue has seen this order: it has a venue order id or an acknowledgement, or it
    rests (a bare ``pending`` record may never have been sent at all)."""
    return (
        order.venue_order_id is not None
        or order.acked_at is not None
        or order.state in (OrderState.RESTING, OrderState.PARTIALLY_FILLED)
    )


def _duplicate_rank(order: ManagedOrder) -> tuple[bool, bool, bool, int]:
    """Which of a rung's live orders the duplicate rule keeps (the smallest rank, §9.4 step 3):
    a take-profit over a bid (as before), then one whose cancel is not already wanted, then one
    the venue has seen over a bare ``pending`` record (after a restart such a record can be a
    "ghost" whose send never happened: keeping it by its lower row id cancelled the real
    resting order, Phase 4 review round 2), then the oldest."""
    return (
        order.owner.purpose != OrderPurpose.TAKE_PROFIT,
        order.cancel_wanted,
        not _venue_evidence(order),
        order.row_id,
    )


@dataclass(frozen=True)
class RunnerConfig:
    """The runner's timings (§9.2). The last four are not pinned by the contract."""

    tick_min_interval_s: float = 0.25
    timer_tick_s: float = 1.0
    keep_grace_s: float = 5.0
    tp_reject_backoff_s: float = 1.0
    bid_reject_backoff_s: float = 2.0
    refusal_backoff_s: float = 2.0
    max_backoff_s: float = 30.0
    rebalance_cancel_timeout_s: float = 30.0
    stopping_alert_after_s: float = 30.0
    last_ref_persist_s: float = 10.0
    stop_print_lookback_s: float = 2.0
    settle_reconcile_after_s: float = 10.0
    settle_mismatch_after_s: float = 30.0
    fill_barrier_timeout_s: float = 30.0  # §9.9 step 2: a move waits this long for the barrier
    # (The paper_fills alert, §10.11, is raised by the engine controller only: it batches every
    # grid's fills from the order manager, switched-off grids included.)
    wait_poll_s: float = 0.25  # how often a move re-checks what it waits for
    writer_retry_s: float = 1.0  # a failed database write is retried this often


class GridBusy(Exception):
    """The grid cannot take new settings now (its stop exit, or switching off, is running)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class AdoptPrice:
    """What an adopted lot is recorded at (§9.13). ``exact``: priced from the paper ledger of
    an account that is this grid's alone, so the grid's PnL still ties out with it; otherwise
    an ESTIMATE (the larger of the venue's average entry and the cost the position implies)."""

    price: Decimal
    exact: bool
    entry: Decimal | None = None  # the venue's average entry, for the message


@dataclass
class _Action:
    """One order-manager call the runner started and has not seen the result of."""

    kind: Literal["bid", "take_profit", "unpark", "stop_exit", "cancel"]
    rung: RungKey | None
    started_at: datetime
    client_id: str | None = None  # a cancel's order
    row_id: int | None = None  # a place's order row, once the order manager wrote it


@dataclass
class _RungState:
    """One rung's derived view for this tick."""

    key: RungKey
    spec: RungSpec | None
    phase: RungPhase
    held: Decimal
    orders: list[ManagedOrder]
    flags: RungFlags | None

    @property
    def live(self) -> list[ManagedOrder]:
        return [o for o in self.orders if o.live]

    def live_of(self, purpose: OrderPurpose) -> list[ManagedOrder]:
        return [o for o in self.orders if o.live and o.owner.purpose == purpose]


@dataclass
class _Writer:
    """One serial queue of database jobs per runner (fills, flags, runtime, epoch moves).

    Jobs run strictly in order; a job that raises is retried IN PLACE every second and nothing
    behind it runs meanwhile (fail closed: no later change is stored over a missing earlier
    one). After 3 failures in a row the alert ``grid_error`` goes out. Memory is changed by each
    job only after its transaction committed."""

    runner: GridRunner
    jobs: deque[tuple[str, Callable[[], Awaitable[Any]], asyncio.Future[Any]]] = field(
        default_factory=deque
    )
    task: asyncio.Task[Any] | None = None
    busy: bool = False
    sleeping: bool = False
    stopped: bool = False
    failures: int = 0

    def submit(self, name: str, job: Callable[[], Awaitable[Any]]) -> asyncio.Future[Any]:
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        if self.stopped:
            future.cancel()
            return future
        self.jobs.append((name, job, future))
        if self.task is None or self.task.done():
            self.task = self.runner._spawn(self._run(), track=False)
        return future

    def idle(self) -> bool:
        if self.stopped or self.sleeping:
            return True  # a retry waiting for time cannot progress until time moves
        return not self.jobs and not self.busy

    async def _run(self) -> None:
        runner = self.runner
        while self.jobs and not self.stopped:
            name, job, future = self.jobs[0]
            self.busy = True
            try:
                result = await job()
            except asyncio.CancelledError:
                self.busy = False
                raise
            except GridRuntimeMissing:
                # The grid was deleted under the runner: nothing of it is stored any more.
                self.busy = False
                self.jobs.clear()
                if not future.done():
                    future.cancel()
                runner._runtime_missing()
                return
            except Exception as exc:
                self.busy = False
                self.failures += 1
                logger.error(
                    "Grid %d: saving %s failed (%s), attempt %d; retrying in %.0f s",
                    runner.grid_id,
                    name,
                    type(exc).__name__,
                    self.failures,
                    runner.cfg.writer_retry_s,
                )
                if self.failures == WRITER_ALERT_AFTER:
                    runner._alert(
                        "grid_error",
                        "error",
                        f"Grid {runner.grid_id} cannot save its state",
                        f"The database refused the grid's update ({name}, {type(exc).__name__}) "
                        f"{self.failures} times; the grid waits and keeps retrying.",
                        key=f"grid_store_failed:{runner.grid_id}",
                    )
                self.sleeping = True
                try:
                    await sleep_until(
                        runner.scheduler,
                        runner.scheduler.now() + timedelta(seconds=runner.cfg.writer_retry_s),
                    )
                finally:
                    self.sleeping = False
                continue
            self.busy = False
            self.failures = 0
            self.jobs.popleft()
            if not future.done():
                future.set_result(result)

    def stop(self) -> None:
        self.stopped = True
        if self.task is not None and not self.task.done():
            self.task.cancel()
        while self.jobs:
            _name, _job, future = self.jobs.popleft()
            if not future.done():
                future.cancel()


class GridRunner:
    """One saved grid while the engine runs (see the module docstring)."""

    def __init__(
        self,
        supervisor: GridSupervisor,
        record: GridRecord,
        loaded: LoadedGrid,
        runtime: GridRuntime,
        *,
        initial_mode: RunnerMode,
        read_only: bool = False,
    ) -> None:
        self.sup = supervisor
        self.cfg: RunnerConfig = supervisor.config
        self.scheduler = supervisor.scheduler
        self.om = supervisor.om
        self.market = supervisor.market
        self.grid_id = record.id
        self.record = record  # the settings this runner trades
        self.pending_record: GridRecord | None = None  # newer saved settings, not applied yet
        config = record.config
        self.venue = config.venue
        self.account = config.account
        self.symbol = config.symbol
        self.market_type = config.market_type
        self.base = parse_symbol(config.symbol).base
        self.read_only = read_only
        self.mode = initial_mode
        self.rt = runtime
        self.epochs: dict[int, EpochInfo] = dict(loaded.epochs)
        self.flags: dict[RungKey, RungFlags] = dict(loaded.rungs)
        self.lots: list[Lot] = list(loaded.lots)
        # Lot id -> the epoch it was bought on (None: adopted). A dust re-tag moves a lot to
        # another rung but never changes where it was bought (the stop anchors there, D-114).
        self._lot_origins: dict[int, int | None] = dict(loaded.lot_origins)
        # The current ladder's own stop counts once that ladder is "engaged": it has exposure
        # of its own (a bid of it rests, filled or bought), or the price has been at or above
        # its lowest rung since it became current. A ladder saved above the price, holding
        # nothing of its own, can never be the stop that fires (latched per epoch, in memory).
        self._engaged_epoch: int | None = (
            runtime.ladder_epoch if runtime.ladder_epoch in loaded.bought_epochs else None
        )
        self.applied: dict[int, Decimal] = dict(loaded.applied_by_order)
        self.applied_fill_ids: set[int] = set()
        self.orders: dict[int, ManagedOrder] = {o.row_id: o for o in loaded.unsettled_orders}
        self.held_back: dict[int, FillRecord] = {}  # sells that do not fit yet, by fill row id
        self.recent_fills: deque[FillRecord] = deque(loaded.recent_fills, maxlen=RECENT_FILLS)
        self.recent_applied: deque[tuple[Side, Decimal, datetime]] = deque(loaded.recent_applied)
        self.meta: MarketMeta | None = None
        self.ladder: Ladder | None = None
        self._ladder_key: tuple[Any, ...] | None = None
        self._ladder_meta: tuple[Any, ...] | None = None
        self._meta_error: str | None = None
        # Phase 4 review, round 2: the current epoch's ladder is built from the settings it
        # was built with, never from newer ones. When the stored runtime ran an older revision
        # than the stored grid (saved while switched off, or a crash between the save and its
        # reload), those settings are gone: the epoch's ladder is UNKNOWN. Nothing is then
        # planned or priced from a ladder of another revision; held rungs keep the spec they
        # bought with (grid_rungs), the stop keeps the epoch's stored lowest rung, and the next
        # activation reloads (the same state a save leaves without a restart).
        self._ladder_unknown: str | None = (
            f"its ladder {runtime.ladder_epoch} was built with revision "
            f"{runtime.config_revision} of the settings, not the saved revision "
            f"{record.revision}"
            if runtime.config_revision != record.revision
            else None
        )
        if self._ladder_unknown is not None:
            # The saved settings are the ones the next activation applies (a reload): the arm
            # check and the stop check read them, as they would without a restart.
            self.pending_record = record
        self._ladder_warned: str | None = None  # the verification problem already logged
        self._spec_warned: set[RungKey] = set()
        self.actions: dict[str, _Action] = {}
        self._starting = 0  # action tasks created but not yet running (idle probe)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._writer = _Writer(self)
        self._lock = asyncio.Lock()  # one async sequence at a time (move, reload, adopt)
        self._tick_pending = False
        self._tick_timer: Cancellable | None = None
        self._last_tick_at: datetime | None = None
        self._timer: Cancellable | None = None
        self._book: OrderBook | None = None
        self._prints: deque[tuple[Trade, datetime]] = deque()
        self._ref: Decimal | None = None
        self._outside_plan_since: dict[RungKey, datetime] = {}
        self._unsettled_since: dict[int, datetime] = {}
        self._transit_reported: set[int] = set()
        self._fills_missing_open = False
        self._park_pending: dict[RungKey, int] = {}  # rung -> the parked take-profit's row id
        self._dup_alerted: dict[RungKey, datetime] = {}
        self._last_plan: PlanResult | None = None
        self._plan_rungs: frozenset[int] = frozenset()
        self.status: GridStatus = record.status
        self.status_reason: str | None = None
        self._stored_status: GridStatus = record.status
        self.disarm_cancelling = False
        # A switched-off grid that still has live orders at boot starts in STOPPING.
        self._stopping_since: datetime | None = (
            self.scheduler.now() if initial_mode == RunnerMode.STOPPING else None
        )
        self._stopping_alerted = False
        self._stop_persisted = runtime.stop_state == "exiting"
        self._stop_fired_ref: Decimal | None = None
        self._stop_sold = ZERO
        self._stop_proceeds = ZERO
        self._stop_retry_after: datetime | None = None
        self._stop_waiting_alerted = False
        self._finishing_stop = False
        # An error that interrupts a stop exit: the exit resumes from ERROR after a backoff
        # (doubling up to max_backoff_s), so an error that repeats cannot spin the runner.
        self._error_exit_after: datetime | None = None
        self._error_exit_streak = 0
        # The reload in progress: the mode it started from and why ("save": newly saved
        # settings; "rules": the market's rules changed). A failed reload never returns to
        # ACTIVE without the arm check (it goes to ERROR, fail closed).
        self._reload_from: RunnerMode | None = None
        self._reload_source: Literal["save", "rules"] = "save"
        # The market-rules fingerprint a reload failed with: not retried by the tick until the
        # rules change again, the operator saves, or the grid is switched on again.
        self._meta_failed: tuple[Any, ...] | None = None
        # The error the grid entered ERROR with (a failed reload adds one note to it).
        self._error_base: str | None = None
        self._last_fill_reread_at: datetime | None = None
        self._last_refusal: tuple[str, datetime] | None = None
        self._last_ref_persist_at: datetime | None = None
        self._persisting_stop_price: Decimal | None = runtime.stop_price
        self._funding: GridFundingTracker | None = (
            GridFundingTracker(self.venue, self.symbol)
            if self.market_type == MarketType.PERP
            else None
        )
        self._funding_due: list[Any] = []
        self._cap_logged_day: str | None = None
        self._move_task: asyncio.Task[Any] | None = None
        # A reload started by the tick (market rules) or an activation runs as its own task:
        # reload_guard waits for it like for a move, so a save never lands in its window.
        self._rebalance_task: asyncio.Task[Any] | None = None
        # An adoption priced the missing coins by an estimate (the account is not this grid's
        # alone): its PnL is an estimate from then on, and the tie-out does not apply.
        self.pnl_estimated = False
        # Orders whose fills a paper reset settled without applying them (§9.13).
        self._reset_orders: set[int] = set()
        self._move_requested = False
        self._market_handle: Any = None
        self._paper_held = False
        self._registered = False
        self._subscribing = False
        self._stopped = False
        self.summary_version = 0
        self._summary_cache: GridRuntimeSummary | None = None
        self._config_cache: tuple[tuple[Any, ...], GridConfig] | None = None
        self._order_event = asyncio.Event()  # set on every order update (cancel_all waits)

    # ===================================================================== small helpers

    @property
    def name(self) -> str:
        return get_venue(self.venue).name

    @property
    def now(self) -> datetime:
        return self.scheduler.now()

    @property
    def enabled(self) -> bool:
        return self.record.enabled

    @property
    def config(self) -> GridConfig:
        """The settings as they trade: a dynamic grid's moved range replaces the saved one."""
        return self._effective_config()

    def position_key(self) -> str:
        """The reconciliation key of this grid's inventory: the perp symbol, or spot:{BASE}."""
        if self.market_type == MarketType.PERP:
            return self.symbol
        return f"spot:{self.base}"

    def _spawn(self, coro: Coroutine[Any, Any, Any], *, track: bool = True) -> asyncio.Task[Any]:
        """Run ``coro`` as a task in a FRESH context (never inside an order context, D-104)."""
        loop = asyncio.get_running_loop()
        task = loop.create_task(coro, context=contextvars.Context())
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Grid %d: a background task failed (%s): %s", self.grid_id, type(exc).__name__, exc
            )

    def idle(self) -> bool:
        """For the replay harness: nothing queued, nothing about to run."""
        if self._stopped:
            return True
        return not self._tick_pending and self._starting == 0 and self._writer.idle()

    def _alert(
        self,
        kind: str,
        severity: Literal["info", "warning", "error"],
        title: str,
        detail: str,
        *,
        key: str | None = None,
    ) -> None:
        try:
            self.sup.alerts.alert(kind, severity, title, detail, key=key, grid_id=self.grid_id)
        except Exception:  # an alert must never break trading
            logger.exception("Grid %d: an alert could not be queued", self.grid_id)

    def _log(self, level: str, message: str) -> None:
        """One event-log line (source ``grid:{id}``); written in the background, counted as
        database work from this moment (the replay harness waits for it)."""
        if self.read_only:
            return
        busy = self.sup.busy
        busy.count += 1
        now = self.now

        async def write() -> None:
            try:
                await log_event(
                    self.sup.sessionmaker,
                    level,
                    f"grid:{self.grid_id}",
                    message,
                    {"grid_id": self.grid_id, "venue": self.venue.value, "symbol": self.symbol},
                    now=now,
                )
            finally:
                busy.count -= 1

        self._spawn(write())

    def _changed(self) -> None:
        self.summary_version += 1
        self._summary_cache = None

    # ===================================================================== config, ladder

    def _effective_config(self) -> GridConfig:
        config = self.record.config
        rt = self.rt
        if config.grid_type != "dynamic" or rt.range_min is None or rt.range_max is None:
            return config
        key = (self.record.revision, rt.range_min, rt.range_max)
        cached = self._config_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        data = config.model_dump(mode="json")
        data["range"] = {
            "min_price": decimal_to_plain_str(rt.range_min),
            "max_price": decimal_to_plain_str(rt.range_max),
        }
        effective = GridConfig.model_validate(data)
        self._config_cache = (key, effective)
        return effective

    @staticmethod
    def _meta_fingerprint(meta: MarketMeta) -> tuple[Any, ...]:
        return (
            meta.tick_size,
            meta.lot_size,
            meta.min_size,
            meta.min_notional,
            meta.max_price_sig_figs,
        )

    def _read_meta(self) -> MarketMeta | None:
        try:
            meta = self.market.market_meta(self.venue, self.symbol)
        except Exception as exc:
            self._meta_error = str(exc) or type(exc).__name__
            return None
        self._meta_error = None
        self.meta = meta
        return meta

    def _ensure_ladder(self, meta: MarketMeta) -> Ladder | None:
        """The current epoch's ladder (built once per settings revision, epoch and range).

        Built only from the settings the epoch was built with (``rt.config_revision``): when
        they are not the stored grid's (``_ladder_unknown``) there is no ladder, and nothing is
        planned or priced from one built with other settings. A ladder rebuilt for an epoch
        that already exists (a restart, a new maker fee) is checked against what that epoch
        left behind; when it differs, the market's rules changed meanwhile and the ladder is
        marked unverified, so the tick plans nothing from it and reloads (§9.4 step 2)."""
        if self._ladder_unknown is not None or self.record.revision != self.rt.config_revision:
            return None
        fees = self.sup.fees
        cap = fees.venue_order_cap(self.venue)
        fee = fees.maker_fee(self.venue, self.market_type)
        key = (
            self.rt.config_revision,
            self.rt.ladder_epoch,
            self.rt.range_min,
            self.rt.range_max,
            cap,
            fee,
        )
        if self.ladder is not None and key == self._ladder_key:
            return self.ladder
        ladder = build_ladder(self._effective_config(), meta, cap, fee)
        self.ladder = ladder
        self._ladder_key = key
        epoch = self.rt.ladder_epoch
        problem = self._ladder_problem(ladder)
        if problem is not None:
            # Fail closed: an impossible fingerprint, so the tick sees "the rules changed"
            # until a reload has built a new epoch with the market's current rules.
            self._ladder_meta = _UNVERIFIED
            if self._ladder_warned != problem:
                self._ladder_warned = problem
                logger.warning(
                    "Grid %d: ladder %d no longer matches what it built (%s)",
                    self.grid_id,
                    epoch,
                    problem,
                )
                self._log(
                    "warning",
                    f"Grid {self.grid_id}: ladder {epoch} rebuilt from {self.symbol}'s current "
                    f"market rules differs from the one it traded ({problem}); the grid plans "
                    "nothing from it and reloads.",
                )
        else:
            self._ladder_meta = self._meta_fingerprint(meta)
        if not ladder.stopped and ladder.rungs and epoch not in self.epochs and not self.read_only:
            info = EpochInfo(
                epoch=epoch,
                config_revision=self.rt.config_revision,
                range_min=ladder.range_lo,
                range_max=ladder.range_hi,
                lowest_rung_price=ladder.rungs[0].price,
                created_at=self.now,
            )
            self.epochs[epoch] = info
            self._writer.submit("epoch", lambda: self._store_epoch(info))
        self._changed()
        return ladder

    def _ladder_problem(self, ladder: Ladder) -> str | None:
        """How ``ladder`` (just rebuilt for the current epoch) differs from what that epoch left
        behind: its stored lowest rung and range, the spec each of its held rungs bought with,
        and the price and size of its live bids. None when nothing differs.

        A rebuild from the same settings and the same market rules gives the same ladder, so a
        difference means the market's rules (tick, lot, significant figures, minimums) changed
        since the epoch was built: the engine was down while the venue changed them."""
        epoch = self.rt.ladder_epoch
        stored = self.epochs.get(epoch)
        rungs = ladder.rungs if not ladder.stopped else ()
        if stored is not None:
            if not rungs:
                return "it can no longer be built"
            if rungs[0].price != stored.lowest_rung_price:
                return (
                    f"lowest rung {canon(rungs[0].price)}, it was {canon(stored.lowest_rung_price)}"
                )
            if stored.range_min is not None and ladder.range_lo != stored.range_min:
                return f"range starts at {_text(ladder.range_lo)}, it was {canon(stored.range_min)}"
            if stored.range_max is not None and ladder.range_hi != stored.range_max:
                return f"range ends at {_text(ladder.range_hi)}, it was {canon(stored.range_max)}"
        for key, flags in self.flags.items():
            if key[0] != epoch or flags.carry_over or not flags.has_spec:
                continue
            if key[1] >= len(rungs):
                return f"rung {key[1] + 1} holds inventory but the ladder has {len(rungs)}"
            rung = rungs[key[1]]
            if (rung.price, rung.tp_price, rung.size) != (flags.price, flags.tp_price, flags.size):
                return f"rung {key[1] + 1} bought at {canon(flags.price or ZERO)}"
        for order in self._live_orders(OrderPurpose.BID):
            if order.owner.ladder_epoch != epoch or order.owner.rung_index is None:
                continue
            index = order.owner.rung_index
            if index >= len(rungs):
                return f"a bid rests on rung {index + 1} but the ladder has {len(rungs)}"
            rung = rungs[index]
            if (order.price, order.size) != (rung.price, rung.size):
                return (
                    f"the bid of rung {index + 1} rests at {canon(order.price or ZERO)} x "
                    f"{canon(order.size)}, the rung is {canon(rung.price)} x {canon(rung.size)}"
                )
        return None

    def ladder_known(self) -> bool:
        """The current epoch's ladder is built from the settings it was built with."""
        return self._ladder_unknown is None

    async def _store_epoch(self, info: EpochInfo) -> None:
        stored = await self.sup.store.ensure_epoch(self.grid_id, info)
        self.epochs[stored.epoch] = stored

    # ===================================================================== modes

    def set_mode(self, expected: Iterable[RunnerMode], new: RunnerMode, *, reason: str) -> bool:
        """Compare-and-set (D-133): change the mode only when the current one is in
        ``expected`` and the transition is allowed; entering ACTIVE or STOP_EXIT also requires,
        right now, an armed engine, no kill switch running and the trading lease."""
        current = self.mode
        if current not in frozenset(expected) or new not in ALLOWED_TRANSITIONS[current]:
            return False
        if new in (RunnerMode.ACTIVE, RunnerMode.STOP_EXIT):
            engine = self.sup.engine
            if not (engine.is_armed() and not engine.kill_running() and engine.lease_held()):
                return False
        self.mode = new
        logger.info("Grid %d: %s -> %s (%s)", self.grid_id, current.value, new.value, reason)
        if new == RunnerMode.STOPPING:
            self._stopping_since = self.now
            self._stopping_alerted = False
        self._on_mode_changed(current, new)
        self._changed()
        self.request_tick()
        return True

    def _on_mode_changed(self, old: RunnerMode, new: RunnerMode) -> None:
        if new != RunnerMode.STOPPED:
            self._start_timer()
        if new in (RunnerMode.ACTIVE, RunnerMode.STOP_EXIT, RunnerMode.REBALANCING):
            self.disarm_cancelling = False
        # rt.error is NOT cleared here: only an arm check that has just passed (activate, the
        # end of a reload) or switching the grid on again clears it (_clear_error).
        if new == RunnerMode.STOPPED:
            self._release_market_if_idle()

    def _clear_error(self) -> None:
        """The arm check has just passed: the stored error no longer applies."""
        if self.rt.error is None:
            return
        self.rt = self.rt.replace(error=None)
        self._writer.submit("error", lambda: self._persist_runtime({"error": None}))

    def _enter_error(self, message: str) -> None:
        """ERROR: every live bid is cancelled, take-profits are kept, nothing is placed, the
        stop is still checked; the grid stays ON (switching it off and on retries)."""
        if self.mode == RunnerMode.ERROR:
            return
        if self.mode == RunnerMode.STOPPED:
            self.set_mode({RunnerMode.STOPPED}, RunnerMode.OBSERVE, reason="error")
        interrupted_exit = self.mode == RunnerMode.STOP_EXIT
        if not self.set_mode(ANY_MODE - {RunnerMode.ERROR}, RunnerMode.ERROR, reason=message):
            logger.error("Grid %d: error while %s: %s", self.grid_id, self.mode.value, message)
            return
        if interrupted_exit:
            # The stop exit resumes from ERROR (D-114), but not at once: an error that repeats
            # on every step would otherwise switch ERROR <-> STOP_EXIT on every tick.
            self._error_exit_streak += 1
            delay = min(
                self.cfg.refusal_backoff_s * (2 ** (self._error_exit_streak - 1)),
                self.cfg.max_backoff_s,
            )
            self._error_exit_after = self.now + timedelta(seconds=delay)
        self._error_base = message
        self.rt = self.rt.replace(error=message)
        self._writer.submit("error", lambda: self._persist_runtime({"error": message}))
        for order in self._live_orders(OrderPurpose.BID):
            self._cancel(order, CancelReason.ERROR, message)
        # Not "stopped": the grid stays ON, its take-profits keep resting (they can fill) and
        # its stop loss is still checked (Phase 4 review, round 2).
        self._alert(
            "grid_error",
            "error",
            f"Grid {self.grid_id} {self.symbol} hit an error: bids cancelled, take-profits kept",
            message,
            key=f"grid_error:{self.grid_id}",
        )
        self._log("error", f"Grid {self.grid_id} entered ERROR: {message}")

    def _can_trade(self) -> bool:
        """The engine is armed, no kill switch runs and this engine holds the lease (what
        set_mode requires to enter ACTIVE or STOP_EXIT)."""
        engine = self.sup.engine
        return engine.is_armed() and not engine.kill_running() and engine.lease_held()

    async def _persist_runtime(self, values: dict[str, Any]) -> None:
        """Store runtime columns the caller has ALREADY changed in memory. The returned row is
        not copied back: a later in-memory change (a stop that fired meanwhile) must never be
        overwritten by an older database row."""
        await self.sup.store.update_runtime(self.grid_id, values, self.now)

    def activate(self) -> EnableResult:
        """Derive the mode from the grid (boot, arm, enable, the end of a reload; §9.2): an
        unfinished stop exit resumes (STOP_EXIT) whatever the price did; new settings are
        applied first (a reload); otherwise the arm check decides ACTIVE or ERROR. Disarmed:
        OBSERVE."""
        if not self.record.enabled:
            return EnableResult(False, self.mode, (f"Grid {self.grid_id} is switched off.",))
        if self.mode == RunnerMode.STOPPING:
            return EnableResult(False, self.mode, (f"Grid {self.grid_id} is switching off.",))
        if self.mode == RunnerMode.REBALANCING:
            return EnableResult(True, self.mode)
        if self.mode == RunnerMode.STOPPED:
            self.set_mode({RunnerMode.STOPPED}, RunnerMode.OBSERVE, reason="switched on")
        armed = self._can_trade()
        if self.rt.stop_state == "exiting":
            # An unfinished stop exit resumes whatever the price did, from ERROR too (the exit
            # only sells; no arm check, §9.2).
            if armed and self.set_mode(
                {RunnerMode.OBSERVE, RunnerMode.ACTIVE, RunnerMode.ERROR},
                RunnerMode.STOP_EXIT,
                reason="stop exit",
            ):
                return EnableResult(True, RunnerMode.STOP_EXIT)
            if self.mode == RunnerMode.ERROR:
                return EnableResult(False, self.mode, (self._error_text(),))
            return EnableResult(True, self.mode)
        if self.mode == RunnerMode.ERROR:
            return EnableResult(False, self.mode, (self._error_text(),))
        if self._needs_reload():
            target = self.pending_record or self.record
            started_from = self.mode
            source: Literal["save", "rules"] = (
                "save"
                if self.pending_record is not None
                or self.rt.config_revision != self.record.revision
                else "rules"
            )
            if self.set_mode(
                {RunnerMode.OBSERVE, RunnerMode.ACTIVE},
                RunnerMode.REBALANCING,
                reason="new settings",
            ):
                self._reload_from, self._reload_source = started_from, source
                self._rebalance_task = self._spawn(self._run_rebalance("reload", target))
            return EnableResult(True, self.mode)
        if not armed:
            if self.mode == RunnerMode.ACTIVE:
                self.set_mode({RunnerMode.ACTIVE}, RunnerMode.OBSERVE, reason="disarmed")
            return EnableResult(True, self.mode)
        if self.mode == RunnerMode.ACTIVE:
            return EnableResult(True, RunnerMode.ACTIVE)
        check = self.sup.arm_check(self.grid_id)
        if not check.ok:
            reasons = [*check.reasons, *(issue.message for issue in check.issues)]
            self._enter_error("; ".join(reasons) or "The arm check failed.")
            return dataclasses.replace(check, mode=self.mode)
        if self.set_mode({RunnerMode.OBSERVE}, RunnerMode.ACTIVE, reason="armed"):
            self._clear_error()
            return dataclasses.replace(check, mode=RunnerMode.ACTIVE)
        return dataclasses.replace(check, ok=False, mode=self.mode)

    def _error_text(self) -> str:
        return self.rt.error or ERROR_FALLBACK

    def _needs_reload(self) -> bool:
        if self.pending_record is not None:
            return True
        if self._ladder_unknown is not None or self.rt.config_revision != self.record.revision:
            return True
        meta = self._read_meta()
        return (
            meta is not None
            and self._ladder_meta is not None
            and self._meta_fingerprint(meta) != self._ladder_meta
        )

    # ===================================================================== events in

    def request_tick(self, *, market: bool = False) -> None:
        """Ask for a tick soon. Book and print ticks run at most once per
        ``tick_min_interval_s``; order events, fills and timers tick at once (coalesced)."""
        if self._stopped or self.read_only or self._tick_pending:
            return
        if market and self._last_tick_at is not None:
            due = self._last_tick_at + timedelta(seconds=self.cfg.tick_min_interval_s)
            if self.now < due:
                if self._tick_timer is None:
                    self._tick_timer = self.scheduler.call_at(due, self._deferred_tick)
                return
        self._tick_pending = True
        asyncio.get_running_loop().call_soon(self._run_tick, context=contextvars.Context())

    def _deferred_tick(self) -> None:
        self._tick_timer = None
        self.request_tick()

    # --- OrderListener -----------------------------------------------------------------

    def on_order(self, order: ManagedOrder, previous: OrderState | None) -> None:
        if order.owner.grid_id != self.grid_id:
            return
        current = self.orders.get(order.row_id)
        if current is not None and current.event_seq > order.event_seq:
            return  # an older version delivered late
        self.orders[order.row_id] = order
        self._order_event.set()
        key = self._rung_of(order)
        purpose = order.owner.purpose
        self._settle_actions(order, previous, key)
        if order.terminal and previous in LIVE_STATES:
            self._on_closed(order, key)
        if (
            key is not None
            and order.state in (OrderState.RESTING, OrderState.PARTIALLY_FILLED)
            and previous in (None, OrderState.PENDING)
        ):
            self._reset_streak(key)  # an order that rests resets the rung's streak
        if purpose == OrderPurpose.TAKE_PROFIT and key is not None and order.live:
            flags = self.flags.get(key)
            if flags is not None and flags.parked and order.cancel_reason != CancelReason.PARK:
                self._set_flags(flags.replace(parked=False, parked_at=None))
        self._prune(order)
        self._changed()
        self.request_tick()

    def _settle_actions(
        self, order: ManagedOrder, previous: OrderState | None, key: RungKey | None
    ) -> None:
        """An action is no longer "in flight" once the order manager has RECORDED its answer:
        a place's order has left ``pending`` (or its outcome is known to be unknown: it stays
        live, so its rung stays blocked by the record itself); a cancel's request is stored.
        From then on the record governs the rung.

        Why here and not when ``om.place()`` / ``om.cancel()`` return: this runs inline in the
        order manager's committed job, so the runner's view changes at a well-defined moment;
        the call's own continuation runs some loop turns later, which made replays depend on
        real time."""
        for action_id, action in list(self.actions.items()):
            if action.kind == "cancel":
                if action.client_id == order.client_id and (
                    order.cancel_requested_at is not None or order.terminal
                ):
                    del self.actions[action_id]
                continue
            if action.kind not in _KINDS_BY_PURPOSE.get(order.owner.purpose, ()):
                continue
            if action.rung != key:
                continue
            if action.row_id is None:
                if previous is not None:
                    continue  # not the row this action wrote
                action.row_id = order.row_id  # write-ahead: its row now exists
            if action.row_id != order.row_id:
                continue
            if order.state != OrderState.PENDING or order.unknown_since is not None:
                del self.actions[action_id]

    def _on_closed(self, order: ManagedOrder, key: RungKey | None) -> None:
        purpose = order.owner.purpose
        unrequested_unfilled = (
            order.state == OrderState.CANCELLED
            and order.filled_size == 0
            and order.cancel_requested_at is None
        )
        if purpose == OrderPurpose.STOP_EXIT:
            if order.filled_size == 0:
                # An IOC that found nothing to sell: try again a moment later, not every tick.
                self._stop_retry_after = self.now + timedelta(seconds=self.cfg.tp_reject_backoff_s)
            return
        if key is None:
            return
        if order.state == OrderState.REJECTED or unrequested_unfilled:
            base = (
                self.cfg.bid_reject_backoff_s
                if purpose == OrderPurpose.BID
                else self.cfg.tp_reject_backoff_s
            )
            self._backoff(key, base, order.reject_reason or order.state.value)
        if (
            purpose == OrderPurpose.TAKE_PROFIT
            and order.cancel_reason == CancelReason.PARK
            and order.state == OrderState.CANCELLED
        ):
            self._park_pending[key] = order.row_id
            self._settle_parks()

    def on_fill(self, fill: FillRecord) -> None:
        owner = fill.owner
        if owner is None or owner.grid_id != self.grid_id:
            return
        if fill.row_id in self.applied_fill_ids:
            return
        self.recent_fills.appendleft(fill)
        self._submit_fill(fill)
        self._changed()

    def on_reconciled(self, report: ReconcileReport) -> None:
        if report.venue == self.venue and report.account == self.account:
            self.request_tick()

    # --- MarketListener ----------------------------------------------------------------

    def on_book(self, book: OrderBook) -> None:
        self._book = book
        self._prune_prints()
        self.request_tick(market=True)

    def on_trade(self, trade: Trade, received_at: datetime) -> None:
        self._prints.append((trade, received_at))
        self._prune_prints()
        self.request_tick(market=True)

    def on_book_invalid(self, venue: Any, symbol: str, reason: str) -> None:
        self._book = None
        self.request_tick(market=True)

    def _prune_prints(self) -> None:
        """Keep the prints of the last ``stop_print_lookback_s`` and those since the latest
        book (the ask and bid estimates use them)."""
        keep_after = self.now - timedelta(seconds=self.cfg.stop_print_lookback_s)
        book = self._book
        if book is not None and book.received_at < keep_after:
            keep_after = book.received_at
        while self._prints and self._prints[0][1] < keep_after:
            self._prints.popleft()

    # ===================================================================== subscriptions

    def needs_market(self) -> bool:
        """Follow the market while the grid is ON, has live orders, or (a perp) still holds
        inventory: a switched-off perp grid's position keeps paying or receiving funding on the
        paper account, so its funding times must still be seen and recorded (§9.7)."""
        if self.mode != RunnerMode.STOPPED or self._live_orders():
            return True
        return self._funding is not None and self.open_qty() > 0

    async def ensure_subscriptions(self) -> None:
        """Follow the market (hub listener) and hold it on the paper venue (it only listens to
        markets with a holder or a live order) while the grid is ON or has live orders."""
        if self.read_only or self._stopped or self._subscribing or not self.needs_market():
            return
        self._subscribing = True
        try:
            if self._market_handle is None:
                try:
                    self._market_handle = await self.market.add_market_listener(
                        self.venue, self.symbol, self
                    )
                except Exception as exc:
                    logger.warning(
                        "Grid %d: market listener for %s not registered (%s); retrying",
                        self.grid_id,
                        self.symbol,
                        type(exc).__name__,
                    )
            paper = self.sup.paper
            if paper is not None and not self._paper_held:
                try:
                    await paper.ensure_market(self.venue, self.symbol, f"grid:{self.grid_id}")
                    self._paper_held = True
                except Exception as exc:
                    logger.warning(
                        "Grid %d: paper venue does not follow %s yet (%s); retrying",
                        self.grid_id,
                        self.symbol,
                        type(exc).__name__,
                    )
        finally:
            self._subscribing = False
        self.request_tick()

    @property
    def market_ready(self) -> bool:
        return self._market_handle is not None and (self.sup.paper is None or self._paper_held)

    def _release_market_if_idle(self) -> None:
        if self.needs_market():
            return
        if self._market_handle is not None:
            try:
                self.market.remove_market_listener(self._market_handle)
            except Exception:
                logger.exception("Grid %d: could not remove its market listener", self.grid_id)
            self._market_handle = None
        if self._paper_held and self.sup.paper is not None:
            self.sup.paper.release_market(self.venue, self.symbol, f"grid:{self.grid_id}")
            self._paper_held = False
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._book = None
        self._prints.clear()

    def _start_timer(self) -> None:
        if self._timer is not None or self.read_only or self._stopped:
            return
        self._timer = self.scheduler.call_at(
            self.now + timedelta(seconds=self.cfg.timer_tick_s), self._on_timer
        )

    def _on_timer(self) -> None:
        self._timer = None
        if self._stopped:
            return
        if self.needs_market():
            if not self.market_ready:
                self._spawn(self.ensure_subscriptions())
            self._start_timer()
        else:
            self._release_market_if_idle()  # switched off and nothing left to follow
        if self.held_back and not self.read_only:
            self._writer.submit("held_back", self._retry_held_back)
        self.request_tick()

    # ===================================================================== lifecycle

    async def start(self) -> None:
        """Boot: register for this grid's order events, take the order manager's live orders
        of the grid, apply every owned fill without a marker (oldest first), follow the
        market when needed. Read-only (no trading lease): only the stored figures."""
        if self.read_only:
            meta = self._read_meta()
            if meta is not None:
                try:
                    self._ensure_ladder(meta)
                except Exception:
                    logger.exception("Grid %d: its ladder could not be built", self.grid_id)
            self._update_status()
            return
        self.om.register_owner(self.grid_id, self)
        self._registered = True
        # Synchronously after registering: every event from here on reaches on_order, and the
        # order manager's memory already holds every live order of the grid.
        for order in self.om.owned(self.grid_id, live_only=False):
            current = self.orders.get(order.row_id)
            if current is None or current.event_seq <= order.event_seq:
                self.orders[order.row_id] = order
        for order in list(self.orders.values()):
            self._prune(order)
        meta = self._read_meta()
        if meta is not None:
            try:
                self._ensure_ladder(meta)
            except Exception as exc:
                logger.exception("Grid %d: its ladder could not be built", self.grid_id)
                self._meta_error = f"The ladder could not be built ({type(exc).__name__})."
        # Every owned fill without a marker, oldest first (a fill attributed between the
        # supervisor's load and the registration above is included: read it again now).
        for fill in await self.sup.store.unapplied_fills(self.grid_id):
            self._submit_fill(fill)
        if self.needs_market():
            self._start_timer()
        await self.ensure_subscriptions()
        self._update_status()

    async def stop(self) -> None:
        """Stop planning (engine shutdown): timers, listeners, tasks. Orders are NOT
        cancelled (resting orders outlive the process, D-103)."""
        self._stopped = True
        for handle in (self._timer, self._tick_timer):
            if handle is not None:
                handle.cancel()
        self._timer = self._tick_timer = None
        if self._registered:
            self.om.unregister_owner(self.grid_id)
            self._registered = False
        if self._market_handle is not None:
            try:
                self.market.remove_market_listener(self._market_handle)
            except Exception:
                logger.exception("Grid %d: could not remove its market listener", self.grid_id)
            self._market_handle = None
        if self._paper_held and self.sup.paper is not None:
            self.sup.paper.release_market(self.venue, self.symbol, f"grid:{self.grid_id}")
            self._paper_held = False
        # Let queued database writes finish (briefly); then stop everything.
        if not self._writer.idle():
            try:
                await asyncio.wait_for(self._drain_writer(), timeout=2.0)
            except (TimeoutError, asyncio.CancelledError):
                logger.warning("Grid %d: database writes left at shutdown", self.grid_id)
        self._writer.stop()
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _drain_writer(self) -> None:
        # Shutdown only (real time, like the order manager's stop()): poll the writer.
        while not self._writer.idle():  # noqa: ASYNC110 - the writer has no event to wait on
            await asyncio.sleep(0.005)

    def _runtime_missing(self) -> None:
        """A write found the grid's runtime row gone: if the grid itself is deleted, stop
        following it (the supervisor forgets it); otherwise the state is broken: ERROR."""
        self.sup.spawn(self.sup.drop_if_deleted(self.grid_id))

    def abandon(self) -> None:
        """Drop everything at once (tests: a crash). Nothing is written."""
        self._stopped = True
        for handle in (self._timer, self._tick_timer):
            if handle is not None:
                handle.cancel()
        self._writer.stop()
        for task in list(self._tasks):
            task.cancel()
        if self._registered:
            self.om.unregister_owner(self.grid_id)
        if self._market_handle is not None:
            with contextlib.suppress(Exception):  # a crash: nothing may stop the teardown
                self.market.remove_market_listener(self._market_handle)

    # ===================================================================== orders: reads

    def _rung_of(self, order: ManagedOrder) -> RungKey | None:
        owner = order.owner
        if owner.purpose == OrderPurpose.STOP_EXIT:
            return None
        if owner.ladder_epoch is None or owner.rung_index is None:
            return None
        return (owner.ladder_epoch, owner.rung_index)

    def _live_orders(self, purpose: OrderPurpose | None = None) -> list[ManagedOrder]:
        return [
            o
            for o in self.orders.values()
            if o.live and (purpose is None or o.owner.purpose == purpose)
        ]

    def _unsettled_of(self, order: ManagedOrder) -> Decimal:
        return unsettled(order, self.applied.get(order.row_id, ZERO))

    def _prune(self, order: ManagedOrder) -> None:
        """Forget an order once it is closed and every fill it reports is applied."""
        if order.terminal and self._unsettled_of(order) == 0:
            self.orders.pop(order.row_id, None)
            self._unsettled_since.pop(order.row_id, None)
            self._transit_reported.discard(order.row_id)

    def unsettled_orders(self) -> list[ManagedOrder]:
        return [o for o in self.orders.values() if self._unsettled_of(o) > 0]

    def has_unsettled(self) -> bool:
        return any(self._unsettled_of(o) > 0 for o in self.orders.values())

    def unsettled_buy_cost(self) -> Decimal:
        with grid_context():
            total = ZERO
            for order in self.orders.values():
                if order.side != Side.BUY or order.price is None:
                    continue
                gap = self._unsettled_of(order)
                if gap > 0:
                    piece = gap * order.price
                    total = total + piece
            return total

    def _bid_exposure(self, ladder: Ladder, epoch: int) -> Decimal:
        """Risk check 14's sum for this grid, as the runner can see it: the held cost, the
        cost of buy fills in transit, what every live bid can still buy (price x (size -
        reported filled), cancel-requested ones included: they rest until the venue confirms)
        and every bid action on its way whose record is not live yet (its rung's notional;
        the risk engine counts it as a reservation)."""
        live_rows: set[int] = set()
        with grid_context():
            total = self.held_cost() + self.unsettled_buy_cost()
            for order in self._live_orders(OrderPurpose.BID):
                live_rows.add(order.row_id)
                if order.price is None:
                    continue
                piece = order.price * order.remaining
                total = total + piece
            for action in self.actions.values():
                if action.kind != "bid" or action.rung is None:
                    continue
                if action.row_id is not None and action.row_id in live_rows:
                    continue
                action_epoch, index = action.rung
                if action_epoch == epoch and index < len(ladder.rungs):
                    total = total + ladder.rungs[index].notional
        return total

    def open_qty(self) -> Decimal:
        return open_qty(self.lots)

    def held_cost(self) -> Decimal:
        return held_cost(self.lots)

    def has_exposure(self) -> bool:
        """Inventory (any epoch, unsettled buys included) or a live bid."""
        if self.open_qty() > 0:
            return True
        if any(o.side == Side.BUY and self._unsettled_of(o) > 0 for o in self.orders.values()):
            return True
        return bool(self._live_orders(OrderPurpose.BID))

    # ===================================================================== rungs

    def _specs(self) -> dict[RungKey, RungSpec]:
        """Every rung's spec: the current ladder's rungs, then the stored spec of every rung
        that holds inventory (the spec it BOUGHT with wins over a rebuilt ladder: after a
        restart the ladder may not be rebuildable from the settings it was built with), the
        carry-over rows, and, for a held rung with no spec at all (lots stored before specs
        were), a spec rebuilt from its own lots. A held rung is never left without a spec: it
        would never get a take-profit (Phase 4 review, round 2)."""
        specs: dict[RungKey, RungSpec] = {}
        epoch = self.rt.ladder_epoch
        ladder = self.ladder if self._ladder_unknown is None else None
        ladder_rungs = ladder.rungs if ladder is not None and not ladder.stopped else ()
        for rung in ladder_rungs:
            specs[(epoch, rung.index)] = RungSpec(
                epoch=epoch,
                index=rung.index,
                price=rung.price,
                tp_price=rung.tp_price,
                size=rung.size,
                notional=rung.notional,
                carry_over=False,
                below_min=rung.below_min_size or rung.below_min_notional,
            )
        for key, flags in self.flags.items():
            if flags.price is None or flags.tp_price is None or flags.size is None:
                continue
            current = key[0] == epoch and not flags.carry_over
            if not current and not flags.carry_over:
                continue  # an old epoch's row without carry-over: nothing rests on it
            below_min = False
            if current and key[1] < len(ladder_rungs):
                rung = ladder_rungs[key[1]]
                below_min = rung.below_min_size or rung.below_min_notional
            specs[key] = RungSpec(
                epoch=key[0],
                index=key[1],
                price=flags.price,
                tp_price=flags.tp_price,
                size=flags.size,
                notional=computed_notional(flags.price, flags.size),
                carry_over=not current,
                below_min=below_min,
            )
        for lot in self.lots:
            key = lot.rung_key
            if key in specs or lot.qty_open <= 0:
                continue
            spec = self._spec_from_lots(key)
            if spec is not None:
                specs[key] = spec
        return specs

    def _spec_from_lots(self, key: RungKey) -> RungSpec | None:
        """A held rung with no stored spec and no ladder rung (lots stored before rung specs
        were, or a ladder that cannot be rebuilt): its price is the highest price its lots were
        bought at, its take-profit that price plus the take-profit (rounded up to the tick, as
        a late buy's carry-over row), its size what it holds. The lot floor (D-136) still
        applies on top."""
        meta = self.meta
        lots = [lot for lot in self.lots if lot.rung_key == key and lot.qty_open > 0]
        if meta is None or not lots:
            return None
        price = max(lot.price for lot in lots)
        held = sum((lot.qty_open for lot in lots), ZERO)
        tp = self._tp_from(price, meta)
        if key not in self._spec_warned:
            self._spec_warned.add(key)
            logger.warning(
                "Grid %d rung %s holds %s with no stored spec: priced from its lots (%s)",
                self.grid_id,
                key,
                held,
                price,
            )
        return RungSpec(
            epoch=key[0],
            index=key[1],
            price=price,
            tp_price=tp,
            size=held,
            notional=computed_notional(price, held),
            carry_over=key[0] != self.rt.ladder_epoch,
            below_min=False,
        )

    def _tp_from(self, price: Decimal, meta: MarketMeta) -> Decimal:
        """``price`` plus the take-profit, rounded UP to the tick (§9.7's late-buy rule)."""
        with grid_context():
            f = self.record.config.take_profit_bps / BPS
            tf = ONE + f
            raw = price * tf
        return round_computed_price_to_tick(
            snap(raw), meta.tick_size, RoundingMode.UP, max_sig_figs=meta.max_price_sig_figs
        )

    def _rung_states(self) -> dict[RungKey, _RungState]:
        specs = self._specs()
        meta = self.meta
        orders_by: dict[RungKey, list[ManagedOrder]] = {}
        for order in self.orders.values():
            key = self._rung_of(order)
            if key is not None:
                orders_by.setdefault(key, []).append(order)
        held_by: dict[RungKey, Decimal] = {}
        for lot in self.lots:
            held_by[lot.rung_key] = held_by.get(lot.rung_key, ZERO) + lot.qty_open
        keys = set(specs) | set(orders_by) | set(held_by)
        states: dict[RungKey, _RungState] = {}
        for key in keys:
            spec = specs.get(key)
            held = held_by.get(key, ZERO)
            flags = self.flags.get(key)
            can_place = (
                spec is not None and meta is not None and placeable(held, spec.tp_price, meta)
            )
            parked = (flags is not None and flags.parked) or key in self._park_pending
            orders = sorted(orders_by.get(key, []), key=lambda o: o.row_id)
            phase = derive_phase(
                orders, self.applied, held=held, parked=parked, can_place=can_place
            )
            states[key] = _RungState(key, spec, phase, held, orders, flags)
        return states

    def _lots_of(self, key: RungKey) -> list[Lot]:
        return [lot for lot in self.lots if lot.rung_key == key]

    def _in_backoff(self, key: RungKey) -> bool:
        flags = self.flags.get(key)
        return flags is not None and flags.retry_after is not None and self.now < flags.retry_after

    def _set_flags(self, flags: RungFlags) -> None:
        """Change a rung's flags in memory now and store them (in order, in the background)."""
        self.flags[flags.key] = flags
        if flags.is_default():
            self.flags.pop(flags.key, None)
        if not self.read_only:
            self._writer.submit(
                "rung", lambda: self.sup.store.save_rung(self.grid_id, flags, self.now)
            )
        self._changed()

    def _backoff(self, key: RungKey, base_s: float, why: str) -> None:
        """A refusal, a rejection or an unrequested unfilled close (a post-only crossing on
        any venue): wait before trying the rung again. From the fourth in a row the delay
        doubles per step, up to ``max_backoff_s``; a fill or an order that rests resets it."""
        flags = self.flags.get(key) or RungFlags(epoch=key[0], index=key[1])
        streak = flags.reject_streak + 1
        delay = base_s if streak <= 3 else base_s * (2 ** (streak - 3))
        delay = min(delay, self.cfg.max_backoff_s)
        self._set_flags(
            flags.replace(reject_streak=streak, retry_after=self.now + timedelta(seconds=delay))
        )
        logger.info(
            "Grid %d rung %s: backing off %.1f s (streak %d): %s",
            self.grid_id,
            key,
            delay,
            streak,
            why,
        )

    def _reset_streak(self, key: RungKey) -> None:
        flags = self.flags.get(key)
        if flags is not None and (flags.reject_streak or flags.retry_after is not None):
            self._set_flags(flags.replace(reject_streak=0, retry_after=None))

    # ===================================================================== the tick

    def _run_tick(self) -> None:
        self._tick_pending = False
        if self._stopped or self.read_only:
            return
        self._last_tick_at = self.now
        self._summary_cache = None
        try:
            self._tick()
        except Exception as exc:
            logger.exception("Grid %d: tick failed", self.grid_id)
            self._enter_error(f"Internal error in the grid runner ({type(exc).__name__}).")
        self._update_status()

    def _tick(self) -> None:
        mode = self.mode
        if (
            mode in (RunnerMode.STOPPED, RunnerMode.STOPPING)
            and self._funding is not None
            and self.lots
        ):
            # Switched off, but a perp position it still holds keeps paying or receiving
            # funding on the paper account: record it for the grid too (§9.7).
            self._funding_step(self._live_ticker())
        if mode == RunnerMode.STOPPED:
            # Switched off: nothing is placed. An order that shows up live anyway (a
            # reconciliation reopened it) is cancelled: no order of a switched-off grid rests.
            for order in self._live_orders():
                self._cancel(order, CancelReason.STOPPING, "the grid is switched off")
            return
        if mode == RunnerMode.STOPPING:
            self._stopping_step()
            return
        # --- 2. read the market
        meta = self._read_meta()
        book = self._live_book()
        ticker = self._live_ticker()
        ref = self._reference(book, ticker)
        self._ref = ref
        stop_ref = ref if ref is not None else self._newest_recent_print()
        if ref is not None:
            self._persist_ref(ref)
        stale_rules = False
        if meta is not None:
            fingerprint = self._meta_fingerprint(meta)
            if self._ladder_meta is not None and fingerprint != self._ladder_meta:
                # The market's rules changed: a reload rebuilds the ladder (held rungs carry
                # over); until then the old ladder stays (a STOP_EXIT keeps selling) but no
                # bid is planned from it. A reload that already failed with these very rules
                # is not retried (no reload loop): the grid waits in ERROR until the rules
                # change again, the operator saves, or switches it off and on.
                stale_rules = True
                if fingerprint != self._meta_failed and self._start_reload_for_meta():
                    return
            else:
                self._ensure_ladder(meta)
        if ref is not None:
            self._track_outside(ref)
        self._funding_step(ticker)
        self._settle_parks()
        # --- 3. duplicates and orphans
        self._cancel_duplicates_and_orphans()
        # --- 4. the fill barrier's timers
        self._fill_barrier_timers()
        # --- 5. the stop loss
        if self._stop_step(stop_ref, book):
            return
        if self.rt.stop_state == "exiting" and self.mode == RunnerMode.ERROR:
            # A stop that fired (or was pending) while the grid is in ERROR still sells once
            # the engine can trade (D-114). Never back to OBSERVE from ERROR (not allowed): if
            # the engine cannot trade, it stays ERROR and the next arm resumes the exit. An
            # error that interrupted the exit waits out its backoff first.
            due = self._error_exit_after is None or self.now >= self._error_exit_after
            if due:
                self.set_mode({RunnerMode.ERROR}, RunnerMode.STOP_EXIT, reason="stop exit")
            return
        if (
            self.rt.stop_state == "exiting"
            and self.mode == RunnerMode.OBSERVE
            and self._can_trade()
        ):
            # A pending stop exit and an engine that can trade (an arm is activating the
            # grids): sell now. Disarmed, set_mode refuses and the exit waits for the arm.
            self.set_mode({RunnerMode.OBSERVE}, RunnerMode.STOP_EXIT, reason="stop exit")
            return
        if self.rt.stop_state == "exiting" and self.mode in (
            RunnerMode.ACTIVE,
            RunnerMode.REBALANCING,
        ):
            # A stop decided earlier (or while the engine was being disarmed): never plan bids.
            if not self.set_mode(
                {RunnerMode.ACTIVE, RunnerMode.REBALANCING},
                RunnerMode.STOP_EXIT,
                reason="stop exit",
            ):
                self.set_mode(
                    {RunnerMode.ACTIVE, RunnerMode.REBALANCING},
                    RunnerMode.OBSERVE,
                    reason="stop exit waits for arming",
                )
            return
        mode = self.mode
        # --- 6. OBSERVE, ERROR
        if mode in (RunnerMode.OBSERVE, RunnerMode.ERROR):
            return
        # --- 7. STOP_EXIT
        if mode == RunnerMode.STOP_EXIT:
            self._exit_step(book)
            return
        # --- 8. the market must be live (and the ladder built with its current rules)
        if book is None or ref is None or meta is None or self.ladder is None:
            return
        if not self.market_ready:
            return
        if stale_rules:
            return  # the ladder is of rules the venue no longer has: plan nothing from it
        # --- 10. a move or a reload runs in its own task
        if mode == RunnerMode.REBALANCING or self._move_requested:
            return
        if self._maybe_start_move(ref):
            return
        # --- 9, 11, 12. plan and act
        if self.rt.stop_state == "none":
            self._plan_and_act(meta, book, ref)

    def _live_book(self) -> OrderBook | None:
        try:
            return self.market.live_book(self.venue, self.symbol)
        except Exception:
            return None

    def _live_ticker(self) -> Ticker | None:
        try:
            return self.market.live_ticker(self.venue, self.symbol)
        except Exception:
            return None

    @staticmethod
    def _reference(book: OrderBook | None, ticker: Ticker | None) -> Decimal | None:
        snapshot: BookSnapshot | None = None
        if book is not None:
            try:
                snapshot = BookSnapshot.from_order_book(book)
            except ValueError:
                snapshot = None  # a crossed or malformed book is no book
        prices = TickerPrices(ticker.mid, ticker.last, ticker.mark) if ticker is not None else None
        return reference_price(snapshot, prices)

    def _newest_recent_print(self) -> Decimal | None:
        horizon = self.now - timedelta(seconds=self.cfg.stop_print_lookback_s)
        for trade, received_at in reversed(self._prints):
            if received_at >= horizon:
                return trade.price
        return None

    def _recent_prints(self) -> list[Trade]:
        horizon = self.now - timedelta(seconds=self.cfg.stop_print_lookback_s)
        return [trade for trade, received_at in self._prints if received_at >= horizon]

    def _prints_since(self, book: OrderBook) -> list[Trade]:
        return [trade for trade, received_at in self._prints if received_at >= book.received_at]

    def _persist_ref(self, ref: Decimal) -> None:
        last = self._last_ref_persist_at
        if last is not None and self.now - last < timedelta(seconds=self.cfg.last_ref_persist_s):
            return
        self._last_ref_persist_at = self.now
        at = self.now
        self.rt = self.rt.replace(last_ref_price=ref, last_ref_at=at)
        self._writer.submit(
            "last_ref",
            lambda: self._persist_runtime({"last_ref_price": ref, "last_ref_at": at}),
        )

    # --- STOPPING ------------------------------------------------------------------------

    def _stopping_step(self) -> None:
        for order in self._live_orders():
            self._cancel(order, CancelReason.STOPPING)
        if not self._live_orders() and not self.actions:
            if self.set_mode({RunnerMode.STOPPING}, RunnerMode.STOPPED, reason="orders cancelled"):
                self._log("info", f"Grid {self.grid_id} switched off: no orders left.")
            return
        since = self._stopping_since
        if (
            since is not None
            and not self._stopping_alerted
            and self.now - since >= timedelta(seconds=self.cfg.stopping_alert_after_s)
        ):
            self._stopping_alerted = True
            self._alert(
                "grid_error",
                "warning",
                f"Grid {self.grid_id} is still switching off",
                f"{len(self._live_orders())} order(s) were still open "
                f"{int(self.cfg.stopping_alert_after_s)} s after the grid was switched off; "
                "their cancels keep being sent.",
                key=f"grid_stopping:{self.grid_id}",
            )

    # --- duplicates and orphans ----------------------------------------------------------

    def _cancel_duplicates_and_orphans(self) -> None:
        by_rung: dict[RungKey, list[ManagedOrder]] = {}
        for order in self._live_orders():
            key = self._rung_of(order)
            if key is not None:
                by_rung.setdefault(key, []).append(order)
        epoch = self.rt.ladder_epoch
        for key, orders in by_rung.items():
            if len(orders) > 1:
                keep = min(orders, key=_duplicate_rank)
                for order in orders:
                    if order.row_id != keep.row_id:
                        self._cancel(order, CancelReason.DUPLICATE, f"rung {key} had two orders")
                confirmed = sum(1 for o in orders if _venue_evidence(o))
                last = self._dup_alerted.get(key)
                if last is None or self.now - last >= DUPLICATE_ALERT_EVERY:
                    self._dup_alerted[key] = self.now
                    self._alert(
                        "order_duplicate",
                        "error",
                        f"Grid {self.grid_id}: two live orders on one rung",
                        f"Rung {key[1] + 1} (ladder {key[0]}) had {len(orders)} live order "
                        f"records ({confirmed} seen by the venue); kept {keep.client_id}, "
                        "cancelled the others.",
                        key=f"order_duplicate:{self.grid_id}:{key[0]}:{key[1]}",
                    )
            for order in orders:
                if order.owner.purpose == OrderPurpose.BID and key[0] != epoch:
                    self._cancel(order, CancelReason.MOVE, "a bid of an older ladder")

    # --- the fill barrier ------------------------------------------------------------------

    @property
    def _fills_missing_key(self) -> str:
        return f"fills_missing:{self.grid_id}"

    def _fills_missing_still_open(self) -> bool:
        try:
            found = self.om.open_mismatches(
                grid_id=self.grid_id, kinds=frozenset({"fills_missing"})
            )
        except Exception:
            return False
        return any(m.key == self._fills_missing_key for m in found)

    def _resolve_fills_missing(self) -> None:
        self._fills_missing_open = False
        self.om.resolve_reported_mismatch(
            self._fills_missing_key, venue=self.venue, account=self.account
        )

    def _fill_barrier_timers(self) -> None:
        now = self.now
        reconcile_after = timedelta(seconds=self.cfg.settle_reconcile_after_s)
        mismatch_after = timedelta(seconds=self.cfg.settle_mismatch_after_s)
        overdue: list[ManagedOrder] = []
        for order in list(self.orders.values()):
            gap = self._unsettled_of(order)
            if gap <= 0:
                self._unsettled_since.pop(order.row_id, None)
                continue
            since = self._unsettled_since.setdefault(order.row_id, now)
            age = now - since
            if age >= reconcile_after and order.row_id not in self._transit_reported:
                self._transit_reported.add(order.row_id)
                self.om.request_reconcile(self.venue, self.account, "anomaly")
                self._alert(
                    "fills_in_transit",
                    "warning",
                    f"Grid {self.grid_id}: fills in transit",
                    f"Order {order.client_id} reports {canon(order.filled_size)} {self.base} "
                    f"filled, but only {canon(self.applied.get(order.row_id, ZERO))} reached the "
                    f"grid {int(self.cfg.settle_reconcile_after_s)} s later; reconciling.",
                    key=f"fills_in_transit:{self.grid_id}:{order.row_id}",
                )
            if age >= mismatch_after:
                overdue.append(order)
        mismatch_key = self._fills_missing_key
        if overdue and not self._fills_missing_open:
            self._fills_missing_open = True
            first = overdue[0]
            gap = self._unsettled_of(first)
            self.om.report_mismatch(
                Mismatch(
                    kind="fills_missing",
                    severity="error",
                    key=mismatch_key,
                    symbol=self.symbol,
                    client_id=first.client_id,
                    venue_order_id=first.venue_order_id,
                    grid_ids=(self.grid_id,),
                    message=(
                        f"Grid {self.grid_id}: order {first.client_id} reports {canon(gap)} "
                        f"{self.base} of fills that never reached the grid for "
                        f"{int(self.cfg.settle_mismatch_after_s)} s; its bids are paused."
                    ),
                    detail={"grid_id": self.grid_id, "client_id": first.client_id},
                ),
                venue=self.venue,
                account=self.account,
            )
        elif (
            not overdue
            and not self.has_unsettled()
            and (self._fills_missing_open or self._fills_missing_still_open())
        ):
            # Resolved once the fills are applied (§9.3): nothing of the grid is unsettled. Also
            # one reported before a restart (the order manager reloads it), or one a
            # reconciliation run put back in memory while the resolve was being stored: it
            # used to stay open for ever, pausing every bid.
            self._resolve_fills_missing()
        # Backstop: an order unsettled this long may have fills the database holds that never
        # reached on_fill (a commit whose answer was lost). Re-read them, at most once per
        # settle_reconcile_after_s while anything stays unsettled.
        long_unsettled = any(
            now - since >= reconcile_after for since in self._unsettled_since.values()
        )
        last = self._last_fill_reread_at
        if (
            long_unsettled
            and not self.read_only
            and (last is None or now - last >= reconcile_after)
        ):
            self._last_fill_reread_at = now
            self._writer.submit("reread_fills", self._reread_unapplied)

    # --- the stop loss ---------------------------------------------------------------------

    def _current_lowest(self) -> Decimal | None:
        """The current epoch's lowest rung: the one stored when the epoch was built (D-114's
        anchor, the stop's source of truth), never a ladder rebuilt with other settings."""
        stored = self.epochs.get(self.rt.ladder_epoch)
        if stored is not None:
            return stored.lowest_rung_price
        if self._ladder_unknown is not None:
            return None
        ladder = self.ladder
        if ladder is None or ladder.stopped or not ladder.rungs:
            return None
        return ladder.rungs[0].price

    def _anchor_lows(self, epochs: Iterable[int]) -> list[Decimal]:
        """The lowest rung of each epoch in ``epochs`` (stored per epoch). An epoch whose row
        was never stored (the engine stopped before its lazy write) anchors at the lowest price
        its open lots were bought at: never no stop for inventory the grid holds."""
        lows: list[Decimal] = []
        for epoch in sorted(set(epochs)):
            info = self.epochs.get(epoch)
            if info is not None:
                lows.append(info.lowest_rung_price)
                continue
            prices = [
                lot.price
                for lot in self.lots
                if lot.qty_open > 0 and self._lot_origin(lot) == epoch and lot.price > 0
            ]
            if prices:
                lows.append(min(prices))
        return lows

    def _lot_origin(self, lot: Lot) -> int:
        """The epoch whose ladder anchors this lot's stop: where it was bought (a dust re-tag
        does not change it); an adopted lot (no fill) anchors to the ladder it is tagged on."""
        origin = self._lot_origins.get(lot.id)
        return origin if origin is not None else lot.ladder_epoch

    def _current_own_exposure(self) -> bool:
        """The current ladder has exposure of its own: a live or unsettled bid of its epoch,
        or an open lot BOUGHT on it (not re-tagged onto it, not adopted onto it)."""
        epoch = self.rt.ladder_epoch
        for order in self.orders.values():
            if order.owner.purpose != OrderPurpose.BID or order.owner.ladder_epoch != epoch:
                continue
            if order.live or self._unsettled_of(order) > 0:
                return True
        for lot in self.lots:
            if lot.qty_open <= 0 or lot.adopted:
                continue
            if self._lot_origins.get(lot.id, lot.ladder_epoch) == epoch:
                return True
        return any(
            a.kind == "bid" and a.rung is not None and a.rung[0] == epoch
            for a in self.actions.values()
        )

    def _note_engagement(self, ref: Decimal | None) -> None:
        """Latch the current ladder as engaged (see ``_engaged_epoch``)."""
        epoch = self.rt.ladder_epoch
        if self._engaged_epoch == epoch or self._ladder_unknown is not None:
            return
        lowest = self._current_lowest()
        if lowest is None:
            return
        if self._current_own_exposure() or (ref is not None and ref >= lowest):
            self._engaged_epoch = epoch

    def current_stop(self) -> Decimal | None:
        """The grid's stop (§9.8, D-114 as amended): the highest of

        - the stop of every ladder an open lot was BOUGHT on (or, adopted, is tagged on), and
          of every ladder whose bid has fills in transit, other than the current one;
        - the current ladder's stop, once it is engaged (exposure of its own, or the price has
          been at or above its lowest rung since it became current).

        So a save that moves the ladder above the price (a range dragged up, bins shifted up,
        a dynamic grid's moved range reset) cannot fire the stop on inventory it never bought,
        while a trailing grid that moved up still raises its stop."""
        epoch = self.rt.ladder_epoch
        anchors = self._anchor_epochs()
        stop_bps = self.record.config.risk.stop_loss_bps
        if self._ladder_unknown is not None:
            # The ladder this epoch was built with is not known (saved settings not applied
            # yet at boot): until the reload that applies them, the epoch counts like an older
            # one, through what it holds, and the stop is the one the saved settings give (the
            # API's stop check asked about exactly that, §9.10). Its lowest rung is the stored
            # one, never the saved settings' (which would fire on inventory it never bought).
            return grid_stop_price(None, self._anchor_lows(anchors), stop_bps)
        lows = self._anchor_lows(anchors - {epoch})
        current_lowest = self._current_lowest()
        engaged = self._engaged_epoch == epoch or self._current_own_exposure()
        if not engaged:
            current_lowest = None
        return grid_stop_price(current_lowest, lows, stop_bps)

    def _anchor_epochs(self) -> set[int]:
        """Every ladder an open lot was bought on (an adopted lot: tagged on), and every ladder
        whose bid has fills in transit (D-114 as amended)."""
        anchors: set[int] = set()
        for lot in self.lots:
            if lot.qty_open > 0:
                anchors.add(self._lot_origin(lot))
        for order in self.orders.values():
            if order.owner.purpose != OrderPurpose.BID or order.owner.ladder_epoch is None:
                continue
            if self._unsettled_of(order) > 0:
                anchors.add(order.owner.ladder_epoch)
        return anchors

    def stop_preview(self, record: GridRecord) -> tuple[Decimal | None, Decimal | None]:
        """(the stop applying ``record`` would give, the reference price now): every ladder the
        grid holds lots on (or has fills in transit on) keeps anchoring them, with the new
        stop_loss_bps; the new ladder counts only if the price is at or above its lowest rung
        (it has no exposure of its own yet). For the supervisor's ``stop_check``.

        The reference price is read from the market NOW, not the tick's last one: a grid that
        is switched off does not tick, so its last price can be from before it was switched
        off, and a stop checked against it could miss that the market has fallen since. None
        when there is no live price (the caller must not read that as "would not fire")."""
        ref = self._reference(self._live_book(), self._live_ticker())
        lows = self._anchor_lows(self._anchor_epochs())
        new_lowest: Decimal | None = None
        meta = self.meta or self._read_meta()
        if meta is not None:
            config, _range = self._reload_config(record)
            fees = self.sup.fees
            ladder = build_ladder(
                config,
                meta,
                fees.venue_order_cap(self.venue),
                fees.maker_fee(self.venue, self.market_type),
            )
            if not ladder.stopped and ladder.rungs:
                new_lowest = ladder.rungs[0].price
        counted = (
            new_lowest if new_lowest is not None and ref is not None and ref >= new_lowest else None
        )
        return grid_stop_price(counted, lows, record.config.risk.stop_loss_bps), ref

    def _stop_step(self, stop_ref: Decimal | None, book: OrderBook | None) -> bool:
        """Check the stop loss; True when it fired now (the tick stops there)."""
        mode = self.mode
        if self.rt.stop_state == "exiting" and mode in (RunnerMode.OBSERVE, RunnerMode.ERROR):
            # Fired while disarmed (or in error): keep its bids and take-profits cancelled.
            for order in self._live_orders():
                if order.owner.purpose in (OrderPurpose.BID, OrderPurpose.TAKE_PROFIT):
                    self._cancel(order, CancelReason.STOP_LOSS)
            return False
        if self.rt.stop_state != "none":
            return False
        self._note_engagement(self._ref)
        stop = self.current_stop()
        if stop != self._persisting_stop_price:
            self._persisting_stop_price = stop
            self.rt = self.rt.replace(stop_price=stop)
            self._writer.submit("stop_price", lambda: self._persist_runtime({"stop_price": stop}))
        if mode not in (
            RunnerMode.ACTIVE,
            RunnerMode.REBALANCING,
            RunnerMode.ERROR,
            RunnerMode.OBSERVE,
        ):
            return False
        best_bid = book.bids[0].price if book is not None and book.bids else None
        if (
            not stop_triggered(
                stop, stop_ref, best_bid, self._recent_prints(), has_exposure=self.has_exposure()
            )
            or stop is None
        ):
            return False
        self._fire_stop(stop, stop_ref)
        return True

    def _fire_stop(self, stop: Decimal, ref: Decimal | None) -> None:
        mode = self.mode
        now = self.now
        self.rt = self.rt.replace(stop_state="exiting", stop_hit_at=now)
        self._stop_persisted = False
        self._stop_fired_ref = ref
        self._stop_sold = ZERO
        self._stop_proceeds = ZERO

        async def persist() -> None:
            await self._persist_runtime({"stop_state": "exiting", "stop_hit_at": now})
            self._stop_persisted = True
            self.request_tick()

        self._writer.submit("stop_loss", persist)
        ref_text = canon(ref) if ref is not None else "unknown"
        # Armed (and no kill, the lease held): sell now, from ERROR too (D-114). OBSERVE is
        # included for the moment an arm is activating the grids: set_mode refuses STOP_EXIT
        # whenever the engine cannot trade, so a disarmed OBSERVE stays and waits.
        exit_modes = {
            RunnerMode.ACTIVE,
            RunnerMode.REBALANCING,
            RunnerMode.ERROR,
            RunnerMode.OBSERVE,
        }
        armed_exit = mode in exit_modes and self.set_mode(
            exit_modes, RunnerMode.STOP_EXIT, reason="stop loss"
        )
        if armed_exit:
            self._log(
                "error",
                f"Grid {self.grid_id} stop loss fired: price {ref_text} at or below the stop "
                f"{canon(stop)}; selling the inventory.",
            )
            self._alert(
                "grid_stop_loss",
                "error",
                f"Grid {self.grid_id} {self.symbol}: stop loss fired",
                f"Grid {self.grid_id}: price {ref_text} is at or below the stop {canon(stop)}; "
                f"its bids and take-profits are cancelled and {canon(self.open_qty())} "
                f"{self.base} are being sold.",
            )
            return
        # The exit could not start: the engine is disarmed (OBSERVE, or ERROR while disarmed),
        # a kill switch runs, or this engine lost the lease. Cancel, record, and say exactly
        # what selling waits for (never promise a sale for a state that cannot reach it).
        if self.mode == RunnerMode.REBALANCING:
            self.set_mode({RunnerMode.REBALANCING}, RunnerMode.OBSERVE, reason="stop loss")
        for order in self._live_orders():
            if order.owner.purpose in (OrderPurpose.BID, OrderPurpose.TAKE_PROFIT):
                self._cancel(order, CancelReason.STOP_LOSS)
        engine = self.sup.engine
        if self.mode == RunnerMode.ERROR:
            where = "while the grid is in ERROR"
        elif not engine.is_armed():
            where = "while the engine is DISARMED"
        elif engine.kill_running():
            where = "while the kill switch is running"
        elif not engine.lease_held():
            where = "while this engine does not hold the trading lease"
        else:
            where = f"while the grid is not trading ({self.mode.value})"
        if not engine.is_armed() or engine.kill_running():
            waits = "the inventory is sold when you arm"
        elif not engine.lease_held():
            waits = "the inventory is sold once this engine holds the trading lease and is armed"
        else:
            waits = "the inventory is sold as soon as the grid can trade again"
        self._log(
            "error",
            f"Grid {self.grid_id} stop loss fired {where}: price {ref_text} at or below "
            f"{canon(stop)}; bids and take-profits cancelled; {waits}.",
        )
        # No mode tag here: the alert service prefixes every line with [PAPER] or [LIVE]
        # itself (a literal one doubled it, and would call a live stop PAPER).
        self._alert(
            "grid_stop_loss",
            "error",
            f"Grid {self.grid_id} {self.symbol}: stop loss fired",
            f"Grid {self.grid_id}: price {ref_text} is at or below the stop {canon(stop)} "
            f"{where}. Its bids and take-profits were cancelled; {canon(self.open_qty())} "
            f"{self.base} are held with no orders; {waits}.",
        )

    # --- the stop exit ---------------------------------------------------------------------

    def _exit_step(self, book: OrderBook | None) -> None:
        """One step of the stop exit (§9.8): cancel everything, wait for it, then sell the
        whole inventory with reduce-only IOCs at most 30 bps below the best bid."""
        exits = [OrderPurpose.BID, OrderPurpose.TAKE_PROFIT]
        live = [o for o in self._live_orders() if o.owner.purpose in exits]
        for order in live:  # 1
            self._cancel(order, CancelReason.STOP_LOSS)
        if live:  # 2
            return
        if self.has_unsettled():  # 3
            return
        if self._live_orders(OrderPurpose.STOP_EXIT) or any(
            a.kind == "stop_exit" for a in self.actions.values()
        ):  # 4
            return
        if not self._stop_persisted:
            return  # the decision is stored before the first sale (intent before action)
        if self._stop_retry_after is not None and self.now < self._stop_retry_after:
            return
        meta = self.meta
        qty = self.open_qty()  # 5
        if qty == 0:
            self._finish_stop(dust=ZERO)
            return
        if meta is None or book is None or not book.bids:  # 6
            if not self._stop_waiting_alerted:
                self._stop_waiting_alerted = True
                self._alert(
                    "grid_stop_loss",
                    "warning",
                    f"Grid {self.grid_id}: stop exit waiting",
                    f"Grid {self.grid_id}: the stop exit is waiting for a live order book.",
                )
            return
        if not self.market_ready:
            return
        best_bid = book.bids[0].price  # 7
        with grid_context():
            f = ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS / BPS
            m = ONE - f
            raw = best_bid * m
        limit = round_computed_price_to_tick(
            snap(raw), meta.tick_size, RoundingMode.DOWN, max_sig_figs=meta.max_price_sig_figs
        )
        size = round_computed_size_to_lot(qty, meta.lot_size)
        if (
            size == 0
            or limit <= 0
            or size < meta.min_size
            or computed_notional(limit, size) < meta.min_notional
        ):
            self._finish_stop(dust=qty)
            return
        owner = OrderOwner(
            grid_id=self.grid_id,
            purpose=OrderPurpose.STOP_EXIT,
            ladder_epoch=self.rt.ladder_epoch,
            rung_index=None,
        )
        intent = PlaceIntent(
            venue=self.venue,
            account=self.account,
            symbol=self.symbol,
            side=Side.SELL,
            price=limit,
            size=size,
            time_in_force=TimeInForce.IOC,
            post_only=False,
            reduce_only=self.market_type == MarketType.PERP,
            owner=owner,
            priority=Priority.URGENT,
        )
        self._place("stop_exit", None, intent)  # 8

    def _finish_stop(self, *, dust: Decimal) -> None:
        """The stop exit is done: one transaction stores stop_state=hit, switched off and
        status stop_loss_hit; then STOP_EXIT -> STOPPED."""
        if self._finishing_stop:
            return
        self._finishing_stop = True  # one finish only
        sold, proceeds, fired_ref = self._stop_sold, self._stop_proceeds, self._stop_fired_ref

        async def finish() -> None:
            now = self.now
            with contextlib.suppress(grid_store.GridNotFound, LookupError):
                await grid_store.finish_stop_loss(self.sup.sessionmaker, self.grid_id, now)
            self.rt = self.rt.replace(stop_state="hit")
            self.record = dataclasses.replace(
                self.record, enabled=False, status=GridStatus.STOP_LOSS_HIT
            )
            self._stored_status = GridStatus.STOP_LOSS_HIT
            self._finishing_stop = False
            self._error_exit_after, self._error_exit_streak = None, 0
            if not self.set_mode(
                {RunnerMode.STOP_EXIT}, RunnerMode.STOPPED, reason="stop exit done"
            ):
                # A kill or a disarm moved it to OBSERVE meanwhile: it is switched off now, so
                # it goes through STOPPING (nothing may stay live) to STOPPED.
                self.set_mode(
                    ANY_MODE - {RunnerMode.STOPPED, RunnerMode.STOPPING},
                    RunnerMode.STOPPING,
                    reason="stop exit done",
                )
            if sold > 0:
                with grid_context():
                    vwap = proceeds / sold
                    slip = ((fired_ref - vwap) / fired_ref) * BPS if fired_ref is not None else None
                tick_dp = step_decimals(self.meta.tick_size) if self.meta else 8
                slip_text = canon(q(slip, 2, CEILING)) if slip is not None else "unknown"
                ref_text = canon(fired_ref) if fired_ref is not None else "unknown"
                message = (
                    f"Grid {self.grid_id} stop loss done: sold {canon(sold)} {self.base} at "
                    f"{canon(q(vwap, tick_dp, HALF_EVEN))} on average, {slip_text} bps "
                    f"below the reference {ref_text} when it fired (the engine assumes 30)"
                )
            else:
                message = f"Grid {self.grid_id} stop loss done: nothing was left to sell"
            self._log("error", message)
            self._alert(
                "grid_stop_loss",
                "error",
                f"Grid {self.grid_id} {self.symbol}: stop loss done",
                message,
            )
            if dust > 0:
                self._alert(
                    "grid_dust",
                    "warning",
                    f"Grid {self.grid_id}: dust left after the stop loss",
                    f"Grid {self.grid_id}: {canon(dust)} {self.base} is left after the stop "
                    "loss, below the venue minimum; it is not sold.",
                )
            self.sup.counters_changed()

        self._writer.submit("finish_stop_loss", finish)

    # --- dynamic moves ---------------------------------------------------------------------

    def _current_range(self) -> tuple[Decimal, Decimal] | None:
        ladder = self.ladder
        if ladder is None or ladder.range_lo is None or ladder.range_hi is None:
            return None
        return ladder.range_lo, ladder.range_hi

    def _track_outside(self, ref: Decimal) -> None:
        """``rebalance_on_exit``: ``outside_since`` follows every price the runner sees, in
        every mode (set when the price leaves the range, cleared when it returns, §9.9).
        Followed only while ACTIVE, a return seen while disarmed or in ERROR was missed, so the
        grace counted from an old exit and the range moved almost at once after re-arming."""
        config = self.record.config
        dynamic = config.dynamic
        if (
            config.grid_type != "dynamic"
            or dynamic is None
            or dynamic.mode != "rebalance_on_exit"
            or self.read_only
        ):
            return
        bounds = self._current_range()
        if bounds is None:
            return
        since = dyn.outside_since_after(
            ref=ref, lo=bounds[0], hi=bounds[1], now=self.now, outside_since=self.rt.outside_since
        )
        self._set_outside_since(since)

    def _set_outside_since(self, since: datetime | None) -> None:
        if since == self.rt.outside_since:
            return
        self.rt = self.rt.replace(outside_since=since)
        self._writer.submit(
            "outside_since", lambda: self._persist_runtime({"outside_since": since})
        )

    def _maybe_start_move(self, ref: Decimal) -> bool:
        config = self.record.config
        dynamic = config.dynamic
        if config.grid_type != "dynamic" or dynamic is None or self.rt.stop_state != "none":
            return False
        bounds = self._current_range()
        if bounds is None:
            return False
        decision = self._rebalance_decision(ref, bounds)
        changes: dict[str, Any] = {}
        if decision.outside_since != self.rt.outside_since:
            changes["outside_since"] = decision.outside_since
        if decision.last_schedule_at != self.rt.last_schedule_at:
            changes["last_schedule_at"] = decision.last_schedule_at
        if changes:
            self.rt = self.rt.replace(**changes)
            self._writer.submit("dynamic", lambda: self._persist_runtime(changes))
        if decision.blocked == "daily_cap":
            today = self.now.date().isoformat()
            if self._cap_logged_day != today:
                self._cap_logged_day = today
                self._log(
                    "warning",
                    f"Grid {self.grid_id} reached its {dynamic.max_rebalances_per_day} range "
                    "moves for today; it waits for tomorrow (UTC).",
                )
        if not decision.due:
            return False
        self._move_requested = True
        self._move_task = self._spawn(self._run_move())
        return True

    def _rebalance_decision(
        self, ref: Decimal, bounds: tuple[Decimal, Decimal]
    ) -> dyn.RebalanceDecision:
        dynamic = self.record.config.dynamic
        if dynamic is None:
            raise ValueError("not a dynamic grid")
        today = self.now.date().isoformat()
        count = self.rt.rebalances_today if self.rt.rebalance_day == today else 0
        return dyn.rebalance_due(
            dynamic,
            ref=ref,
            lo=bounds[0],
            hi=bounds[1],
            now=self.now,
            outside_since=self.rt.outside_since,
            last_schedule_at=self.rt.last_schedule_at,
            last_rebalance_at=self.rt.last_rebalance_at,
            rebalances_today=count,
        )

    async def _run_move(self) -> None:
        try:
            async with self._lock:
                self._move_requested = False
                if self.mode != RunnerMode.ACTIVE or not self.set_mode(
                    {RunnerMode.ACTIVE}, RunnerMode.REBALANCING, reason="range move"
                ):
                    return
                await self._rebalance_locked("move", None)
        except Exception as exc:
            logger.exception("Grid %d: the range move failed", self.grid_id)
            self._enter_error(f"The range move failed ({type(exc).__name__}).")
        finally:
            self._move_requested = False
            self.request_tick()

    async def _run_rebalance(self, kind: Literal["move", "reload"], record: GridRecord) -> None:
        applied = False
        try:
            async with self._lock:
                if self.mode != RunnerMode.REBALANCING:
                    return
                epoch_before = self.rt.ladder_epoch
                await self._rebalance_locked(kind, record)
                applied = self.rt.ladder_epoch != epoch_before
        except Exception as exc:
            logger.exception("Grid %d: the reload failed", self.grid_id)
            if self.mode == RunnerMode.REBALANCING:
                await self._reload_failed(f"an internal error ({type(exc).__name__})")
            else:
                self._enter_error(f"Applying the new settings failed ({type(exc).__name__}).")
        finally:
            if applied:
                self._reload_newer_pending()
            self.request_tick()

    def _reload_newer_pending(self) -> None:
        """A reload has just been applied, and settings saved meanwhile are newer (a save that
        found the runner REBALANCING, Phase 4 review round 2): apply them now, never drop them.
        Only after a reload that was applied: a failed one waits for the operator (no loop)."""
        pending = self.pending_record
        if pending is None or pending.revision <= self.record.revision:
            return
        started_from = self.mode
        if self.set_mode(
            {RunnerMode.ACTIVE, RunnerMode.OBSERVE, RunnerMode.ERROR},
            RunnerMode.REBALANCING,
            reason="newer settings saved during a reload",
        ):
            self._reload_from, self._reload_source = started_from, "save"
            self._meta_failed = None
            self._rebalance_task = self._spawn(self._run_rebalance("reload", pending))

    async def reload_locked(self, record: GridRecord) -> None:
        """Apply newly saved settings (§9.10). The caller holds this runner's lock
        (``GridSupervisor.reload_guard``)."""
        if self.mode in (RunnerMode.STOP_EXIT, RunnerMode.STOPPING):
            raise GridBusy(self.busy_reason())
        if self.mode == RunnerMode.STOPPED or not record.enabled or not self.record.enabled:
            # Not running: the new settings apply when the grid is switched on. The record's
            # switch is NOT copied: a switch-off whose write has not landed yet (the database
            # still says ON) must not be switched back on by a save (the supervisor owns it).
            self.pending_record = record if record.revision != self.record.revision else None
            return
        started_from = self.mode
        if not self.set_mode(
            {RunnerMode.ACTIVE, RunnerMode.OBSERVE, RunnerMode.ERROR},
            RunnerMode.REBALANCING,
            reason="new settings",
        ):
            self.pending_record = record
            return
        self._reload_from, self._reload_source = started_from, "save"
        self._meta_failed = None  # an operator save tries the market's current rules again
        await self._rebalance_locked("reload", record)

    def busy_reason(self) -> str:
        what = "finishing its stop loss" if self.mode == RunnerMode.STOP_EXIT else "switching off"
        return f"Grid {self.grid_id} is {what}; save again once it has finished."

    async def _wait_for(self, predicate: Callable[[], bool], timeout_s: float) -> bool | None:
        """Wait (on the scheduler) until ``predicate()``; False on timeout; None when the move
        was interrupted (the mode left REBALANCING: the stop fired, a disarm, a kill)."""
        deadline = self.now + timedelta(seconds=timeout_s)
        while True:
            if self.mode != RunnerMode.REBALANCING or self._stopped:
                return None
            if predicate():
                return True
            if self.now >= deadline:
                return False
            await sleep_until(self.scheduler, self.now + timedelta(seconds=self.cfg.wait_poll_s))

    def _bids_gone(self, reason: CancelReason) -> bool:
        for order in self._live_orders(OrderPurpose.BID):
            self._cancel(order, reason)
        bid_actions = any(a.kind == "bid" for a in self.actions.values())
        return not self._live_orders(OrderPurpose.BID) and not bid_actions

    async def _rebalance_locked(
        self, kind: Literal["move", "reload"], record: GridRecord | None
    ) -> None:
        """A range move or a reload (§9.9, §9.10), holding the runner's lock."""
        reason = CancelReason.MOVE if kind == "move" else CancelReason.RELOAD
        if record is not None:
            pending = self.pending_record
            # Never replace (or clear) settings saved after the ones this reload applies: a
            # market-rules reload of the current settings would otherwise drop a save that
            # arrived while it was starting (Phase 4 review, round 2).
            if pending is None or pending.revision <= record.revision:
                self.pending_record = record if record.revision != self.record.revision else None
        # 1. cancel every live bid; wait until none is live and none is on its way
        done = await self._wait_for(
            lambda: self._bids_gone(reason), self.cfg.rebalance_cancel_timeout_s
        )
        if done is None:
            return
        if not done:
            if kind == "reload":
                await self._reload_failed("its bids could not be cancelled")
            else:
                self._enter_error("The range move could not cancel its bids.")
            return
        # 2. the fill barrier
        done = await self._wait_for(
            lambda: not self.has_unsettled(), self.cfg.fill_barrier_timeout_s
        )
        if done is None:
            return
        if not done:
            await self._move_failed(kind, "fills still in transit", count_cooldown=False)
            return
        meta = self._read_meta()
        if meta is None:
            await self._move_failed(
                kind, self._meta_error or "no market rules", count_cooldown=True
            )
            return
        # 3. the new ladder
        target = record or self.record
        if kind == "move":
            ref = self._ref
            bounds = self._current_range()
            if ref is None or bounds is None:
                await self._move_failed(kind, "no price to centre on", count_cooldown=True)
                return
            new_lo, new_hi = dyn.recentre(ref, bounds[0], bounds[1], meta)
            try:
                data = target.config.model_dump(mode="json")
                data["range"] = {
                    "min_price": decimal_to_plain_str(new_lo),
                    "max_price": decimal_to_plain_str(new_hi),
                }
                new_config = GridConfig.model_validate(data)
            except Exception as exc:
                await self._move_failed(
                    kind, f"the new range is not valid ({exc})", count_cooldown=True
                )
                return
            new_range: tuple[Decimal, Decimal] | None = (new_lo, new_hi)
        else:
            new_config, new_range = self._reload_config(target)
        fees = self.sup.fees
        try:
            ladder = build_ladder(
                new_config,
                meta,
                fees.venue_order_cap(self.venue),
                fees.maker_fee(self.venue, self.market_type),
            )
        except Exception as exc:
            await self._move_failed(
                kind, f"the ladder could not be built ({type(exc).__name__})", count_cooldown=True
            )
            return
        errors = [issue for issue in ladder.issues if issue.severity == "error"]
        if ladder.stopped or not ladder.rungs or errors:
            first = errors[0].message if errors else "the ladder has no rungs"
            await self._move_failed(kind, first, count_cooldown=True, fit_issue=True)
            return
        if self.mode != RunnerMode.REBALANCING:
            return

        # 4. one transaction: the new epoch, carry-over rows, re-tagged lots; then 5 (log,
        # alert, back to ACTIVE by compare-and-set: nothing overwrites a STOP_EXIT), inside the
        # same writer job so the mode changes the moment the epoch is stored.
        async def commit_and_finish() -> None:
            await self._commit_epoch(kind, target, ladder, meta, new_range)
            if kind == "move":
                lo, hi = new_range or (ZERO, ZERO)
                message = (
                    f"Grid {self.grid_id} moved its range to {canon(lo)}–{canon(hi)} "
                    f"(rebalance {self.rt.rebalance_count})"
                )
                self._log("info", message)
                self._alert(
                    "grid_moved", "info", f"Grid {self.grid_id} {self.symbol} moved", message
                )
                self._finish_rebalance(armed_mode=RunnerMode.ACTIVE)
            else:
                self._log(
                    "info",
                    f"Grid {self.grid_id} reloaded its settings (revision {target.revision})",
                )
                self._finish_rebalance(armed_mode=None)

        await self._writer.submit("new_epoch", commit_and_finish)

    async def _move_failed(
        self,
        kind: Literal["move", "reload"],
        why: str,
        *,
        count_cooldown: bool,
        fit_issue: bool = False,
    ) -> None:
        """A move or a reload could not be done. A move goes back to ACTIVE (moves start only
        from ACTIVE; §9.9 steps 2 and 3). A reload never does: see ``_reload_failed``."""
        if kind == "reload":
            await self._reload_failed(why, fit_issue=fit_issue)
            return
        values: dict[str, Any] = {"last_move_error": why}
        if count_cooldown:
            values["last_rebalance_at"] = self.now
        self.rt = self.rt.replace(**values)

        async def persist_and_finish() -> None:
            await self._persist_runtime(values)
            self._log("warning", f"Grid {self.grid_id}: range move not done: {why}")
            self._finish_rebalance(armed_mode=RunnerMode.ACTIVE)

        await self._writer.submit("move_error", persist_and_finish)

    async def _reload_failed(self, why: str, *, fit_issue: bool = False) -> None:
        """A reload could not be applied (fills still in transit, no market rules, a ladder that
        cannot be built or has error issues, bids that would not cancel). Fail closed: the grid
        goes to ERROR with the reason, never back to ACTIVE on settings no arm check has passed;
        from ERROR it stays ERROR, keeping its first error. The rules it failed with are not
        retried by the tick (no reload loop). ``last_rebalance_at`` is not touched: a reload is
        not a range move and must not delay the next one."""
        values: dict[str, Any] = {"last_move_error": why}
        self.rt = self.rt.replace(**values)
        meta = self._read_meta()
        if meta is not None:
            self._meta_failed = self._meta_fingerprint(meta)
        if self._reload_source == "rules":
            failure = (
                f"{self.symbol}'s market rules changed and the saved settings no longer fit: {why}"
                if fit_issue
                else f"{self.symbol}'s market rules changed and reloading the grid failed: {why}"
            )
        else:
            failure = f"Applying the new settings failed: {why}"
        started_from = self._reload_from

        async def persist_and_fail() -> None:
            await self._persist_runtime(values)
            self._log("warning", f"Grid {self.grid_id}: reload not done: {why}")
            self._fail_reload_mode(failure, started_from)

        await self._writer.submit("reload_error", persist_and_fail)

    def _fail_reload_mode(self, failure: str, started_from: RunnerMode | None) -> None:
        if self.mode != RunnerMode.REBALANCING:
            return  # the stop fired, a disarm or a kill moved it meanwhile: that mode stands
        self._reload_from = None
        if started_from != RunnerMode.ERROR:
            self._enter_error(failure)
            return
        # Back to ERROR, keeping the error the grid was in (one failure note, never stacked).
        base = self._error_base if self._error_base is not None else (self.rt.error or "")
        if not self.set_mode({RunnerMode.REBALANCING}, RunnerMode.ERROR, reason=failure):
            return
        message = f"{base} {failure}".strip()
        self._error_base = base
        self.rt = self.rt.replace(error=message)
        self._writer.submit("error", lambda: self._persist_runtime({"error": message}))
        for order in self._live_orders(OrderPurpose.BID):
            self._cancel(order, CancelReason.ERROR, failure)
        self._alert(
            "grid_error",
            "error",
            f"Grid {self.grid_id} {self.symbol}: new settings not applied",
            message,
            key=f"grid_error:{self.grid_id}",
        )
        self._log("error", f"Grid {self.grid_id} stays in ERROR: {failure}")

    def _reload_config(
        self, target: GridRecord
    ) -> tuple[GridConfig, tuple[Decimal, Decimal] | None]:
        """The config a reload builds its ladder from, and the range it keeps (None: the saved
        range applies). A dynamic grid keeps the range it has moved to unless the saved range
        itself changed (a take-profit edit, or a market-rules reload, must not snap a trailed
        ladder back to the saved range: §9.10 as amended)."""
        config = target.config
        rt = self.rt
        if (
            config.grid_type != "dynamic"
            or self.record.config.grid_type != "dynamic"
            or rt.range_min is None
            or rt.range_max is None
            or config.range != self.record.config.range
            # The settings the moved range was traded with are not known (saved while the
            # engine was down): whether the saved range changed cannot be told, so the saved
            # settings apply as they are (the editor shows them; the stop check asked first).
            or self._ladder_unknown is not None
        ):
            return config, None
        data = config.model_dump(mode="json")
        data["range"] = {
            "min_price": decimal_to_plain_str(rt.range_min),
            "max_price": decimal_to_plain_str(rt.range_max),
        }
        try:
            return GridConfig.model_validate(data), (rt.range_min, rt.range_max)
        except Exception as exc:
            logger.warning(
                "Grid %d: the moved range %s-%s does not fit the new settings (%s); the saved "
                "range applies",
                self.grid_id,
                rt.range_min,
                rt.range_max,
                type(exc).__name__,
            )
            return config, None

    def _finish_rebalance(self, *, armed_mode: RunnerMode | None) -> None:
        """REBALANCING -> ACTIVE (armed) or OBSERVE. A reload re-runs the activation (the arm
        check decides ACTIVE or ERROR); a market-rules reload that started in ERROR goes back
        to ERROR (only the operator takes a grid out of ERROR)."""
        if self.mode != RunnerMode.REBALANCING:
            return
        started_from, source = self._reload_from, self._reload_source
        self._reload_from = None
        if armed_mode is None and started_from == RunnerMode.ERROR and source == "rules":
            self.set_mode({RunnerMode.REBALANCING}, RunnerMode.ERROR, reason="rules reloaded")
            return
        if not self._can_trade():
            self.set_mode({RunnerMode.REBALANCING}, RunnerMode.OBSERVE, reason="disarmed")
            return
        if armed_mode == RunnerMode.ACTIVE:
            self.set_mode({RunnerMode.REBALANCING}, RunnerMode.ACTIVE, reason="moved")
            return
        check = self.sup.arm_check(self.grid_id)
        if check.ok:
            if self.set_mode({RunnerMode.REBALANCING}, RunnerMode.ACTIVE, reason="reloaded"):
                self._clear_error()
        else:
            reasons = [*check.reasons, *(issue.message for issue in check.issues)]
            self._enter_error("; ".join(reasons) or "The arm check failed.")

    async def _commit_epoch(
        self,
        kind: Literal["move", "reload"],
        target: GridRecord,
        ladder: Ladder,
        meta: MarketMeta,
        new_range: tuple[Decimal, Decimal] | None,
    ) -> None:
        """§9.9 step 4, computed from memory as it is now (inside the writer, so no fill is
        applied in between) and stored in one transaction; memory follows the commit."""
        now = self.now
        old_epoch = self.rt.ladder_epoch
        new_epoch = old_epoch + 1
        states = self._rung_states()
        carry: dict[RungKey, RungFlags] = {}
        dropped: list[RungKey] = []
        for key, state in states.items():
            if key[0] == new_epoch:
                continue
            flags = state.flags
            if state.held > 0 and state.spec is not None:
                carry[key] = (flags or RungFlags(epoch=key[0], index=key[1])).replace(
                    price=state.spec.price,
                    tp_price=state.spec.tp_price,
                    size=state.spec.size,
                    carry_over=True,
                )
            elif flags is not None:
                dropped.append(key)
        for key, flags in self.flags.items():
            if (
                key not in carry
                and key not in dropped
                and key[0] != new_epoch
                and flags.carry_over
                and not any(lot.rung_key == key for lot in self.lots)
            ):
                dropped.append(key)
        # Dust carry-over rungs (nothing placeable, no live order, settled) give their lots to
        # the new ladder's nearest rung; their take-profit then obeys the lot floor (D-136).
        # That rung of the new ladder now holds inventory: its spec is stored with it.
        retagged: list[RetaggedLot] = []
        spec_rows: dict[RungKey, RungFlags] = {}
        new_lots = list(self.lots)
        for key, flags in list(carry.items()):
            state = states[key]
            if state.live or state.phase == RungPhase.SETTLING or flags.tp_price is None:
                continue
            if placeable(state.held, flags.tp_price, meta):
                continue
            target_rung = min(
                ladder.rungs,
                key=lambda r: (abs(r.price - flags.price), r.index),  # type: ignore[operator]
            )
            for i, lot in enumerate(new_lots):
                if lot.rung_key == key:
                    retagged.append(RetaggedLot(lot.id, new_epoch, target_rung.index))
                    new_lots[i] = dataclasses.replace(
                        lot, ladder_epoch=new_epoch, rung_index=target_rung.index
                    )
            spec_rows[(new_epoch, target_rung.index)] = RungFlags(
                epoch=new_epoch,
                index=target_rung.index,
                price=target_rung.price,
                tp_price=target_rung.tp_price,
                size=target_rung.size,
            )
            del carry[key]
            dropped.append(key)
        today = now.date().isoformat()
        values: dict[str, Any] = {"ladder_epoch": new_epoch, "outside_since": None}
        if kind == "move":
            if new_range is None:
                raise ValueError("a range move needs its new range")
            count = self.rt.rebalances_today if self.rt.rebalance_day == today else 0
            values.update(
                range_min=new_range[0],
                range_max=new_range[1],
                rebalance_count=self.rt.rebalance_count + 1,
                rebalances_today=count + 1,
                rebalance_day=today,
                last_rebalance_at=now,
                last_move_error=None,
            )
        else:
            values.update(config_revision=target.revision)
            if new_range is None:
                values.update(range_min=None, range_max=None)  # the saved range applies
        epoch_info = EpochInfo(
            epoch=new_epoch,
            config_revision=target.revision,
            range_min=ladder.range_lo,
            range_max=ladder.range_hi,
            lowest_rung_price=ladder.rungs[0].price,
            created_at=now,
        )
        await self.sup.store.commit_epoch(
            self.grid_id,
            runtime_values=values,
            epoch=epoch_info,
            carry_rows=[*carry.values(), *spec_rows.values()],
            retagged=retagged,
            dropped_rungs=dropped,
            now=now,
        )
        # Committed: memory follows (only the values this job wrote).
        self.rt = self.rt.replace(**values, updated_at=now)
        runtime = self.rt
        self.epochs[new_epoch] = epoch_info
        for key in dropped:
            self.flags.pop(key, None)
        self.flags.update(carry)
        self.flags.update(spec_rows)
        self.lots = new_lots
        if kind == "reload":
            # The new SETTINGS, never a stale switch: whether the grid is on is the
            # supervisor's (a switch-off that landed during the reload must stand; a record
            # read while the grid was off must not switch it off again).
            self.record = dataclasses.replace(
                target, enabled=self.record.enabled, status=self.record.status
            )
            # Settings saved after the ones just applied stay pending (they are applied next).
            pending = self.pending_record
            if pending is not None and pending.revision <= target.revision:
                self.pending_record = None
        self.ladder = ladder
        self._ladder_unknown = None  # the new epoch's ladder is exactly this one
        self._ladder_warned = None
        self._ladder_meta = self._meta_fingerprint(meta)
        self._meta_failed = None
        fees = self.sup.fees
        self._ladder_key = (
            runtime.config_revision,
            new_epoch,
            runtime.range_min,
            runtime.range_max,
            fees.venue_order_cap(self.venue),
            fees.maker_fee(self.venue, self.market_type),
        )
        self._outside_plan_since.clear()
        self._changed()

    def _start_reload_for_meta(self) -> bool:
        """The market's rules changed (tick, lot, minimums): reload with the same settings."""
        if self.mode not in (RunnerMode.ACTIVE, RunnerMode.OBSERVE, RunnerMode.ERROR):
            return False
        if self._move_requested or self._lock.locked():
            return False
        started_from = self.mode
        if self.set_mode(
            {RunnerMode.ACTIVE, RunnerMode.OBSERVE, RunnerMode.ERROR},
            RunnerMode.REBALANCING,
            reason="market rules changed",
        ):
            self._reload_from, self._reload_source = started_from, "rules"
            self._log("warning", f"Grid {self.grid_id}: {self.symbol}'s market rules changed")
            self._rebalance_task = self._spawn(self._run_rebalance("reload", self.record))
            return True
        return False

    # --- plan and act ----------------------------------------------------------------------

    def _plan_and_act(self, meta: MarketMeta, book: OrderBook, ref: Decimal) -> None:
        ladder = self.ladder
        if ladder is None:
            return
        now = self.now
        epoch = self.rt.ladder_epoch
        states = self._rung_states()
        busy = {a.rung for a in self.actions.values() if a.rung is not None}
        prints = self._prints_since(book)
        ask = best_opposite_estimate(Side.BUY, book, prints)
        bid_estimate = best_opposite_estimate(Side.SELL, book, prints)
        paused = self.sup.blocking_mismatch(self.grid_id)
        park_bps = self._park_bps()
        maker_fee = self.sup.fees.maker_fee(self.venue, self.market_type)
        cushion = self.record.config.risk.post_only_cushion_bps
        take_profit_bps = self.record.config.take_profit_bps

        def exit_price(state: _RungState) -> Decimal | None:
            spec = state.spec
            if spec is None or maker_fee is None:
                return None
            floor = lot_floor(
                self._lots_of(state.key), spec.price, take_profit_bps, maker_fee, meta
            )
            return tp_order_price(spec.tp_price, floor, bid_estimate, cushion, meta)

        with grid_context():
            unpark_below = ref * (ONE + park_bps / BPS)
        holding = [s for s in states.values() if s.phase == RungPhase.HOLDING]
        parked = [s for s in states.values() if s.phase == RungPhase.PARKED]
        parked_due: list[_RungState] = []
        for state in parked:
            price = exit_price(state)
            if price is not None and (park_bps == 0 or price < unpark_below):
                parked_due.append(state)

        # --- the plan (§9.5)
        # Exit slots, each counted ONCE (D-139): every live non-bid order, plus every rung with
        # no live non-bid order that has a take-profit or unpark in flight, is HOLDING, is
        # PARKED and due, or is SETTLING without any order. A take-profit waiting at the rate
        # gate is both HOLDING and in flight: one slot (two dropped a valid bid and could park
        # an exit for nothing).
        live_non_bid = [o for o in self._live_orders() if o.owner.purpose != OrderPurpose.BID]
        exiting_keys = {self._rung_of(o) for o in live_non_bid}
        exit_action_keys = {
            a.rung for a in self.actions.values() if a.kind in ("take_profit", "unpark")
        }
        due_keys = {s.key for s in parked_due}
        slot_views = [
            ExitSlotView(
                has_live_exit=key in exiting_keys,
                exit_action=key in exit_action_keys,
                holding=state is not None and state.phase == RungPhase.HOLDING,
                parked_due=key in due_keys,
                settling_without_order=state is not None
                and state.phase == RungPhase.SETTLING
                and not state.live,
            )
            for key, state in (
                (key, states.get(key))
                for key in set(states) | {k for k in exit_action_keys if k is not None}
            )
        ]
        slots_taken = exit_slots(len(live_non_bid), slot_views)
        # A rung of an older ladder (carry-over) that still holds inventory, or has its exit on
        # its way or fills in transit, OCCUPIES its price: the new ladder's rung at exactly
        # that price does not bid again, or a save that changed nothing there (a take-profit
        # edit, one bin added at the far edge) would buy a second rung's worth at that level.
        # It bids again once the carry-over has sold (Phase 4 review, round 2).
        occupied_prices = {
            state.spec.price
            for state in states.values()
            if state.key[0] != epoch
            and state.spec is not None
            and (
                state.held > 0
                or state.phase == RungPhase.SETTLING
                or bool(state.live)
                or state.key in exit_action_keys
            )
        }
        views: dict[int, RungView] = {}
        for rung in ladder.rungs:
            key = (epoch, rung.index)
            state = states.get(key)
            phase = state.phase if state is not None else RungPhase.IDLE
            live_bids = state.live_of(OrderPurpose.BID) if state is not None else []
            bid_action = any(a.kind == "bid" and a.rung == key for a in self.actions.values())
            remaining_notional: Decimal | None = None
            if live_bids:
                # A live bid adds only what it can still buy: its filled part is already in
                # held_cost (lots, or unsettled cost), as in risk check 14 (D-139). "Filled" is
                # the larger of what the venue reported and what the grid applied (a fill can
                # be applied before the order update that reports it arrives): with that, held
                # cost plus this term is exactly the bid's full notional, never more.
                with grid_context():
                    remaining = ZERO
                    for order in live_bids:
                        price = order.price if order.price is not None else rung.price
                        done = max(order.filled_size, self.applied.get(order.row_id, ZERO))
                        left = order.size - done if order.size > done else ZERO
                        piece = price * left
                        remaining = remaining + piece
                remaining_notional = remaining
            views[rung.index] = RungView(
                index=rung.index,
                eligible=phase in (RungPhase.IDLE, RungPhase.DUST)
                and key not in busy
                and rung.price not in occupied_prices,
                has_live_bid=bool(live_bids) or bid_action,
                bid_remaining_notional=remaining_notional,
            )
        with grid_context():
            plan_held = self.held_cost() + self.unsettled_buy_cost()
        plan = plan_bids(
            PlanInputs(
                ladder=ladder,
                ask=ask,
                ref=ref,
                rungs=views,
                slots_taken=slots_taken,
                held_cost=plan_held,
            )
        )
        wanted = frozenset() if paused is not None else plan.rungs
        self._last_plan = plan
        self._plan_rungs = wanted

        # Slots: live orders of the grid (pending and cancel-requested included) + places in
        # flight whose order row does not exist yet (once it exists, the live row is the slot:
        # counting the action too took one slot twice). The grid never asks for more than its
        # cap.
        cap = ladder.rest_cap
        live_now = self._live_orders()
        live_rows = {o.row_id for o in live_now}
        place_actions = [
            a
            for a in self.actions.values()
            if a.kind in ("bid", "take_profit", "unpark", "stop_exit")
            and not (a.row_id is not None and a.row_id in live_rows)
        ]
        used = len(live_now) + len(place_actions)

        def slot_free() -> bool:
            return cap is None or used < cap

        # --- 12.1 drops
        live_bids_now: set[RungKey] = set()
        for order in self._live_orders(OrderPurpose.BID):
            key = self._rung_of(order)
            if key is None or key[0] != epoch:
                continue
            live_bids_now.add(key)
            if key[1] in wanted:
                self._outside_plan_since.pop(key, None)
                continue
            if order.cancel_wanted or key in busy:
                continue
            why = plan.reasons.get(key[1])
            if paused is None and why == "position_cap":
                self._cancel(order, CancelReason.DROP, "the position cap")
                continue
            since = self._outside_plan_since.setdefault(key, now)
            if now - since >= timedelta(seconds=self.cfg.keep_grace_s):
                detail = (
                    "paused by a reconciliation mismatch"
                    if paused is not None
                    else f"out of the plan ({why or 'not planned'})"
                )
                self._cancel(order, CancelReason.DROP, detail)
        for key in list(self._outside_plan_since):
            if key not in live_bids_now:
                del self._outside_plan_since[key]

        # --- 12.2 take-profits, lowest price first
        if maker_fee is None and (holding or parked):
            self._enter_error(
                "The maker fee is unknown, so the take-profit floor cannot be computed."
            )
            return
        priced = [
            (exit_price(s), s) for s in holding if s.key not in busy and not self._in_backoff(s.key)
        ]
        priced = [(p, s) for p, s in priced if p is not None]
        priced.sort(key=lambda item: (item[0], item[1].key))
        for price, state in priced:
            if not slot_free():
                break
            self._place_take_profit(state, price, kind="take_profit")
            used += 1

        # --- 12.3 unpark, nearest first
        unparks = [(exit_price(s), s) for s in parked_due if s.key not in busy]
        unparks = [(p, s) for p, s in unparks if p is not None]
        unparks.sort(key=lambda item: (item[0], item[1].key))
        for price, state in unparks:
            if not slot_free():
                break
            if self._in_backoff(state.key):
                continue
            self._place_take_profit(state, price, kind="unpark")
            used += 1

        # --- 12.4 bids, highest index first
        # The exposure risk check 14 will see, kept as bids are placed: what the grid holds,
        # what it bought with fills in transit, what every LIVE bid can still buy (a bid the
        # position cap displaced included: its cancel was asked for just above, but it rests
        # until the venue confirms), the bid actions on their way, and the bids placed now. A
        # bid that would take it above the position cap waits for the next tick (no backoff):
        # placing it now made check 14 refuse it, and with a permissive check the cap was
        # briefly exceeded (Phase 4 review, round 2).
        cap_usd = position_cap(ladder.config)
        exposure = self._bid_exposure(ladder, epoch)
        left_without_slot = False
        for index in sorted(wanted, reverse=True):
            key = (epoch, index)
            state = states.get(key)
            if state is not None and (state.live_of(OrderPurpose.BID) or state.live):
                continue
            if key in busy or self._in_backoff(key):
                continue
            phase = state.phase if state is not None else RungPhase.IDLE
            if phase not in (RungPhase.IDLE, RungPhase.DUST):
                continue
            if not slot_free():
                left_without_slot = True
                break
            notional = ladder.rungs[index].notional
            with grid_context():
                after = exposure + notional
            if after > cap_usd:
                break  # the displaced bid's cancel lands first; the plan places it then
            self._place_bid(key, ladder)
            used += 1
            exposure = after

        # --- 12.5 park one far take-profit when a rung is waiting to bid and the cap is full.
        # "Waiting" is a rung of the plan that found no slot (§9.4's words) OR the plan's walk
        # stopping at the order cap with an eligible rung left: the plan counts every live
        # take-profit in its slots first, so in steady state the first never happens and far
        # exits would never park (a contract gap; see the RUNNER report).
        waiting = left_without_slot or (paused is None and plan.stopped_by == "order_cap")
        # More exits rest than the cap allows (the cap was lowered by a save: a reload keeps the
        # take-profits resting). Park the farthest one, one at a time, until the grid fits; it
        # rests again when a slot frees and the price is near (§9.6's unpark).
        exits_resting = [
            o for o in live_now if o.owner.purpose != OrderPurpose.BID and not o.cancel_wanted
        ]
        over_cap = cap is not None and len(exits_resting) > cap
        if over_cap and not self._park_in_progress():
            far = [
                o
                for o in exits_resting
                if o.owner.purpose == OrderPurpose.TAKE_PROFIT
                and o.price is not None
                and self._rung_of(o) not in busy
            ]
            if far:
                far.sort(key=lambda o: (o.price, o.row_id))
                self._cancel(
                    far[-1],
                    CancelReason.PARK,
                    f"the grid has {len(exits_resting)} exits resting, above its cap of {cap}",
                )
        elif waiting and park_bps > 0 and not self._park_in_progress():
            candidates: list[tuple[Decimal, ManagedOrder]] = []
            for state in states.values():
                if state.phase != RungPhase.EXITING or state.key in busy:
                    continue
                for order in state.live_of(OrderPurpose.TAKE_PROFIT):
                    if order.cancel_wanted or order.price is None:
                        continue
                    if order.price >= unpark_below:
                        candidates.append((order.price, order))
            if candidates:
                candidates.sort(key=lambda item: (item[0], item[1].row_id))
                _price, order = candidates[-1]
                self._cancel(order, CancelReason.PARK, "its slot goes to a bid near the market")

    def _park_bps(self) -> Decimal:
        own = self.record.config.risk.park_far_exits_bps
        if own is not None:
            return own
        try:
            return self.sup.fees.park_far_exits_default_bps()
        except Exception:
            return ZERO

    def _park_in_progress(self) -> bool:
        if self._park_pending:
            return True
        return any(
            o.cancel_reason == CancelReason.PARK
            for o in self._live_orders(OrderPurpose.TAKE_PROFIT)
        )

    def _settle_parks(self) -> None:
        """A parked take-profit's cancel is confirmed and its fills applied: the rung keeps
        its inventory PARKED (stored), or, if a fill won the race, it is done."""
        for key, row_id in list(self._park_pending.items()):
            order = self.orders.get(row_id)
            if order is not None and self._unsettled_of(order) > 0:
                continue
            del self._park_pending[key]
            held = sum((lot.qty_open for lot in self._lots_of(key)), ZERO)
            if held > 0:
                flags = self.flags.get(key) or RungFlags(epoch=key[0], index=key[1])
                self._set_flags(flags.replace(parked=True, parked_at=self.now))

    # --- placing and cancelling ------------------------------------------------------------

    def _place_bid(self, key: RungKey, ladder: Ladder) -> None:
        rung = ladder.rungs[key[1]]
        intent = PlaceIntent(
            venue=self.venue,
            account=self.account,
            symbol=self.symbol,
            side=Side.BUY,
            price=rung.price,
            size=rung.size,
            time_in_force=TimeInForce.POST_ONLY,
            post_only=True,
            reduce_only=False,
            owner=OrderOwner(self.grid_id, OrderPurpose.BID, key[0], key[1]),
            priority=Priority.ENTRY,
        )
        self._place("bid", key, intent)

    def _place_take_profit(
        self, state: _RungState, price: Decimal, *, kind: Literal["take_profit", "unpark"]
    ) -> None:
        key = state.key
        intent = PlaceIntent(
            venue=self.venue,
            account=self.account,
            symbol=self.symbol,
            side=Side.SELL,
            price=price,
            size=state.held,
            time_in_force=TimeInForce.POST_ONLY,
            post_only=True,
            reduce_only=self.market_type == MarketType.PERP,
            owner=OrderOwner(self.grid_id, OrderPurpose.TAKE_PROFIT, key[0], key[1]),
            priority=Priority.EXIT,
        )
        self._place(kind, key, intent)

    def _place(
        self,
        kind: Literal["bid", "take_profit", "unpark", "stop_exit"],
        key: RungKey | None,
        intent: PlaceIntent,
    ) -> None:
        action_id = f"{kind}:{key}" if key is not None else kind
        if action_id in self.actions:
            return
        action = _Action(kind, key, self.now)
        self.actions[action_id] = action
        self._starting += 1
        self._spawn(self._run_place(action_id, action, intent))

    async def _run_place(self, action_id: str, action: _Action, intent: PlaceIntent) -> None:
        self._starting -= 1
        kind, key = action.kind, action.rung
        try:
            record = await self.om.place(intent)
        except OrderRefused as exc:
            self._refused(kind, key, "; ".join(exc.reasons))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Grid %d: a %s place failed", self.grid_id, kind)
            self._refused(kind, key, f"{type(exc).__name__}")
        else:
            current = self.orders.get(record.row_id)
            if current is None or current.event_seq <= record.event_seq:
                self.orders[record.row_id] = record
            if kind == "unpark" and key is not None and (record.live or record.filled_size > 0):
                flags = self.flags.get(key)
                if flags is not None and flags.parked:
                    self._set_flags(flags.replace(parked=False, parked_at=None))
            self._prune(record)
        finally:
            if self.actions.get(action_id) is action:  # not already settled by on_order
                del self.actions[action_id]
            self._changed()
            self.request_tick()

    def _refused(self, kind: str, key: RungKey | None, reason: str) -> None:
        self._last_refusal = (reason, self.now)
        if kind == "stop_exit" or key is None:
            self._stop_retry_after = self.now + timedelta(seconds=self.cfg.refusal_backoff_s)
            logger.warning("Grid %d: stop exit refused: %s", self.grid_id, reason)
            return
        self._backoff(key, self.cfg.refusal_backoff_s, reason)

    def _cancel(self, order: ManagedOrder, reason: CancelReason, detail: str = "") -> None:
        """Ask the order manager to cancel ``order`` (it keeps the request until the order is
        terminal). Nothing is sent again while a request is already pending."""
        if not order.live or order.cancel_wanted:
            return
        action_id = f"cancel:{order.client_id}"
        if action_id in self.actions:
            return
        action = _Action("cancel", self._rung_of(order), self.now, client_id=order.client_id)
        self.actions[action_id] = action
        self._starting += 1
        self._spawn(self._run_cancel(action_id, action, order, reason, detail))

    async def _run_cancel(
        self,
        action_id: str,
        action: _Action,
        order: ManagedOrder,
        reason: CancelReason,
        detail: str,
    ) -> None:
        self._starting -= 1
        try:
            await self.om.cancel(
                order.venue, order.account, order.client_id, reason=reason, detail=detail
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Grid %d: cancelling %s failed", self.grid_id, order.client_id)
        finally:
            if self.actions.get(action_id) is action:  # not already settled by on_order
                del self.actions[action_id]
            self.request_tick()

    async def cancel_all(
        self, reason: CancelReason, *, purposes: frozenset[OrderPurpose] | None = None
    ) -> None:
        """Request a cancel of every live order of the grid (disarm). Awaits the persisted
        requests; the order manager keeps sending them until each order is terminal."""
        orders = [
            o
            for o in self._live_orders()
            if not o.cancel_wanted and (purposes is None or o.owner.purpose in purposes)
        ]
        for order in orders:
            self._cancel(order, reason)
        # Wait until every request is STORED (the order manager then keeps sending it until
        # the order is terminal), not for the first attempts: on a busy venue those can wait
        # a minute for the rate budget, and a disarm must not. The wait is bounded in real
        # time like a shutdown: storing a request takes milliseconds.
        deadline = asyncio.get_running_loop().time() + CANCEL_REQUEST_WAIT_S
        while any(self._unrequested(o) for o in orders):
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                logger.warning("Grid %d: cancel requests not all stored yet", self.grid_id)
                break
            self._order_event.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._order_event.wait(), timeout=left)
        self.request_tick()

    def _unrequested(self, order: ManagedOrder) -> bool:
        current = self.orders.get(order.row_id, order)
        return current.live and current.cancel_requested_at is None

    # ===================================================================== fills

    def _submit_fill(self, fill: FillRecord) -> None:
        if self.read_only:
            return
        self._writer.submit("fill", lambda: self._apply_fill_job(fill))

    async def _apply_fill_job(self, fill: FillRecord) -> None:
        """Apply one owned fill; then retry every held-back sell, in fill order."""
        if fill.row_id in self.applied_fill_ids:
            return
        applied = await self._apply_one(fill)
        if not applied:
            return
        progress = True
        while progress and self.held_back:
            progress = False
            for row_id in sorted(self.held_back):
                waiting = self.held_back[row_id]
                if await self._apply_one(waiting):
                    progress = True

    async def _retry_held_back(self) -> None:
        for row_id in sorted(self.held_back):
            waiting = self.held_back.get(row_id)
            if waiting is not None and await self._apply_one(waiting):
                await self._apply_fill_job(waiting)

    async def _apply_one(self, fill: FillRecord) -> bool:
        """True when ``fill`` is applied (now or before); False when it is held back."""
        owner = fill.owner
        if owner is None or owner.grid_id != self.grid_id:
            return True
        if fill.row_id in self.applied_fill_ids:
            self.held_back.pop(fill.row_id, None)
            return True
        if fill.order_row_id is not None and fill.order_row_id in self._reset_orders:
            # A late fill of an order the paper reset settled: it belongs to the inventory the
            # reset deleted. Marked applied, never applied to the new inventory.
            if await self.sup.store.mark_applied(self.grid_id, fill.row_id, self.now):
                self.applied[fill.order_row_id] = (
                    self.applied.get(fill.order_row_id, ZERO) + fill.size
                )
            self.applied_fill_ids.add(fill.row_id)
            self.held_back.pop(fill.row_id, None)
            self._fill_applied_in_memory(fill, new_to_memory=False)
            return True
        meta = self.meta or self._read_meta()
        if meta is not None and fill.fee_asset != meta.quote:
            self._enter_error(
                f"Fee charged in {fill.fee_asset}: only quote-asset fees are accounted for."
            )
            return False
        try:
            change = self._fill_change(fill, meta)
        except ArithmeticError as exc:
            self._enter_error(f"A fill could not be accounted for ({type(exc).__name__}).")
            return False
        if change is None:
            self.held_back[fill.row_id] = fill
            return False
        applied = await self.sup.store.apply_fill(self.grid_id, change, self.now)
        if applied is None:
            # The marker exists although this memory never applied the fill: an earlier
            # attempt committed and only its answer was lost (the writer retried in place).
            # Memory must catch up with what the database holds, or the rung would stay
            # SETTLING for ever with no take-profit. (If the re-read fails, the writer retries
            # this whole job: the fill is marked known only after memory caught up.)
            await self._resync_inventory(fill, change)
            self.held_back.pop(fill.row_id, None)
            self.applied_fill_ids.add(fill.row_id)
            return True
        # Committed: memory follows.
        self.held_back.pop(fill.row_id, None)
        self.applied_fill_ids.add(fill.row_id)
        lots = list(self.lots)
        if change.new_lot is not None:
            new_id = applied.lot_id or change.new_lot.id
            lots.append(dataclasses.replace(change.new_lot, id=new_id))
            self._lot_origins[new_id] = change.new_lot.ladder_epoch  # the epoch it was bought on
        if change.lots:
            updated = {lot.id: lot for lot in change.lots}
            lots = [updated.get(lot.id, lot) for lot in lots]
        self.lots = [lot for lot in lots if lot.qty_open > 0]
        open_ids = {lot.id for lot in self.lots}
        self._lot_origins = {k: v for k, v in self._lot_origins.items() if k in open_ids}
        if fill.order_row_id is not None:
            self.applied[fill.order_row_id] = self.applied.get(fill.order_row_id, ZERO) + fill.size
        self._apply_flag_changes(change)
        self._copy_counters(applied.runtime)
        self._fill_applied_in_memory(fill)
        return True

    def _apply_flag_changes(self, change: FillChange) -> None:
        if change.carry_row is not None:
            self.flags[change.carry_row.key] = change.carry_row
        for flags in change.rung_updates:
            if flags.is_default():
                self.flags.pop(flags.key, None)
            else:
                self.flags[flags.key] = flags
        for key in change.rung_deletes:
            self.flags.pop(key, None)

    def _copy_counters(self, stored: GridRuntime) -> None:
        """The counters a fill transaction changes, as stored (only those: other runtime
        columns may have newer values in memory whose writes are still queued)."""
        self.rt = self.rt.replace(
            cycles=stored.cycles,
            realized_pnl=stored.realized_pnl,
            fees_paid=stored.fees_paid,
            volume_usd=stored.volume_usd,
            updated_at=stored.updated_at,
        )

    def _fill_applied_in_memory(self, fill: FillRecord, *, new_to_memory: bool = True) -> None:
        """What follows a fill once memory holds its effect."""
        owner = fill.owner
        if new_to_memory:
            self.recent_applied.append((fill.side, fill.size, fill.ts))
            horizon = self.now - FUNDING_FILLS_KEPT
            while self.recent_applied and self.recent_applied[0][2] < horizon:
                self.recent_applied.popleft()
            if owner is not None and owner.purpose == OrderPurpose.STOP_EXIT:
                with grid_context():
                    self._stop_sold = self._stop_sold + fill.size
                    self._stop_proceeds = self._stop_proceeds + fill.size * fill.price
        if fill.row_id not in {f.row_id for f in self.recent_fills}:
            self.recent_fills.appendleft(fill)
        order = self.orders.get(fill.order_row_id) if fill.order_row_id is not None else None
        if order is not None:
            self._prune(order)
        self._settle_parks()
        self._changed()
        self.request_tick()

    async def _resync_inventory(self, fill: FillRecord, change: FillChange) -> None:
        """Make memory equal to the stored inventory (lots, where they were bought, applied
        sizes per order, the fill counters). Exact and idempotent: lots, applied sizes and
        counters change only in this runner's serial writer, after their commit, so nothing
        newer exists in memory. The rung flags the fill's transaction stored are applied from
        ``change`` (the same change, computed from the same memory, that committed)."""
        order_id = fill.order_row_id
        before = self.applied.get(order_id, ZERO) if order_id is not None else ZERO
        state = await self.sup.store.inventory(self.grid_id)
        self.lots = list(state.lots)
        self._lot_origins = dict(state.lot_origins)
        self.applied = dict(state.applied_by_order)
        self._copy_counters(state.runtime)
        new_to_memory = order_id is not None and self.applied.get(order_id, ZERO) > before
        if new_to_memory:
            self._apply_flag_changes(change)
        logger.warning(
            "Grid %d: fill %s was already stored (a commit whose answer was lost); memory "
            "re-read from the database",
            self.grid_id,
            fill.fill_id,
        )
        self._fill_applied_in_memory(fill, new_to_memory=new_to_memory)

    async def _reread_unapplied(self) -> None:
        """Backstop for fills that never reached ``on_fill`` (an order manager commit whose
        answer was lost): apply every owned fill the database holds without a marker."""
        for fill in await self.sup.store.unapplied_fills(self.grid_id):
            if fill.row_id in self.applied_fill_ids:
                continue
            await self._apply_fill_job(fill)

    def _fill_change(self, fill: FillRecord, meta: MarketMeta | None) -> FillChange | None:
        """What ``fill`` changes, from memory as it is now; None = a sell that does not fit."""
        owner = fill.owner
        if owner is None:
            raise ArithmeticError("an owner-less fill cannot be applied to a grid")
        if owner.purpose == OrderPurpose.BID:
            if fill.side != Side.BUY:
                raise ArithmeticError("a bid fill that sells")
            lots = apply_buy([], fill, new_id=0)
            new_lot = lots[0]
            key = new_lot.rung_key
            carry_row: RungFlags | None = None
            existing = self.flags.get(key)
            updates: list[RungFlags] = []
            if key[0] != self.rt.ladder_epoch and not (
                existing is not None and existing.carry_over
            ):
                carry_row = self._carry_row_for_late_buy(fill, key, meta, existing)
                if carry_row is None:
                    return None
                if existing is not None and (existing.reject_streak or existing.retry_after):
                    updates.append(carry_row.replace(reject_streak=0, retry_after=None))
            elif key[0] == self.rt.ladder_epoch and (existing is None or not existing.has_spec):
                # The rung starts holding inventory: store the spec it bought with in the same
                # transaction, so a restart prices its take-profit from it, never from a ladder
                # rebuilt with other settings or rules (Phase 4 review, round 2).
                spec_row = self._spec_row_for_buy(fill, key, meta, existing)
                if spec_row is not None:
                    updates.append(spec_row.replace(reject_streak=0, retry_after=None))
                elif existing is not None and (existing.reject_streak or existing.retry_after):
                    updates.append(existing.replace(reject_streak=0, retry_after=None))
            elif existing is not None and (existing.reject_streak or existing.retry_after):
                updates.append(existing.replace(reject_streak=0, retry_after=None))
            return FillChange(
                fill=fill, new_lot=new_lot, carry_row=carry_row, rung_updates=tuple(updates)
            )
        result = apply_sell(self.lots, fill)
        if isinstance(result, Insufficient):
            return None
        new_lots, sale = result
        consumed = [lot for lot in new_lots if lot not in self.lots]
        updates_list: list[RungFlags] = []
        deletes: list[RungKey] = []
        touched = {lot.rung_key for lot in consumed}
        for key in touched:
            remaining = sum((lot.qty_open for lot in new_lots if lot.rung_key == key), ZERO)
            flags = self.flags.get(key)
            if flags is None:
                continue
            if remaining == 0:
                if flags.carry_over:
                    deletes.append(key)  # a carry-over rung disappears once it holds nothing
                else:
                    # Nothing held: its stored spec goes too (the next bid's fill stores it
                    # again from the ladder it then trades).
                    cleared = flags.without_spec().replace(
                        parked=False, parked_at=None, reject_streak=0, retry_after=None
                    )
                    if cleared != flags:
                        updates_list.append(cleared)
            elif flags.reject_streak or flags.retry_after:
                updates_list.append(flags.replace(reject_streak=0, retry_after=None))
        return FillChange(
            fill=fill,
            lots=tuple(consumed),
            sell=sale,
            rung_updates=tuple(updates_list),
            rung_deletes=tuple(deletes),
        )

    def _carry_row_for_late_buy(
        self,
        fill: FillRecord,
        key: RungKey,
        meta: MarketMeta | None,
        existing: RungFlags | None,
    ) -> RungFlags | None:
        """A bid of an older ladder filled (during a move): that rung becomes a carry-over exit,
        priced from the order with the CURRENT take-profit (§9.7)."""
        order = self.orders.get(fill.order_row_id) if fill.order_row_id is not None else None
        price = order.price if order is not None and order.price is not None else fill.price
        size = order.size if order is not None else fill.size
        if meta is None:
            return None  # no market rules yet: the fill waits (held back) until they load
        tp = self._tp_from(price, meta)
        base = existing or RungFlags(epoch=key[0], index=key[1])
        return base.replace(price=price, tp_price=tp, size=size, carry_over=True)

    def _spec_row_for_buy(
        self,
        fill: FillRecord,
        key: RungKey,
        meta: MarketMeta | None,
        existing: RungFlags | None,
    ) -> RungFlags | None:
        """The stored spec of a current-ladder rung that starts holding inventory: the ladder
        rung's (price, take-profit, size) when the ladder is the one its bid was placed from
        (verified, and the bid's price and size are the rung's); otherwise (no known ladder at
        boot, or one the market's rules changed under) from the bid itself, with the
        take-profit rounded up from its price, like a late buy (§9.7). None without market
        rules (the spec is then rebuilt from the lot, ``_spec_from_lots``)."""
        order = self.orders.get(fill.order_row_id) if fill.order_row_id is not None else None
        base = existing or RungFlags(epoch=key[0], index=key[1])
        ladder = self.ladder if self._ladder_unknown is None else None
        if (
            ladder is not None
            and not ladder.stopped
            and self._ladder_meta is not _UNVERIFIED
            and key[1] < len(ladder.rungs)
        ):
            rung = ladder.rungs[key[1]]
            if order is None or (order.price, order.size) == (rung.price, rung.size):
                return base.replace(price=rung.price, tp_price=rung.tp_price, size=rung.size)
        if meta is None:
            return None
        price = order.price if order is not None and order.price is not None else fill.price
        size = order.size if order is not None else fill.size
        return base.replace(price=price, tp_price=self._tp_from(price, meta), size=size)

    # ===================================================================== funding

    def _funding_step(self, ticker: Ticker | None) -> None:
        if self._funding is None:
            return
        self._funding.observe(ticker, self.now)
        self._funding_due.extend(self._funding.due(self.now))
        if not self._funding_due or self.has_unsettled():
            return  # wait until every fill in transit is applied (qty at T must be right)
        due, self._funding_due = self._funding_due, []
        for seen in due:
            self._writer.submit("funding", lambda seen=seen: self._record_funding(seen))

    async def _record_funding(self, seen: Any) -> None:
        entry = funding_entry(
            seen,
            venue=self.venue,
            symbol=self.symbol,
            open_qty_now=self.open_qty(),
            applied_fills=list(self.recent_applied),
        )
        if entry is None:
            return
        stored = await self.sup.store.record_funding(self.grid_id, entry, self.now)
        # The totals AS STORED, whether this call inserted the row or found it: a retry of a
        # write whose commit landed but reported an error finds the row, and memory must still
        # catch up (it stayed behind until a restart). Only this writer changes them.
        self.rt = self.rt.replace(
            funding_usd=stored.funding_usd, funding_estimate_usd=stored.funding_estimate_usd
        )
        self._changed()

    # ===================================================================== status

    def _update_status(self) -> None:
        if self.read_only:
            return  # not running here: the stored status stands
        engine = self.sup.engine
        armed = engine.is_armed() and not engine.kill_running()
        book = self._live_book() if not self.read_only else None
        market_live = book is not None and self._ref is not None
        ladder = self.ladder
        in_range: bool | None = None
        if ladder is not None and ladder.range_lo is not None and self._ref is not None:
            in_range = ladder.range_lo <= self._ref <= (ladder.range_hi or self._ref)
        rate_wait: float | None = None
        try:
            gate = self.om.gate((self.venue, self.account))
            rate_wait = gate.oldest_wait_s()
        except Exception:
            rate_wait = None
        if self.disarm_cancelling and not self._live_orders():
            self.disarm_cancelling = False
        status, reason = derive_status(
            StatusInputs(
                enabled=self.record.enabled,
                mode=self.mode,
                armed=armed,
                error=self.rt.error if self.mode == RunnerMode.ERROR else None,
                stop_state=self.rt.stop_state,
                blocking_mismatch=self.sup.blocking_mismatch(self.grid_id),
                market_live=market_live,
                rate_waiting_s=rate_wait,
                live_orders=len(self._live_orders()),
                disarm_cancelling=self.disarm_cancelling,
                position_capped=self._last_plan is not None and self._last_plan.position_capped,
                in_range=in_range,
                lease_held=engine.lease_held(),
                open_qty=self.open_qty(),
                base=self.base,
            )
        )
        refusal = self._last_refusal
        if (
            reason is None
            and refusal is not None
            and self.now - refusal[1] <= timedelta(seconds=30)
        ):
            reason = f"Last order refused: {refusal[0]}"
        if status != self.status or reason != self.status_reason:
            self.status = status
            self.status_reason = reason
            self._changed()
        if status != self._stored_status and not self.read_only:
            self._stored_status = status

            async def write(status: GridStatus = status) -> None:
                with contextlib.suppress(grid_store.GridNotFound):  # deleted meanwhile
                    await grid_store.set_status(
                        self.sup.sessionmaker, self.grid_id, status, self.now
                    )

            self._writer.submit("status", write)

    # ===================================================================== snapshots

    def summary(self) -> GridRuntimeSummary:
        if self._summary_cache is not None:
            return self._summary_cache
        states = self._rung_states() if self.meta is not None or self.lots else {}
        ref = self._ref
        lots = self.lots
        qty = open_qty(lots)
        cost = held_cost(lots)
        tick_dp = step_decimals(self.meta.tick_size) if self.meta is not None else None
        entry = avg_entry(lots)
        if entry is not None and tick_dp is not None:
            entry = q(entry, tick_dp, HALF_EVEN)
        with grid_context():
            value = qty * ref if ref is not None else None
        pnl = unrealised(lots, ref) if ref is not None else None
        ladder = self.ladder
        stored_epoch = self.epochs.get(self.rt.ladder_epoch)
        if ladder is not None and ladder.range_lo is not None:
            range_min, range_max = ladder.range_lo, ladder.range_hi
        elif stored_epoch is not None and stored_epoch.range_min is not None:
            # No ladder built (yet): the range the current epoch was built with.
            range_min, range_max = stored_epoch.range_min, stored_epoch.range_max
        elif self.record.config.range is not None:
            range_min = self.rt.range_min or self.record.config.range.min_price
            range_max = self.rt.range_max or self.record.config.range.max_price
        else:
            range_min = range_max = None
        dust = sum((s.held for s in states.values() if s.phase == RungPhase.DUST), ZERO)
        summary = GridRuntimeSummary(
            status=self.status,
            status_reason=self.status_reason,
            mode=self.mode,
            open_orders=len(self._live_orders()),
            rest_cap=ladder.rest_cap if ladder is not None else None,
            bids_live=len(self._live_orders(OrderPurpose.BID)),
            exits_live=len(self._live_orders(OrderPurpose.TAKE_PROFIT)),
            parked_exits=sum(1 for s in states.values() if s.phase == RungPhase.PARKED),
            settling_rungs=sum(1 for s in states.values() if s.phase == RungPhase.SETTLING),
            inventory_size=display_amount(qty),
            inventory_cost_usd=display_amount(cost),
            inventory_value_usd=display_amount(value) if value is not None else None,
            avg_entry=entry,
            realised_pnl_usd=display_amount(self.rt.realized_pnl),
            unrealised_pnl_usd=display_amount(pnl) if pnl is not None else None,
            open_lot_fees_usd=display_amount(open_lot_fees(lots)),
            fees_usd=display_amount(self.rt.fees_paid),
            funding_usd=display_amount(self.rt.funding_usd),
            funding_estimate_usd=display_amount(self.rt.funding_estimate_usd),
            funding_simulated=self._funding_simulated(),
            cycles=self.rt.cycles,
            volume_usd=display_amount(self.rt.volume_usd),
            rebalance_count=self.rt.rebalance_count,
            ladder_epoch=self.rt.ladder_epoch,
            range_min=range_min,
            range_max=range_max,
            dust_size=display_amount(dust),
            stop_price=self.rt.stop_price,
            stop_state=self.rt.stop_state
            if self.rt.stop_state in ("none", "exiting", "hit")
            else "none",  # type: ignore[arg-type]
            ref_price=ref,
            updated_at=self.rt.updated_at,
        )
        self._summary_cache = summary
        return summary

    def _funding_simulated(self) -> bool:
        return bool(FUNDING_UNIT_CONFIRMED[self.venue])

    def detail(self) -> GridRuntimeDetail:
        states = self._rung_states()
        plan = self._plan_rungs
        epoch = self.rt.ladder_epoch

        def rung_out(state: _RungState) -> RungRuntime | None:
            spec = state.spec
            if spec is None:
                return None
            bids = state.live_of(OrderPurpose.BID)
            exits = state.live_of(OrderPurpose.TAKE_PROFIT)
            flags = state.flags
            return RungRuntime(
                ladder_epoch=spec.epoch,
                index=spec.index,
                price=spec.price,
                tp_price=spec.tp_price,
                size=spec.size,
                notional_usd=spec.notional,
                phase=state.phase,
                in_plan=spec.epoch == epoch and spec.index in plan,
                held=display_amount(state.held),
                parked=state.phase == RungPhase.PARKED,
                carry_over=spec.carry_over,
                retry_after=flags.retry_after if flags is not None else None,
                bid=order_out(bids[0]) if bids else None,
                exit=order_out(exits[0]) if exits else None,
            )

        current = sorted(
            (
                s
                for s in states.values()
                if s.spec is not None and not s.spec.carry_over and s.key[0] == epoch
            ),
            key=lambda s: s.key[1],
        )
        carried = sorted(
            (s for s in states.values() if s.spec is not None and s.spec.carry_over),
            key=lambda s: s.key,
        )
        return GridRuntimeDetail(
            grid_id=self.grid_id,
            summary=self.summary(),
            rungs=tuple(r for r in (rung_out(s) for s in current) if r is not None),
            carry_over=tuple(r for r in (rung_out(s) for s in carried) if r is not None),
            orders=tuple(order_out(o) for o in sorted(self._live_orders(), key=lambda o: o.row_id)),
            fills=tuple(fill_out(f) for f in list(self.recent_fills)[:RECENT_FILLS]),
        )

    def phases(self) -> dict[RungKey, RungPhase]:
        """Every rung's phase now (tests and the API)."""
        return {key: state.phase for key, state in self._rung_states().items()}

    def rung_spec(self, key: RungKey) -> RungSpec | None:
        return self._specs().get(key)

    def rung_held(self, key: RungKey) -> Decimal:
        return sum((lot.qty_open for lot in self._lots_of(key)), ZERO)

    def rung_lot_floor(self, key: RungKey) -> Decimal | None:
        spec = self.rung_spec(key)
        meta = self.meta
        fee = self.sup.fees.maker_fee(self.venue, self.market_type)
        if spec is None or meta is None or fee is None:
            return None
        return lot_floor(
            self._lots_of(key), spec.price, self.record.config.take_profit_bps, fee, meta
        )

    def rung_live_orders(self, key: RungKey) -> list[ManagedOrder]:
        return [o for o in self._live_orders() if self._rung_of(o) == key]

    def rung_settling(self, key: RungKey) -> bool:
        return any(
            self._rung_of(o) == key and self._unsettled_of(o) > 0 for o in self.orders.values()
        )

    # ===================================================================== from the supervisor

    def on_enabled(self, record: GridRecord) -> None:
        """Switched on: the record and runtime as ``set_enabled`` stored them."""
        if record.revision != self.record.revision:
            self.pending_record = record
        self.record = dataclasses.replace(self.record, enabled=True, status=record.status)
        # set_enabled stored the same: no error, the schedule from now, no exit seen yet (a
        # switched-off grid does not watch the price, so an older exit time would be stale).
        changes: dict[str, Any] = {
            "error": None,
            "last_schedule_at": self.now,
            "outside_since": None,
        }
        if self.rt.stop_state == "hit":
            changes["stop_state"] = "none"
            self._stop_persisted = False
        self.rt = self.rt.replace(**changes)
        # Switching on is the operator's explicit retry: a reload that failed with the market's
        # current rules may run again, and an old error leaves nothing behind.
        self._meta_failed = None
        self._error_base = None
        self._error_exit_after, self._error_exit_streak = None, 0
        self._changed()

    def on_disabled(self, *, stop_aborted: bool) -> None:
        self.record = dataclasses.replace(self.record, enabled=False)
        if stop_aborted:
            self.rt = self.rt.replace(stop_state="hit")
        if self.mode != RunnerMode.STOPPED:
            self.set_mode(
                ANY_MODE - {RunnerMode.STOPPED}, RunnerMode.STOPPING, reason="switched off"
            )
        self._changed()
        self.request_tick()

    def halt(self, reason: str) -> None:
        """Kill switch or disarm: ACTIVE, REBALANCING and STOP_EXIT go to OBSERVE at once (a move
        in progress stops before its next step); the other modes stay. A rebalance-on-exit
        grace starts again from what is seen from now on (the time outside counts only while
        the grid trades or is watched; never from an exit seen before a disarm)."""
        if self.mode in RUNNING_MODES:
            self.set_mode(RUNNING_MODES, RunnerMode.OBSERVE, reason=reason)
        if not self.read_only:
            self._set_outside_since(None)

    async def reset_inventory(self) -> None:
        """Paper reset (§9.13), through the writer: stored first, then memory."""

        async def job() -> None:
            done = await self.sup.store.reset_inventory(self.grid_id, self.now)
            self.apply_reset(done.marked)

        await self._writer.submit("reset", job)

    def apply_reset(self, marked: Iterable[MarkedFill] = ()) -> None:
        """Paper reset (§9.13): inventory, rung rows, funding and counters are gone; the ladder
        epoch, the epochs and the applied-fill markers stay.

        ``marked``: every owned fill the reset marked applied without applying it (a sell held
        back because its lot was missing could never fit once the lots are gone). Memory
        follows: those fills count as applied, so no rung stays SETTLING and the grid's
        ``fills_missing`` mismatch is resolved (it paused the bids for ever, across restarts
        too; Phase 4 review, round 2)."""
        for fill in marked:
            self.applied_fill_ids.add(fill.fill_row_id)
            if fill.order_row_id is not None:
                self.applied[fill.order_row_id] = (
                    self.applied.get(fill.order_row_id, ZERO) + fill.size
                )
                known = self.orders.get(fill.order_row_id)
                if known is None or known.terminal:
                    self._reset_orders.add(fill.order_row_id)
        # Every CLOSED order the grid still follows is settled by the reset (its fills belong
        # to the inventory the reset deleted); a fill of one of them reported later is marked,
        # not applied. (The reset requires that no order is live; a live one is left alone.)
        for order in list(self.orders.values()):
            if not order.terminal:
                continue
            self._reset_orders.add(order.row_id)
            gap = self._unsettled_of(order)
            if gap > 0:
                self.applied[order.row_id] = self.applied.get(order.row_id, ZERO) + gap
            self._prune(order)
        self._unsettled_since.clear()
        self._transit_reported.clear()
        if self._fills_missing_open:
            self._resolve_fills_missing()
        self.lots = []
        self._lot_origins = {}
        self.flags = {}
        self.held_back = {}
        self._park_pending.clear()
        self.rt = self.rt.replace(
            cycles=0,
            realized_pnl=ZERO,
            fees_paid=ZERO,
            volume_usd=ZERO,
            funding_usd=ZERO,
            funding_estimate_usd=ZERO,
            stop_state="none",
            stop_price=None,
            stop_hit_at=None,
        )
        self._persisting_stop_price = None
        self._stop_persisted = False
        self.pnl_estimated = False  # the reset starts the grid's figures from nothing
        self._changed()
        self._release_market_if_idle()  # a switched-off grid holding nothing follows nothing

    async def adopt_to(
        self, target: Decimal, price_for: Callable[[Decimal], AdoptPrice] | None
    ) -> None:
        """Make the grid's open quantity ``target`` (§9.13, after a position mismatch): more
        becomes one ADOPTED lot (fee 0) on the current ladder's rung nearest its price (ties:
        the lower index), priced by ``price_for(quantity)`` INSIDE the writer (no fill of the
        grid is applied between the pricing and the adoption); less shrinks the newest lots
        first, with no PnL. Raises ``ValueError`` (with the reason) when it refuses: no
        ladder, fills in transit, or ``price_for`` refusing (it raises ``ValueError``)."""

        async def job() -> str | None:
            # A refusal is RETURNED, never raised: the writer retries a job that raises in
            # place, for ever, and the adoption would hang.
            now = self.now
            current = self.open_qty()
            if target == current:
                return None
            if target > current:
                ladder = self.ladder if self._ladder_unknown is None else None
                if ladder is None or ladder.stopped or not ladder.rungs:
                    return "The grid's ladder is not built yet (no market rules)."
                if price_for is None:
                    return "No price for the adopted coins."
                if self.has_unsettled() or self.held_back:
                    return "Fills are still in transit; try again in a few seconds."
                qty = target - current
                try:
                    priced = price_for(qty)
                except ValueError as exc:
                    return str(exc)
                price = priced.price
                if price <= 0:
                    return "The adopted coins cannot be priced above zero."
                rung = min(ladder.rungs, key=lambda r: (abs(r.price - price), r.index))
                key: RungKey = (self.rt.ladder_epoch, rung.index)
                lot = Lot(
                    id=0,
                    ladder_epoch=self.rt.ladder_epoch,
                    rung_index=rung.index,
                    fill_row_id=None,
                    adopted=True,
                    qty=qty,
                    qty_open=qty,
                    price=price,
                    fee=ZERO,
                    fee_open=ZERO,
                    opened_at=now,
                )
                # The rung now holds inventory: its spec is stored with the lot (a restart
                # prices its take-profit from it, Phase 4 review round 2).
                existing = self.flags.get(key)
                row = existing or RungFlags(epoch=key[0], index=key[1])
                if not row.has_spec:
                    row = row.replace(price=rung.price, tp_price=rung.tp_price, size=rung.size)
                lot_id = await self.sup.store.adopt(
                    self.grid_id, new_lot=lot, shrunk=(), now=now, rung=row
                )
                self.lots = [*self.lots, dataclasses.replace(lot, id=lot_id or 0)]
                self._lot_origins[lot_id or 0] = None  # adopted: no fill bought it
                if not row.is_default():
                    self.flags[key] = row
                where = f"on rung {rung.index + 1} to match the account"
                if priced.exact:
                    message = (
                        f"Grid {self.grid_id} adopted {canon(qty)} {self.base} at "
                        f"{canon(price)} {where}: priced from the paper account, so the grid's "
                        "PnL still matches it."
                    )
                else:
                    self.pnl_estimated = True
                    entry = priced.entry
                    if entry is not None and price == entry:
                        how = (
                            f"at the venue's average entry (an estimate of what the lost coins "
                            f"cost), {canon(price)},"
                        )
                    else:
                        how = (
                            f"at {canon(price)}, above the venue's average entry "
                            f"{_text(entry)} (an estimate of what the lost coins cost: what the "
                            "account's position implies, given the lots the grids still hold),"
                        )
                    message = (
                        f"Grid {self.grid_id} adopted {canon(qty)} {self.base} {how} {where}; "
                        "the grid's PnL, cycles and take-profit floor are estimates from here on."
                    )
            else:
                remaining = current - target
                shrunk: list[Lot] = []
                for lot in sorted(self.lots, key=lambda x: (x.opened_at, x.id), reverse=True):
                    if remaining == 0:
                        break
                    take = lot.qty_open if lot.qty_open <= remaining else remaining
                    fee_piece = pro_rata(lot.fee_open, take, lot.qty_open) if lot.fee_open else ZERO
                    shrunk.append(
                        dataclasses.replace(
                            lot, qty_open=lot.qty_open - take, fee_open=lot.fee_open - fee_piece
                        )
                    )
                    remaining = remaining - take
                await self.sup.store.adopt(self.grid_id, new_lot=None, shrunk=shrunk, now=now)
                updated = {lot.id: lot for lot in shrunk}
                self.lots = [
                    lot for lot in (updated.get(x.id, x) for x in self.lots) if lot.qty_open > 0
                ]
                self._drop_empty_rung_rows({lot.rung_key for lot in shrunk})
                message = (
                    f"Grid {self.grid_id} dropped {canon(current - target)} {self.base} from its "
                    "inventory to match the account (no PnL booked)."
                )
            self._changed()
            self._log("warning", message)
            self._alert(
                "reconcile_mismatch", "warning", f"Grid {self.grid_id}: position adopted", message
            )
            return None

        refusal = await self._writer.submit("adopt", job)
        if refusal is not None:
            raise ValueError(refusal)

    def _drop_empty_rung_rows(self, keys: Iterable[RungKey]) -> None:
        """Rungs that hold nothing any more lose their stored spec (a carry-over rung its row)."""
        for key in keys:
            if any(lot.rung_key == key for lot in self.lots):
                continue
            flags = self.flags.get(key)
            if flags is None:
                continue
            if flags.carry_over:
                self._set_flags(RungFlags(epoch=key[0], index=key[1]))
            elif flags.has_spec:
                self._set_flags(flags.without_spec())

    def stop_state_for_disable(self) -> bool:
        """Switching off now aborts a stop exit (in progress, or waiting for arming)."""
        return self.mode == RunnerMode.STOP_EXIT or self.rt.stop_state == "exiting"

    def run_in_lock(self) -> asyncio.Lock:
        return self._lock

    def move_task(self) -> asyncio.Task[Any] | None:
        """A range move or a reload running in its own task (the tick's market-rules reload,
        an activation's reload), if any: ``reload_guard`` waits for it, so a save never lands
        between the mode switch and the moment the task takes the runner's lock."""
        for task in (self._move_task, self._rebalance_task):
            if task is not None and not task.done():
                return task
        return None
