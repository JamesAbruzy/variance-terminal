"""Fakes for the control layer's tests (CONTROL, Phase 4 contract §10): a scriptable grid
supervisor, a market view, a lease, an alert sink with a Discord status, and ``build_control``,
which wires a real ``EngineController`` to a real ``OrderManager`` (with the order manager's
fake trading adapter) on a temporary SQLite file and a virtual clock. No network.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from helpers import sqlite_url
from orders_fakes import (
    T0,
    FakeTradingAdapter,
    OrderEnv,
    PermissiveRisk,
    build_order_manager,
)

from app.alerts.service import DiscordStatus
from app.core.config import Settings
from app.domain.enums import MarketType, TradingMode, VenueId
from app.domain.models import BookLevel, Candle, OrderBook, Ticker
from app.engine.control import EngineConfig, EngineController
from app.engine.runs import EngineRuns, PreviousRun
from app.engine.settings_store import EngineSettingsStore
from app.engine.state import EngineState
from app.orders.manager import OrderManagerConfig
from app.orders.types import OrderOwner
from app.strategies.grid.status import RunnerMode
from app.strategies.grid.supervisor import GridExposure, GridExposureEntry, RungFacts

D = Decimal
LIGHTER = VenueId.LIGHTER
QUIET = OrderManagerConfig(reconcile_interval_s=100_000)
FAST = EngineConfig(
    disarm_wait_s=30.0,
    disarm_poll_s=0.25,
    intent_write_timeout_s=2.0,
    intent_retry_s=1.0,
    rearm_ready_wait_s=60.0,
    rearm_poll_s=1.0,
)


# --------------------------------------------------------------------------- the supervisor


@dataclass(frozen=True)
class FakeEnableResult:
    ok: bool
    mode: Any = None
    reasons: tuple[str, ...] = ()
    issues: tuple[Any, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class FakeCounters:
    running: int = 0
    enabled: int = 0
    parked_exits: int = 0
    settling: int = 0


@dataclass
class FakeSummary:
    """The few summary fields the control layer reads (the API tests use real models)."""

    inventory_size: Decimal = field(default_factory=lambda: D("0"))
    settling_rungs: int = 0
    bids_live: int = 0
    open_orders: int = 0
    stop_price: Decimal | None = None
    stop_state: str = "none"
    cycles: int = 0
    realised_pnl_usd: Decimal = field(default_factory=lambda: D("0"))
    mode: str = "observe"


class GridBusy(Exception):
    """Named like the runner's: the API recognises it by name."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FakeSupervisor:
    """A scriptable ``SupervisorPort``."""

    def __init__(self) -> None:
        self.gate: Callable[[OrderOwner], str | None] = lambda owner: None
        self.facts: dict[tuple[int | None, int | None, int | None], RungFacts] = {}
        self.default_facts: RungFacts | None = None
        self.inventory_value = D("0")
        self.unsettled_buy_cost = D("0")  # bought, not yet applied (risk check 16)
        self.summary_map: dict[int, Any] = {}
        self.expected: dict[tuple[VenueId, str], dict[str, Decimal | None]] = {}
        self.enable_results: dict[int, Any] = {}
        self.armed_report: dict[int, Any] = {}
        self.counters_value = FakeCounters()
        self.busy: set[int] = set()
        self.calls: list[str] = []
        self.reloaded: list[int] = []
        self.disabled: list[int] = []
        self.adopt_error: Exception | None = None
        self.started = False
        self.on_armed_hook: Callable[[], None] | None = None

    async def start(self) -> None:
        self.started = True
        self.calls.append("start")

    async def stop(self) -> None:
        self.calls.append("stop")

    async def enable(self, grid_id: int) -> Any:
        self.calls.append(f"enable:{grid_id}")
        return self.enable_results.get(grid_id, FakeEnableResult(ok=True, mode="observe"))

    async def disable(self, grid_id: int, *, reason: str) -> None:
        self.calls.append(f"disable:{grid_id}")
        self.disabled.append(grid_id)

    @asynccontextmanager
    async def reload_guard(self, grid_id: int) -> AsyncIterator[None]:
        if grid_id in self.busy:
            raise GridBusy("finishing its stop loss")
        yield

    async def reload(self, grid_id: int, record: Any) -> None:
        self.reloaded.append(grid_id)

    def on_engine_armed(self) -> Mapping[int, Any]:
        self.calls.append("armed")
        if self.on_armed_hook is not None:
            self.on_armed_hook()
        return dict(self.armed_report)

    async def on_engine_disarm(self) -> None:
        self.calls.append("disarm")

    def halt_for_kill(self) -> None:
        self.calls.append("halt_for_kill")

    def grid_gate(self, owner: OrderOwner) -> str | None:
        return self.gate(owner)

    def rung_facts(self, owner: OrderOwner) -> Any:
        key = (owner.grid_id, owner.ladder_epoch, owner.rung_index)
        return self.facts.get(key, self.default_facts)

    def exposure(self) -> Any:
        entry = GridExposureEntry(
            grid_id=99,
            venue=LIGHTER,
            account="main",
            symbol="SOL-PERP",
            held_cost=self.inventory_value,
            unsettled_buy_cost=self.unsettled_buy_cost,
            inventory_value=self.inventory_value,
            position_cap=D("0"),
        )
        return GridExposure({99: entry})

    def expected_positions(self, venue: VenueId, account: str) -> Mapping[str, Decimal | None]:
        return self.expected.get((VenueId(venue), account), {})

    def blocking_mismatch(self, grid_id: int) -> str | None:
        return None

    def summaries(self) -> Mapping[int, Any]:
        return dict(self.summary_map)

    def detail(self, grid_id: int) -> Any:
        raise LookupError(grid_id)

    def counters(self) -> Any:
        return self.counters_value

    async def reset_inventory(self, venue: VenueId | None) -> None:
        self.calls.append(f"reset_inventory:{venue}")

    async def adopt_position(self, grid_id: int) -> None:
        self.calls.append(f"adopt:{grid_id}")
        if self.adopt_error is not None:
            raise self.adopt_error


def facts(
    *,
    grid_id: int = 1,
    venue: VenueId = LIGHTER,
    symbol: str = "SOL-PERP",
    market_type: MarketType = MarketType.PERP,
    epoch: int = 0,
    rung_price: str | None = "100.00",
    rung_size: str | None = "0.200",
    tp_price: str | None = "101.00",
    lot_floor: str | None = None,
    held: str = "0",
    settling: bool = False,
    open_qty: str = "0",
    rest_cap: int | None = None,
    cushion: str = "0",
    position_cap: str = "1000",
    held_cost: str = "0",
    unsettled_buy_cost: str = "0",
) -> RungFacts:
    """The runner's own ``RungFacts`` (what ``supervisor.rung_facts`` returns)."""
    return RungFacts(
        grid_id=grid_id,
        venue=venue,
        account="main",
        symbol=symbol,
        market_type=market_type,
        mode=RunnerMode.ACTIVE,
        current_epoch=epoch,
        epoch=epoch,
        index=0,
        known=rung_price is not None,
        carry_over=False,
        price=None if rung_price is None else D(rung_price),
        size=None if rung_size is None else D(rung_size),
        tp_price=None if tp_price is None else D(tp_price),
        lot_floor=None if lot_floor is None else D(lot_floor),
        held=D(held),
        settling=settling,
        live_client_ids=(),
        grid_open_qty=D(open_qty),
        rest_cap=rest_cap,
        position_cap=D(position_cap),
        held_cost=D(held_cost),
        unsettled_buy_cost=D(unsettled_buy_cost),
        post_only_cushion_bps=D(cushion),
        take_profit_bps=D("100"),
    )


# --------------------------------------------------------------------------- market, lease, alerts


def book(
    venue: VenueId = LIGHTER,
    symbol: str = "SOL-PERP",
    bids: tuple[tuple[str, str], ...] = (("99.00", "5"),),
    asks: tuple[tuple[str, str], ...] = (("101.50", "5"),),
    at: datetime = T0,
) -> OrderBook:
    return OrderBook(
        venue=venue,
        symbol=symbol,
        bids=tuple(BookLevel(price=D(p), size=D(s)) for p, s in bids),
        asks=tuple(BookLevel(price=D(p), size=D(s)) for p, s in asks),
        ts=at,
        received_at=at,
    )


def candle(open_time: datetime, high: str, low: str, close: str = "100") -> Candle:
    from app.domain.enums import Timeframe

    return Candle(
        venue=LIGHTER,
        symbol="SOL-PERP",
        timeframe=Timeframe.M1,
        open_time=open_time,
        open=D(close),
        high=D(high),
        low=D(low),
        close=D(close),
        volume=D("1"),
        closed=True,
    )


class FakeMarket:
    """The parts of the market data hub the control layer and the risk engine read."""

    def __init__(self, venues: tuple[VenueId, ...] = (LIGHTER,)) -> None:
        self.venues = list(venues)
        self.books: dict[tuple[VenueId, str], OrderBook] = {}
        self.tickers: dict[tuple[VenueId, str], Ticker] = {}
        self.candle_data: dict[tuple[VenueId, str], list[Candle] | Exception] = {}
        self.metas: dict[tuple[VenueId, str], Any] = {}

    def live_book(self, venue: VenueId, symbol: str) -> OrderBook | None:
        return self.books.get((VenueId(venue), symbol))

    def live_ticker(self, venue: VenueId, symbol: str) -> Ticker | None:
        return self.tickers.get((VenueId(venue), symbol))

    def market_meta(self, venue: VenueId, symbol: str) -> Any:
        from orders_fakes import fake_meta

        return self.metas.get((VenueId(venue), symbol)) or fake_meta(VenueId(venue), symbol)

    async def candles(self, venue: VenueId, symbol: str, timeframe: Any, **_: Any) -> list[Candle]:
        data = self.candle_data.get((VenueId(venue), symbol), [])
        if isinstance(data, Exception):
            raise data
        return list(data)


class FakeLease:
    def __init__(self, held: bool = True, kind: str = "memory") -> None:
        self._held = held
        self._kind = kind
        self.check_result = True
        self.acquire_result = True
        self.released = False

    @property
    def held(self) -> bool:
        return self._held

    @property
    def kind(self) -> Any:
        return self._kind

    async def acquire(self) -> bool:
        if self.acquire_result:
            self._held = True
        return self._held

    async def check(self) -> bool:
        if not self.check_result:
            self._held = False
        return self._held

    async def release(self) -> None:
        self._held = False
        self.released = True


@dataclass(frozen=True)
class Alert:
    kind: str
    severity: str
    title: str
    detail: str
    key: str | None
    grid_id: int | None


class FakeAlerts:
    """Records alerts; reports an unconfigured Discord."""

    def __init__(self) -> None:
        self.alerts: list[Alert] = []

    def alert(
        self,
        kind: str,
        severity: Any,
        title: str,
        detail: str,
        *,
        key: str | None = None,
        grid_id: int | None = None,
    ) -> None:
        self.alerts.append(Alert(kind, str(severity), title, detail, key, grid_id))

    def kinds(self) -> list[str]:
        return [a.kind for a in self.alerts]

    def status(self) -> DiscordStatus:
        return DiscordStatus(
            configured=False, source=None, hint=None, failing=False, last_test=None
        )

    def webhook_changed(self) -> None:
        return None

    async def test(self) -> tuple[bool, str]:
        return False, "No Discord webhook is set."


# --------------------------------------------------------------------------- the environment


@dataclass
class ControlEnv:
    controller: EngineController
    state: EngineState
    orders: OrderEnv
    supervisor: FakeSupervisor
    market: FakeMarket
    lease: FakeLease
    alerts: FakeAlerts
    runs: EngineRuns
    store: EngineSettingsStore
    settings: Settings
    db_path: Path
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def om(self) -> Any:
        return self.orders.om

    @property
    def adapter(self) -> FakeTradingAdapter:
        return self.orders.adapter

    @property
    def scheduler(self) -> Any:
        return self.orders.scheduler

    async def settle(self) -> None:
        await self.orders.scheduler.settle()
        for _ in range(5):
            await asyncio.sleep(0)

    async def advance(self, seconds: float, *, step: float = 0.25) -> None:
        """Move virtual time in small steps (the controller polls)."""
        remaining = seconds
        while remaining > 1e-9:
            dt = min(step, remaining)
            await self.orders.scheduler.advance(dt)
            await self.settle()
            remaining -= dt

    async def until(self, predicate: Callable[[], bool], *, seconds: float = 60.0) -> None:
        """Advance virtual time until ``predicate()`` holds (AssertionError after ``seconds``)."""
        elapsed = 0.0
        while not predicate():
            if elapsed > seconds:
                raise AssertionError("the condition never held")
            await self.advance(0.25)
            elapsed += 0.25

    async def close(self) -> None:
        await self.controller.stop()
        await self.orders.close()


async def build_control(
    db_path: Path,
    *,
    mode: TradingMode = TradingMode.PAPER,
    lease_held: bool = True,
    market_data_enabled: bool = True,
    previous: PreviousRun | None = None,
    auto_rearm: bool = False,
    config: EngineConfig = FAST,
    start_manager: bool = True,
    risk: Any | None = None,
    supervisor: FakeSupervisor | None = None,
    market: FakeMarket | None = None,
    begin_run: bool = True,
    start_controller: bool = False,
    om_config: OrderManagerConfig = QUIET,
) -> ControlEnv:
    """A controller on a real order manager (fake trading adapter, virtual time)."""
    orders = await build_order_manager(
        db_path, config=om_config, risk=risk or PermissiveRisk(), start_manager=start_manager
    )
    orders.adapter.auto_stream = True
    scheduler = orders.scheduler
    settings = Settings(
        _env_file=None,
        database_url=sqlite_url(db_path),
        market_data_enabled=market_data_enabled,
        trading_mode=mode,
    )
    state = EngineState.create(mode, scheduler.now())
    lease = FakeLease(held=lease_held)
    state.set_lease(lease_held)
    runs = EngineRuns(orders.sessionmaker)
    if begin_run:
        await runs.begin(scheduler.now(), lease_held=lease_held, version="test", mode=mode)
    store = EngineSettingsStore(orders.sessionmaker, scheduler.now)
    await store.load()
    if auto_rearm:
        await store.set_auto_rearm(True)
    alerts = FakeAlerts()
    supervisor = supervisor or FakeSupervisor()
    market = market or FakeMarket()
    controller = EngineController(
        settings=settings,
        state=state,
        lease=lease,  # type: ignore[arg-type]
        runs=runs,
        store=store,
        alerts=alerts,  # type: ignore[arg-type]
        om=orders.om,
        supervisor=supervisor,
        broker=None,
        market=market,
        sessionmaker=orders.sessionmaker,
        clock=scheduler.now,
        scheduler=scheduler,
        previous=previous,
        config=config,
    )
    orders.om.add_listener(controller)
    env = ControlEnv(
        controller=controller,
        state=state,
        orders=orders,
        supervisor=supervisor,
        market=market,
        lease=lease,
        alerts=alerts,
        runs=runs,
        store=store,
        settings=settings,
        db_path=db_path,
    )
    if start_controller:
        await controller.load_boot_facts()
        controller.after_order_manager_start()
        await controller.start()
        await env.settle()
    return env


def previous_run(
    *,
    armed: bool = True,
    ended_ago_s: float = 60.0,
    clean: bool = True,
    kill_pending: bool = False,
    disarm_pending: bool = False,
    kill_started_at: datetime | None = None,
    last_arm_at: datetime | None = None,
    now: datetime = T0,
) -> PreviousRun:
    ended = now - timedelta(seconds=ended_ago_s)
    return PreviousRun(
        id=1,
        started_at=ended - timedelta(hours=1),
        last_alive_at=ended,
        ended_at=ended if clean else None,
        clean_shutdown=clean,
        armed=armed,
        last_arm_at=last_arm_at if last_arm_at is not None else ended - timedelta(minutes=30),
        disarm_pending=disarm_pending,
        kill_pending=kill_pending,
        kill_started_at=kill_started_at,
    )
