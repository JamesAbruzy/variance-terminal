"""Test helpers for the grid runner (RUNNER owns this file; other builders import, never edit).

**A replay world** (``build_world``): the real paper venue, the real order manager and the real
grid supervisor on ONE ``VirtualScheduler``, a ``ReplayMarket`` (no network) and a temporary
SQLite file, with a clock that is the scheduler's ``now`` (Phase 4 contract §13 item 3)::

    world = await build_world(tmp_path / "engine.db", specs=[GRID_SOL])
    grid_id = await world.create_grid(sol_grid_config())
    await world.feed(world.book(bids=[("100.000", "5")], asks=[("100.010", "5")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(1)                              # bids activate after the latency
    world.check_invariants()                            # one live order per rung, the cap, tie-out

The engine's switches are a ``FakeEngine`` (armed, kill switch, lease) and the trading permit
is ``engine_permit``: the contract's §10.3 checks in their order (the control layer builds the
real one). Risk is ``orders_fakes.PermissiveRisk``.

**Crashes** (``crash_world``): every in-memory object is dropped without a shutdown; a new world
on the same database file continues the run.

**A fake supervisor** (``FakeSupervisor``) for the control layer's tests: scripted enable
results, gates, rung facts, summaries and expected positions.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from grid_helpers import grid_config_json
from helpers import create_schema, sqlite_url
from orders_fakes import PermissiveRisk, RecordingAlerts
from paper_fakes import (
    T0,
    MarketSpec,
    book_event,
    synthetic_header,
    ticker_event,
    trade_event,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import LighterAccountTier, Settings
from app.core.scheduler import VirtualScheduler
from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import MarketType, OrderState, Side, TradingMode, VenueId
from app.grid.config import GridConfig
from app.grid.status import GridStatus
from app.grid.store import GridRecord, create_grid, get_grid, update_grid
from app.orders.context import CURRENT_ORDER_CONTEXT
from app.orders.manager import OrderManager, OrderManagerConfig
from app.orders.records import ManagedOrder
from app.orders.types import OrderOwner, OrderPurpose
from app.paper.broker import PaperBroker
from app.paper.config import PAPER_COLLATERAL, PaperConfig
from app.paper.replay import ReplayEvent, ReplayMarket
from app.strategies.grid.checks import EnableResult
from app.strategies.grid.inventory import unrealised
from app.strategies.grid.runner import GridBusy, GridRunner, RunnerConfig
from app.strategies.grid.snapshot import GridRuntimeDetail, GridRuntimeSummary, empty_summary
from app.strategies.grid.status import RunnerMode
from app.strategies.grid.supervisor import (
    DeleteCheck,
    GridExposure,
    GridRearmFacts,
    GridSupervisor,
    RungFacts,
    SupervisorCounters,
)
from app.venues import limits
from app.venues.base import PaperPermit

D = Decimal
TIE_OUT_TOLERANCE = D("1E-9")
QUIET_TURNS = 20  # extra loop turns a settle watches the idle probes for
REAL_WAIT_S = 0.02  # real seconds GridWorld.wait gives a task before it moves virtual time

# Lighter SOL-PERP with the reference rules (tick 0.001, lot 0.001, minimum 0.050 SOL and $10).
GRID_SOL = MarketSpec(
    VenueId.LIGHTER, "SOL-PERP", tick="0.001", lot="0.001", min_size="0.050", min_notional="10"
)
# Binance SOL-PERP (USDT): tick 0.01, lot 0.01, paper fees 2 / 5 bps, funding applied.
GRID_BN_SOL = MarketSpec(
    VenueId.BINANCE, "SOL-PERP", tick="0.01", lot="0.01", min_size="0.01", min_notional="5"
)
# Hyperliquid BTC-PERP: tick 1, 5 significant figures, 20-level snapshots every ~5 s.
GRID_HL_BTC = MarketSpec(
    VenueId.HYPERLIQUID,
    "BTC-PERP",
    tick="1",
    lot="0.00001",
    min_size="0.00001",
    min_notional="10",
    max_price_sig_figs=5,
)


def sol_grid_config(**changes: Any) -> GridConfig:
    """A small Lighter SOL-PERP grid around 100: 96 to 104, 5 rungs, $500, a 50 bps
    take-profit, a 10 % activation band, no order cap."""
    base: dict[str, Any] = {
        "range": {"min_price": "96", "max_price": "104"},
        "ladder": {"rungs": 5, "spacing": "auto", "spacing_bps": None, "placement": 0},
        "take_profit_bps": "50",
        "total_usd": "500",
        "risk": {
            "stop_loss_bps": None,
            "max_position_usd": None,
            "max_open_orders": None,
            "activation_band_bps": "1000",
            "post_only_cushion_bps": "1",
            "park_far_exits_bps": None,
        },
    }
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return GridConfig.model_validate(grid_config_json(**base))


# --------------------------------------------------------------------------- the engine's switches


@dataclass
class FakeEngine:
    """``EngineGate``: the engine's armed state, the kill switch and the lease."""

    armed: bool = False
    kill: bool = False
    lease: bool = True
    mode: TradingMode = TradingMode.PAPER

    def is_armed(self) -> bool:
        return self.armed

    def kill_running(self) -> bool:
        return self.kill

    def lease_held(self) -> bool:
        return self.lease


@dataclass
class FakeFees:
    """``AccountFees`` from the settings (PAPER mode: the paper fee table, D-108)."""

    settings: Settings
    park_bps: Decimal = Decimal(0)
    unknown_fee: bool = False

    def maker_fee(self, venue: VenueId, market_type: MarketType) -> Decimal | None:
        if self.unknown_fee:
            return None
        return limits.maker_fee(self.settings, venue, market_type)

    def venue_order_cap(self, venue: VenueId) -> int | None:
        return limits.max_open_orders_per_market(self.settings, venue)

    def park_far_exits_default_bps(self) -> Decimal:
        return self.park_bps


@dataclass
class BrokerAccounts:
    """``PaperAccounts`` read from the paper broker."""

    broker: PaperBroker

    def available(self, venue: VenueId, account: str, asset: str) -> Decimal | None:
        try:
            view = self.broker.account_view(venue, account)
        except Exception:
            return None
        for balance in view.balances:
            if balance.asset == asset:
                return balance.available
        return None


@dataclass
class _Late:
    """The permit's late-bound parts (the permit exists before the order manager)."""

    om: OrderManager | None = None
    supervisor: GridSupervisor | None = None


def engine_permit(engine: FakeEngine, late: _Late) -> PaperPermit:
    """The contract's paper permit (§10.3), checks in their order. The control layer builds
    the real one (``app.engine.permit``); this is the same rule for the replay tests."""

    def check() -> bool | str:
        if engine.kill:
            return "The kill switch is running: orders are refused."
        if not engine.armed:
            return "Engine is DISARMED: orders are refused until you arm it."
        if engine.mode == TradingMode.LIVE:
            return (
                "TRADING_MODE=live: live trading arrives in Phase 5 (paper only in this version)."
            )
        if not engine.lease:
            return "This engine does not hold the trading lease."
        if late.om is None or late.supervisor is None:
            return "Refused: the engine is still starting."
        context = CURRENT_ORDER_CONTEXT.get()
        if context is None:
            return "Refused: orders must be placed through the order manager."
        if not late.om.is_active_call(context.call_id):
            return "Refused: this order's call is no longer active."
        if context.owner.grid_id is None:
            return "Refused: only grid orders exist in this version."
        reason = late.supervisor.grid_gate(context.owner)
        return True if reason is None else reason

    return PaperPermit(check)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- the world


@dataclass
class GridWorld:
    db_path: Path
    db_engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    scheduler: VirtualScheduler
    market: ReplayMarket
    settings: Settings
    broker: PaperBroker
    om: OrderManager
    supervisor: GridSupervisor
    engine: FakeEngine
    fees: FakeFees
    alerts: RecordingAlerts
    risk: PermissiveRisk
    specs: list[MarketSpec]
    violations: list[str] = field(default_factory=list)

    # --- time and events ----------------------------------------------------------------

    @property
    def now(self) -> datetime:
        return self.scheduler.now()

    async def settle(self) -> None:
        """Let every worker finish, PATIENTLY.

        ``VirtualScheduler.settle()`` returns after 3 loop turns in which every idle probe
        says idle. The order manager's place has a window of about 3 turns in which nothing
        is visibly busy (its row is committed; place() resumes; the send task starts; only
        then is the paper venue busy), so a 3-turn settle can return in the middle of it, and
        what happens next would depend on real time. Here the probes are watched for 20 more
        turns, and the settle starts again if anything wakes up."""
        probes = getattr(self.scheduler, "_probes", [])
        while True:
            await self.scheduler.settle()
            quiet = True
            for _ in range(QUIET_TURNS):
                await asyncio.sleep(0)
                if not all(probe() for probe in probes):
                    quiet = False
                    break
            if quiet:
                return

    async def feed(self, *events: ReplayEvent) -> None:
        for event in events:
            await self._run_until(max(event.t, self.now))
            await self.market.feed(event)
            await self.settle()

    async def _run_until(self, when: datetime) -> None:
        """Run the timers due up to ``when`` one due time at a time, settling patiently after
        each (``run_until`` alone settles only 3 turns between them)."""
        await self.settle()
        while True:
            due = self._next_due(when)
            if due is None:
                break
            await self.scheduler.run_until(due)
            await self.settle()
        await self.scheduler.run_until(when)
        await self.settle()

    def _next_due(self, until: datetime) -> datetime | None:
        timers = [t for t in getattr(self.scheduler, "_timers", []) if not t.cancelled]
        due = min((t.due for t in timers), default=None)
        return due if due is not None and due <= until else None

    async def advance(self, seconds: float, *, step: float = 1.0) -> None:
        """Move time by ``seconds`` (timers fire one due time at a time, every worker settles
        in between). Work already started at the current time (``arm()`` ticks at once)
        settles first. ``step`` is kept for readability of long waits; it does not change
        what happens."""
        del step
        await self._run_until(self.now + timedelta(seconds=seconds))

    async def wait(self, task: asyncio.Future[Any], *, max_s: float = 30.0) -> Any:
        """Run virtual time until ``task`` is done: time moves only while the task cannot
        finish without it (every worker settled and the task still waits)."""
        steps = 0
        await self.settle()
        while not task.done() and steps < int(max_s / 0.05):
            # The task's own database calls run in a real thread that no idle probe watches. Give
            # them a moment of real time first, or a slow machine burns all the virtual time.
            await asyncio.wait({task}, timeout=REAL_WAIT_S)
            if task.done():
                break
            await self.advance(0.05)
            steps += 1
        if not task.done():
            raise TimeoutError("the call did not finish in virtual time")
        return task.result()

    # --- market events at "now" -----------------------------------------------------------

    def spec(self, spec: MarketSpec | None = None) -> MarketSpec:
        return spec or self.specs[0]

    def book(
        self,
        *,
        bids: Iterable[tuple[str, str]],
        asks: Iterable[tuple[str, str]],
        at: datetime | None = None,
        spec: MarketSpec | None = None,
    ) -> ReplayEvent:
        return book_event(self.spec(spec), at or self.now, bids=bids, asks=asks)

    def trade(
        self,
        trade_id: str,
        *,
        price: str,
        size: str,
        side: Side,
        at: datetime | None = None,
        spec: MarketSpec | None = None,
    ) -> ReplayEvent:
        return trade_event(
            self.spec(spec), at or self.now, trade_id, price=price, size=size, side=side
        )

    def ticker(self, **kwargs: Any) -> ReplayEvent:
        spec = kwargs.pop("spec", None)
        at = kwargs.pop("at", None)
        return ticker_event(self.spec(spec), at or self.now, **kwargs)

    # --- grids and the engine -------------------------------------------------------------

    async def create_grid(self, config: GridConfig) -> int:
        record = await create_grid(self.sessionmaker, config, self.now)
        return record.id

    async def enable(self, grid_id: int) -> EnableResult:
        task = asyncio.get_running_loop().create_task(self.supervisor.enable(grid_id))
        result = await self.wait(task)
        await self.settle()
        return result

    async def disable(self, grid_id: int) -> None:
        task = asyncio.get_running_loop().create_task(
            self.supervisor.disable(grid_id, reason="test")
        )
        await self.wait(task)

    def arm(self) -> dict[int, EnableResult]:
        self.engine.armed = True
        return self.supervisor.on_engine_armed()

    async def disarm(self) -> None:
        self.engine.armed = False
        task = asyncio.get_running_loop().create_task(self.supervisor.on_engine_disarm())
        await self.wait(task)

    def kill(self) -> None:
        self.engine.armed = False
        self.engine.kill = True
        self.supervisor.halt_for_kill()

    def runner(self, grid_id: int) -> GridRunner:
        runner = self.supervisor.runner(grid_id)
        assert runner is not None
        return runner

    def live_orders(self, grid_id: int | None = None) -> list[ManagedOrder]:
        return [o for o in self.om.open_orders() if grid_id is None or o.owner.grid_id == grid_id]

    def live_by_purpose(self, grid_id: int, purpose: OrderPurpose) -> list[ManagedOrder]:
        return [o for o in self.live_orders(grid_id) if o.owner.purpose == purpose]

    def all_orders(self, grid_id: int) -> list[ManagedOrder]:
        return self.om.owned(grid_id, live_only=False)

    # --- invariants (§13 item 3) ----------------------------------------------------------

    def check_invariants(self, *, tie_out: bool = True) -> None:
        """At a quiescent point: one live order per rung (a duplicate is already being
        cancelled), the order cap, and the tie-out of grid and paper ledger."""
        for runner in self.supervisor.runners():
            live = self.live_orders(runner.grid_id)
            by_rung: dict[tuple[int | None, int | None], list[ManagedOrder]] = {}
            for order in live:
                if order.owner.purpose == OrderPurpose.STOP_EXIT:
                    continue
                by_rung.setdefault((order.owner.ladder_epoch, order.owner.rung_index), []).append(
                    order
                )
            for key, orders in by_rung.items():
                kept = [o for o in orders if not o.cancel_wanted]
                assert len(kept) <= 1, f"grid {runner.grid_id} rung {key}: two live orders {orders}"
            ladder = runner.ladder
            if ladder is not None and ladder.rest_cap is not None:
                cap = ladder.rest_cap
                assert len(live) <= cap, f"grid {runner.grid_id}: {len(live)} live orders > {cap}"
        if tie_out:
            self.check_tie_out()

    def check_tie_out(self) -> None:
        """For every (venue, account) whose positions all belong to one grid: grid realised +
        grid unrealised (at the ledger's mark) == paper equity − starting collateral − applied
        funding, within 1E-9 USD (§9.7). Skipped while fills are in transit, and for a grid
        whose PnL is an estimate (an adoption priced by estimate; one priced from the ledger
        ties out exactly and IS checked)."""
        for venue in self.broker.venues:
            runners = [r for r in self.supervisor.runners() if r.venue == venue]
            if len(runners) != 1:
                continue
            runner = runners[0]
            if runner.has_unsettled() or runner.held_back or runner.pnl_estimated:
                continue
            view = self.broker.account_view(venue, "main")
            if view.equity_note and "no live price" in view.equity_note:
                continue
            mark = self.broker.worker(venue).mark(runner.symbol)
            lots = runner.lots
            if lots and mark is None:
                continue
            grid_unrealised = unrealised(lots, mark) if lots and mark is not None else D(0)
            grid_total = runner.rt.realized_pnl + grid_unrealised
            start = view.starting_balance * len(PAPER_COLLATERAL[venue])
            ledger_total = view.equity_usd - start - view.funding_pnl_usd
            diff = abs(grid_total - ledger_total)
            assert diff <= TIE_OUT_TOLERANCE, (
                f"tie-out on {venue.value}: grid {grid_total} vs ledger {ledger_total} "
                f"(difference {diff})"
            )

    def position(self, venue: VenueId, symbol: str) -> Decimal:
        view = self.broker.account_view(venue, "main")
        for position in view.positions:
            if position.symbol == symbol:
                return position.size
        return D(0)

    async def close(self) -> None:
        await self.supervisor.stop()
        await self.om.stop()
        await self.broker.stop()
        await self.db_engine.dispose()


async def build_world(
    db_path: Path,
    *,
    specs: Sequence[MarketSpec] = (GRID_SOL,),
    start: datetime = T0,
    engine: FakeEngine | None = None,
    tier: LighterAccountTier = LighterAccountTier.STANDARD,
    paper_config: PaperConfig | None = None,
    runner_config: RunnerConfig | None = None,
    om_config: OrderManagerConfig | None = None,
    park_bps: Decimal = D(0),
    create: bool = True,
    settings: dict[str, Any] | None = None,
) -> GridWorld:
    """A started world (paper broker, order manager, supervisor) on ``db_path``. A crash test
    builds a second one on the same file with ``create=False`` and ``start`` = the crash time."""
    if create and not _exists(db_path):
        create_schema(db_path)
    db_engine = make_engine(sqlite_url(db_path))
    sessionmaker = make_sessionmaker(db_engine)
    scheduler = VirtualScheduler(start)
    market = ReplayMarket([(synthetic_header(spec, "grid world"), []) for spec in specs])
    the_settings = Settings(
        _env_file=None,
        lighter_account_tier=tier,
        database_url=sqlite_url(db_path),
        **(settings or {}),
    )
    alerts = RecordingAlerts()
    broker = PaperBroker(
        settings=the_settings,
        config=paper_config or PaperConfig(),
        market=market,
        sessionmaker=sessionmaker,
        clock=scheduler.now,
        scheduler=scheduler,
        alerts=alerts,
    )
    await broker.start()
    gate = engine or FakeEngine()
    late = _Late()
    permit = engine_permit(gate, late)
    adapters = {
        (venue, "main"): broker.adapter(venue, "main", trading_permit=permit)
        for venue in broker.venues
    }
    risk = PermissiveRisk()
    om = OrderManager(
        adapters=adapters,
        sessionmaker=sessionmaker,
        clock=scheduler.now,
        scheduler=scheduler,
        mode=TradingMode.PAPER,
        risk=risk,
        alerts=alerts,
        config=om_config or OrderManagerConfig(),
        lighter_tier=tier,
        monotonic=lambda: scheduler.now().timestamp(),
    )
    risk.bind(om)
    fees = FakeFees(the_settings, park_bps=park_bps)
    supervisor = GridSupervisor(
        om=om,
        market=market,
        paper=broker,
        accounts=BrokerAccounts(broker),
        sessionmaker=sessionmaker,
        clock=scheduler.now,
        scheduler=scheduler,
        settings=the_settings,
        engine=gate,
        alerts=alerts,
        fees=fees,
        config=runner_config or RunnerConfig(),
    )
    late.om, late.supervisor = om, supervisor
    om.set_position_expectation(supervisor.expected_positions)
    await om.start()
    await supervisor.start()
    world = GridWorld(
        db_path=db_path,
        db_engine=db_engine,
        sessionmaker=sessionmaker,
        scheduler=scheduler,
        market=market,
        settings=the_settings,
        broker=broker,
        om=om,
        supervisor=supervisor,
        engine=gate,
        fees=fees,
        alerts=alerts,
        risk=risk,
        specs=list(specs),
    )
    await world.settle()
    return world


@dataclass
class FixedAccounts:
    """``PaperAccounts`` with a fixed balance for every asset (fake-adapter worlds)."""

    amount: Decimal = Decimal("10000")

    def available(self, venue: VenueId, account: str, asset: str) -> Decimal | None:
        return self.amount


@dataclass
class FakeWorld(GridWorld):
    """A world whose venue is ``orders_fakes.FakeTradingAdapter``: the test scripts every
    venue answer and the ORDER of its stream events (no paper venue)."""

    adapter: Any = None


async def build_fake_world(
    db_path: Path,
    *,
    spec: MarketSpec = GRID_SOL,
    start: datetime = T0,
    absent_grace_s: float | None = 30.0,
    runner_config: RunnerConfig | None = None,
) -> FakeWorld:
    from orders_fakes import FakeTradingAdapter

    create_schema(db_path)
    db_engine = make_engine(sqlite_url(db_path))
    sessionmaker = make_sessionmaker(db_engine)
    scheduler = VirtualScheduler(start)
    market = ReplayMarket([(synthetic_header(spec, "fake world"), [])])
    the_settings = Settings(_env_file=None, database_url=sqlite_url(db_path))
    alerts = RecordingAlerts()
    gate = FakeEngine()
    late = _Late()
    adapter = FakeTradingAdapter.for_venue(spec.venue, absent_grace_s=absent_grace_s)(
        clock=scheduler.now, metas=[spec.meta()], trading_permit=engine_permit(gate, late)
    )
    adapter.auto_stream = True  # stream every venue change (a test can still hold one back)
    risk = PermissiveRisk()
    om = OrderManager(
        adapters={(spec.venue, "main"): adapter},
        sessionmaker=sessionmaker,
        clock=scheduler.now,
        scheduler=scheduler,
        mode=TradingMode.PAPER,
        risk=risk,
        alerts=alerts,
        monotonic=lambda: scheduler.now().timestamp(),
    )
    risk.bind(om)
    fees = FakeFees(the_settings)
    supervisor = GridSupervisor(
        om=om,
        market=market,
        paper=None,
        accounts=FixedAccounts(),
        sessionmaker=sessionmaker,
        clock=scheduler.now,
        scheduler=scheduler,
        settings=the_settings,
        engine=gate,
        alerts=alerts,
        fees=fees,
        config=runner_config or RunnerConfig(),
    )
    late.om, late.supervisor = om, supervisor
    om.set_position_expectation(supervisor.expected_positions)
    await om.start()
    await supervisor.start()
    world = FakeWorld(
        db_path=db_path,
        db_engine=db_engine,
        sessionmaker=sessionmaker,
        scheduler=scheduler,
        market=market,
        settings=the_settings,
        broker=None,  # type: ignore[arg-type]
        om=om,
        supervisor=supervisor,
        engine=gate,
        fees=fees,
        alerts=alerts,
        risk=risk,
        specs=[spec],
        adapter=adapter,
    )
    await world.settle()
    return world


async def close_fake_world(world: FakeWorld) -> None:
    await world.supervisor.stop()
    await world.om.stop()
    await world.db_engine.dispose()


def _exists(path: Path) -> bool:
    return path.exists()


async def crash_world(world: GridWorld) -> None:
    """Drop the world as a crash would: no clean shutdown, nothing written, nothing cancelled.
    The database file stays; build a new world on it (``create=False``) to restart."""
    for runner in world.supervisor.runners():
        runner.abandon()
    om = world.om
    om.resolver.stop()
    om.reconciler.stop()
    om.keeper.stop()
    for task in list(om._tasks):
        task.cancel()
    for task in list(om._send_tasks):
        task.cancel()
    for worker in om.workers().values():
        await worker.stop()
    om._started = False
    om._stopping = True
    for adapter in om.trading_adapters().values():
        adapter.set_reconnect_listener(None)
    # The paper venue commits before it emits, so stopping its workers loses nothing stored.
    await world.broker.stop()
    await asyncio.sleep(0)
    await world.db_engine.dispose()


# --------------------------------------------------------------------------- a fake supervisor


class FakeSupervisor:
    """A scripted stand-in for ``GridSupervisor`` (the control layer's tests).

    Set ``enable_results[grid_id]``, ``gates[grid_id]`` (a refusal sentence), ``facts[(grid_id,
    epoch, rung)]``, ``summary_by_id``, ``expected[(venue, account)]``, ``mismatch[grid_id]``,
    ``busy`` (grid ids answering ``GridBusy``). Calls are recorded in ``calls``."""

    def __init__(self) -> None:
        self.enable_results: dict[int, EnableResult] = {}
        self.armed_results: dict[int, EnableResult] = {}
        self.gates: dict[int, str] = {}
        self.facts: dict[tuple[int, int | None, int | None], RungFacts] = {}
        self.summary_by_id: dict[int, GridRuntimeSummary] = {}
        self.expected: dict[tuple[VenueId, str], dict[str, Decimal | None]] = {}
        self.mismatch: dict[int, str] = {}
        self.busy: set[int] = set()
        self.exposure_value: GridExposure = GridExposure({})
        self.counter_value = SupervisorCounters(0, 0, 0, 0)
        self.delete_checks: dict[int, DeleteCheck] = {}
        self.rearm: list[GridRearmFacts] = []
        self.calls: list[tuple[str, Any]] = []
        self.read_only = False

    async def start(self) -> None:
        self.calls.append(("start", None))

    async def stop(self) -> None:
        self.calls.append(("stop", None))

    async def enable(self, grid_id: int) -> EnableResult:
        self.calls.append(("enable", grid_id))
        return self.enable_results.get(grid_id, EnableResult(True, RunnerMode.OBSERVE))

    async def disable(self, grid_id: int, *, reason: str) -> None:
        self.calls.append(("disable", grid_id))

    @asynccontextmanager
    async def reload_guard(self, grid_id: int) -> AsyncIterator[None]:
        if grid_id in self.busy:
            raise GridBusy(f"Grid {grid_id} is switching off; save again once it has finished.")
        yield

    async def reload(self, grid_id: int, record: Any) -> None:
        self.calls.append(("reload", grid_id))

    def on_engine_armed(self) -> dict[int, EnableResult]:
        self.calls.append(("armed", None))
        return dict(self.armed_results)

    async def on_engine_disarm(self) -> None:
        self.calls.append(("disarm", None))

    def halt_for_kill(self) -> None:
        self.calls.append(("kill", None))

    def grid_gate(self, owner: OrderOwner) -> str | None:
        return self.gates.get(owner.grid_id) if owner.grid_id is not None else "no grid"

    def rung_facts(self, owner: OrderOwner) -> RungFacts | None:
        if owner.grid_id is None:
            return None
        return self.facts.get((owner.grid_id, owner.ladder_epoch, owner.rung_index))

    def exposure(self) -> GridExposure:
        return self.exposure_value

    def expected_positions(self, venue: VenueId, account: str) -> Mapping[str, Decimal | None]:
        return dict(self.expected.get((VenueId(venue), account), {}))

    def blocking_mismatch(self, grid_id: int) -> str | None:
        return self.mismatch.get(grid_id)

    def summaries(self) -> dict[int, GridRuntimeSummary]:
        return dict(self.summary_by_id)

    def detail(self, grid_id: int) -> GridRuntimeDetail:
        summary = self.summary_by_id.get(grid_id, empty_summary())
        return GridRuntimeDetail(
            grid_id=grid_id, summary=summary, rungs=(), carry_over=(), orders=(), fills=()
        )

    def counters(self) -> SupervisorCounters:
        return self.counter_value

    def arm_check(self, grid_id: int) -> EnableResult:
        return self.enable_results.get(grid_id, EnableResult(True, None))

    def delete_check(self, grid_id: int) -> DeleteCheck:
        return self.delete_checks.get(grid_id, DeleteCheck(grid_id, False, 0, False, D(0), "SOL"))

    async def reset_inventory(self, venue: VenueId | None) -> None:
        self.calls.append(("reset_inventory", venue))

    async def adopt_position(self, grid_id: int) -> None:
        self.calls.append(("adopt", grid_id))

    def rearm_facts(self) -> list[GridRearmFacts]:
        return list(self.rearm)

    async def forget(self, grid_id: int) -> None:
        self.calls.append(("forget", grid_id))


def summary(**changes: Any) -> GridRuntimeSummary:
    """A summary for fixtures: ``empty_summary`` with some fields changed."""
    base = empty_summary(status=changes.pop("status", GridStatus.STOPPED))
    return base.model_copy(update=changes)


# --------------------------------------------------------------------------- scenario helpers


async def save_settings(
    world: GridWorld, grid_id: int, config: GridConfig, *, max_s: float = 30.0
) -> GridRecord:
    """Save new settings the way ``PUT /api/grids/{id}`` does (§9.10): ``update_grid`` and,
    for a switched-on grid, ``supervisor.reload``, both inside ``reload_guard``."""

    async def save() -> GridRecord:
        async with world.supervisor.reload_guard(grid_id):
            record = await get_grid(world.sessionmaker, grid_id)
            saved = await update_grid(
                world.sessionmaker, grid_id, record.revision, config, world.now
            )
            if saved.enabled:
                await world.supervisor.reload(grid_id, saved)
            return saved

    result: GridRecord = await world.wait(
        asyncio.get_running_loop().create_task(save()), max_s=max_s
    )
    return result


def set_rules(world: GridWorld, spec: MarketSpec | None = None, **changes: str) -> MarketSpec:
    """The venue changes a market's rules (tick, lot, minimums): the replay market serves the
    new ``MarketMeta`` from now on. Returns the new spec (pass the old one back to undo)."""
    base = world.spec(spec)
    new = dataclasses.replace(base, **changes)
    world.market.add_tape(synthetic_header(new, "rules changed"))
    return new


@contextmanager
def rules_unavailable(world: GridWorld) -> Iterator[None]:
    """The market data hub cannot give the market's rules (``market_meta`` raises)."""
    original = world.market.market_meta

    def refuse(venue: VenueId, symbol: str) -> Any:
        raise RuntimeError("The market's rules are not loaded yet.")

    world.market.market_meta = refuse  # type: ignore[method-assign]
    try:
        yield
    finally:
        world.market.market_meta = original  # type: ignore[method-assign]


def record_modes(runner: GridRunner) -> list[tuple[RunnerMode, RunnerMode]]:
    """Every mode change of ``runner`` from now on, as (old, new)."""
    seen: list[tuple[RunnerMode, RunnerMode]] = []
    original = runner._on_mode_changed

    def spy(old: RunnerMode, new: RunnerMode) -> None:
        seen.append((old, new))
        original(old, new)

    runner._on_mode_changed = spy  # type: ignore[method-assign]
    return seen


def later(seconds: float) -> timedelta:
    return timedelta(seconds=seconds)


__all__ = [
    "GRID_BN_SOL",
    "GRID_HL_BTC",
    "GRID_SOL",
    "BrokerAccounts",
    "FakeEngine",
    "FakeFees",
    "FakeSupervisor",
    "FakeWorld",
    "FixedAccounts",
    "GridWorld",
    "OrderState",
    "build_fake_world",
    "build_world",
    "close_fake_world",
    "crash_world",
    "engine_permit",
    "later",
    "record_modes",
    "rules_unavailable",
    "save_settings",
    "set_rules",
    "sol_grid_config",
    "summary",
]
