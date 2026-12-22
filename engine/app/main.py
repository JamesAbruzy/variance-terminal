"""Application factory.

Run with:  uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-proxy-headers

(--no-proxy-headers in dev: otherwise uvicorn believes any X-Forwarded-For header that arrives
from 127.0.0.1, which the Vite proxy passes through. The Docker image keeps proxy headers on
because nginx overwrites that header.)

There is deliberately no module-level ``app`` object: importing this module reads no
environment, and tests build apps with their own settings, a fake clock and a fast heartbeat.
Run exactly ONE uvicorn process (no ``--workers``): the arm switch, the login throttle and the
WebSocket feed live in this process's memory.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
from fastapi import FastAPI
from fastapi.encoders import ENCODERS_BY_TYPE
from fastapi.telemetry import TelemetryConfig
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__
from app.alerts.service import AlertService
from app.api import auth as auth_api
from app.api import engine as engine_api
from app.api import grids as grids_api
from app.api import health as health_api
from app.api import market as market_api
from app.api import system as system_api
from app.api import trading as trading_api
from app.api import venues as venues_api
from app.api import ws as ws_api
from app.auth.origin import OriginCheckMiddleware
from app.auth.passwords import is_argon2id_hash
from app.auth.sessions import password_fingerprint, session_cookie_name
from app.auth.throttle import LoginThrottle
from app.core.clock import utc_now
from app.core.config import AppEnv, Settings, TradingMode, get_settings
from app.core.errors import is_database_error, migrate_command, register_exception_handlers
from app.core.log import configure_logging
from app.core.scheduler import LoopScheduler, Scheduler
from app.db.event_log import log_event
from app.db.session import ensure_sqlite_dir, make_engine, make_sessionmaker
from app.domain.enums import VenueId
from app.domain.types import decimal_to_plain_str
from app.engine.control import (
    EngineConfig,
    EngineController,
    EngineGateView,
    PaperAccountsView,
    ReadOnlySupervisor,
    SupervisorPort,
)
from app.engine.lease import MSG_LEASE_NOT_HELD, EngineLease, LeaseGuardedPaperStore
from app.engine.loop import EngineLoop
from app.engine.market_data.config import HubConfig
from app.engine.market_data.hub import MarketDataHub
from app.engine.permit import LateBound, make_paper_permit
from app.engine.risk import RiskEngine, paper_positions_value
from app.engine.runs import EngineRuns, PreviousRun
from app.engine.settings_store import EngineAccountFees, EngineSettingsStore
from app.engine.state import EngineState
from app.grid.store import count_grids
from app.orders.manager import OrderManager, OrderManagerConfig
from app.paper.broker import PaperBroker
from app.paper.config import PaperConfig
from app.paper.store import SqlPaperStore
from app.venues.base import MAIN_ACCOUNT, AdapterKey, VenueAdapter
from app.venues.factory import build_adapters
from app.venues.registry import VENUES, keys_configured

logger = logging.getLogger(__name__)

# FastAPI's built-in OpenTelemetry is switched off completely: it could export request data
# and exception messages to a collector configured purely through OTEL_* environment variables.
_TELEMETRY_OFF: TelemetryConfig = {
    "tracing": False,
    "metrics": False,
    "logs": False,
    "operation_spans": False,
    "auto_configure": False,
}

# Where to run the hash-password command. Not built from sys.executable: inside the Docker
# image that would print a container path that does not exist on the VPS host.
_HASH_COMMAND_HINT = (
    "Local: .venv\\Scripts\\python -m app.cli hash-password (from engine/; "
    "Linux/macOS: .venv/bin/python). Docker: docker compose run --rm --no-deps engine "
    "python -m app.cli hash-password."
)


def _install_decimal_encoder() -> None:
    """Backstop for D-006: make FastAPI's default encoder write a Decimal as a plain string.

    The rule is that every route declares a pydantic response_model (enforced by
    tests/test_api_routes.py). If a plain dict holding Decimals slips through anyway,
    FastAPI's ``jsonable_encoder`` would send ``Decimal("1E-8")`` as the float ``1e-08`` and
    lose digits of long numbers; with this it sends "0.00000001". It looks up
    ``ENCODERS_BY_TYPE[type(obj)]`` on every call, so replacing the entry takes effect at
    once. Process-wide and idempotent (always the same function), so building several apps
    (the tests do) is harmless. It does NOT cover a route annotated ``-> dict``: pydantic
    serialises that one itself ("1E-8"), which is why the route test is the real guard.
    """
    ENCODERS_BY_TYPE[Decimal] = decimal_to_plain_str


class NoStoreApiMiddleware:
    """Adds ``Cache-Control: no-store`` to every /api response (no caching of private data)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/api" or path.startswith("/api/")):
            await self.app(scope, receive, send)
            return

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_header)


def _password_status(settings: Settings) -> str:
    if settings.operator_password_hash is None:
        return "not configured"
    if not is_argon2id_hash(settings.operator_password_hash.get_secret_value()):
        return "INVALID (not an argon2id hash)"
    return "configured"


def _log_startup_summary(settings: Settings) -> None:
    # One line, no secrets: DB driver only (never the URL), venue IDs only (never key values).
    venues_with_keys = [spec.id.value for spec in VENUES if keys_configured(spec, settings)]
    logger.info(
        "Starting engine v%s: app_env=%s trading_mode=%s db_driver=%s operator_password=%s "
        "venues_with_keys=%s allowed_origins=%s market_data=%s venues=%s lighter_tier=%s "
        "paper_balance=%s paper_latency_ms=%s reconcile_s=%s",
        __version__,
        settings.app_env.value,
        settings.trading_mode.value,
        settings.database_driver,
        _password_status(settings),
        venues_with_keys or "none",
        ",".join(settings.allowed_origins) or "none",
        "on" if settings.market_data_enabled else "off",
        ",".join(venue.value for venue in settings.market_data_venues) or "none",
        settings.lighter_account_tier.value,
        decimal_to_plain_str(settings.paper_starting_balance),
        settings.paper_latency_ms,
        settings.reconcile_interval_s,
    )
    if settings.operator_password_hash is None:
        logger.warning(
            "OPERATOR_PASSWORD_HASH is not set: login returns 503. Create it with the "
            "hash-password command and put the printed line in .env. %s",
            _HASH_COMMAND_HINT,
        )
    elif not is_argon2id_hash(settings.operator_password_hash.get_secret_value()):
        logger.warning(
            "OPERATOR_PASSWORD_HASH is not a valid argon2id hash: login returns 503. Most likely "
            "cause: it is not wrapped in single quotes in .env (OPERATOR_PASSWORD_HASH='...'); "
            "unquoted or double-quoted, Docker Compose replaces every $name in it with an empty "
            "string. Otherwise, regenerate it with the hash-password command. %s",
            _HASH_COMMAND_HINT,
        )
    if settings.trading_mode == TradingMode.LIVE:
        logger.warning(
            "TRADING_MODE=live, but live trading is not implemented yet (Phase 5). "
            "No orders are placed in this version, and arming is refused."
        )


# One table of every migration that added tables: a database missing any of them is behind
# this engine (for example a Phase 3 database after pulling Phase 4: README's upgrade step was
# skipped). Without the hint the engine would start with no paper venue and the operator would
# only see refusals that seem unrelated to the database.
_SCHEMA_TABLES: tuple[str, ...] = (
    "sessions",  # 0001 (Phase 1)
    "grids",  # 0003 (Phase 3)
    "engine_runs",  # 0004 (Phase 4): the engine runs and settings
    "orders",  # 0004: the order manager
    "paper_accounts",  # 0004: the paper venues
)


async def _warn_if_schema_missing(app: FastAPI) -> bool:
    """Friendly hint for a fresh checkout where the migrations were never run, or a database
    that is behind this engine's migrations. Returns True when tables are missing."""
    try:
        async with app.state.db_engine.connect() as conn:
            present = await conn.run_sync(
                lambda sync: {name for name in _SCHEMA_TABLES if inspect(sync).has_table(name)}
            )
    except Exception as exc:
        logger.error("Cannot reach the database (%s)", type(exc).__name__)
        return False
    missing = [name for name in _SCHEMA_TABLES if name not in present]
    if not missing:
        return False
    # migrate_command() names the Python running this engine (in local dev: the venv's) in a
    # form that pastes into PowerShell as is. A bare "python" may be a system Python without
    # alembic. (Docker never gets here: the image runs the migrations first.)
    if "sessions" in missing:
        logger.error("Database tables are missing. Run from engine/: %s", migrate_command())
    else:
        logger.error(
            "The database is behind this engine: tables %s are missing, so the paper engine "
            "cannot start and arming is refused. Run from engine/: %s",
            ", ".join(missing),
            migrate_command(),
        )
    return True


def _start_error(what: str, exc: BaseException) -> str:
    """The sentence the arm refusal shows (``MSG_START_FAILED``) for a part of the engine that
    did not start; the type name only (a database error's text can echo stored values)."""
    if is_database_error(exc):
        return (
            f"{what}: the database is unreachable or not migrated ({type(exc).__name__}); "
            "run alembic upgrade head from engine/ with the engine's virtualenv Python, "
            "see README"
        )
    return f"{what} ({type(exc).__name__})"


async def _count_saved_grids(app: FastAPI) -> None:
    """``grids_total`` on the status strip starts as the number of saved grids. A failure
    (for example the grids table is missing) logs one line and leaves it at 0."""
    try:
        app.state.engine_state.grids_total = await count_grids(app.state.sessionmaker)
    except Exception as exc:
        logger.error(
            "Could not count the saved grids (%s); grids_total stays 0", type(exc).__name__
        )


@dataclass(frozen=True)
class SupervisorDeps:
    """What the grid supervisor is built from (``create_app(supervisor_factory=...)``)."""

    om: OrderManager
    market: MarketDataHub
    paper: PaperBroker | None
    sessionmaker: async_sessionmaker[AsyncSession]
    clock: Callable[[], datetime]
    scheduler: Scheduler
    settings: Settings
    state: EngineState
    lease_held: Callable[[], bool]
    alerts: AlertService
    store: EngineSettingsStore


SupervisorFactory = Callable[[SupervisorDeps], SupervisorPort]
LeaseFactory = Callable[[Settings, AsyncEngine], EngineLease]


def _default_lease(settings: Settings, engine: AsyncEngine) -> EngineLease:
    return EngineLease(settings.database_url, engine=engine)


def build_grid_supervisor(deps: SupervisorDeps) -> SupervisorPort:
    """The grid runner's ``GridSupervisor`` (§9.2). Without the trading lease it is read-only
    (no paper broker, the engine gate reports no lease). If the runner package is not installed
    at all, a ``ReadOnlySupervisor`` stands in: grids then cannot be switched on (fail closed)."""
    try:
        from app.strategies.grid.supervisor import GridSupervisor
    except ModuleNotFoundError as exc:
        if not (exc.name or "").startswith("app.strategies"):
            raise
        logger.error(
            "The grid runner (app.strategies.grid) is not installed: grids cannot run in this "
            "engine."
        )
        return ReadOnlySupervisor(
            reason="The grid runner is not installed in this engine.",
            sessionmaker=deps.sessionmaker,
            clock=deps.clock,
            om=deps.om,
        )
    supervisor: Any = GridSupervisor(
        om=deps.om,
        market=deps.market,
        paper=deps.paper,
        accounts=PaperAccountsView(deps.paper),
        sessionmaker=deps.sessionmaker,
        clock=deps.clock,
        scheduler=deps.scheduler,
        settings=deps.settings,
        engine=EngineGateView(deps.state, deps.lease_held),
        alerts=deps.alerts,
        fees=EngineAccountFees(deps.settings, deps.store),
    )
    return supervisor


def _market_usage(hub: MarketDataHub) -> Callable[[VenueId, str], int | None]:
    """What market data used of a venue's shared REST budget (the order gate leaves it to
    them, §6.10): limit − remaining of the hub's last budget reading; None when unknown."""

    def usage(venue: VenueId, window: str) -> int | None:
        budget = hub.rest_budget(venue)
        if budget is None:
            return None
        return max(0, budget.limit - budget.remaining)

    return usage


def create_app(
    settings: Settings | None = None,
    *,
    clock: Callable[[], datetime] | None = None,
    heartbeat_interval_s: float = 1.0,
    session_recheck_s: float = 10.0,
    adapter_factory: Callable[[Settings], dict[AdapterKey, VenueAdapter]] | None = None,
    hub_config: HubConfig | None = None,
    paper_config: PaperConfig | None = None,
    scheduler: Scheduler | None = None,
    discord_transport: httpx2.AsyncBaseTransport | None = None,
    engine_config: EngineConfig | None = None,
    lease_factory: LeaseFactory | None = None,
    supervisor_factory: SupervisorFactory | None = None,
) -> FastAPI:
    settings = settings if settings is not None else get_settings()
    clock = clock if clock is not None else utc_now
    # Tests pass fake adapters; the default builds the real ones (no I/O until the hub starts).
    make_adapters = adapter_factory if adapter_factory is not None else build_adapters
    make_lease = lease_factory if lease_factory is not None else _default_lease
    make_supervisor = (
        supervisor_factory if supervisor_factory is not None else build_grid_supervisor
    )
    _install_decimal_encoder()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # --- startup ---
        configure_logging(settings.log_level.value)
        _log_startup_summary(settings)
        ensure_sqlite_dir(settings.database_url)
        db_engine = make_engine(settings.database_url)
        app.state.db_engine = db_engine
        app.state.sessionmaker = make_sessionmaker(db_engine)
        sessionmaker = app.state.sessionmaker
        await _warn_if_schema_missing(app)
        now = clock()
        # Safety rule 1: every start is DISARMED (EngineState cannot be built armed).
        state = EngineState.create(settings.trading_mode, now)
        app.state.engine_state = state
        await _count_saved_grids(app)
        # (venue, account) -> adapter: each venue's "main" account, no I/O, no trading permit
        app.state.adapters = make_adapters(settings)
        app.state.throttle = LoginThrottle(
            settings.login_max_failures, timedelta(minutes=settings.login_window_minutes)
        )
        # One password check at a time (see app.api.auth.login): the throttle count stays exact
        # under parallel requests, and argon2's memory is capped at one 64 MiB check.
        app.state.login_lock = asyncio.Lock()
        await log_event(
            sessionmaker,
            "info",
            "engine",
            f"Engine started (DISARMED, mode={settings.trading_mode.value}, version={__version__})",
            now=now,
        )
        # Market data (Phase 2, read-only). start() returns at once: the app serves requests
        # while the venues connect, and a venue that fails to connect only shows as "error".
        hub = MarketDataHub(
            app.state.adapters,
            settings=settings,
            clock=clock,
            engine_state=state,
            sessionmaker=sessionmaker,
            config=hub_config,
        )
        app.state.market_data = hub
        await hub.start()
        sched: Scheduler = scheduler if scheduler is not None else LoopScheduler(clock)

        # --- Phase 4: the paper engine (contract §10.12) ---
        # 1. The trading lease, before any trading component: without it, market data only.
        lease = make_lease(settings, db_engine)
        held = await lease.acquire()
        state.set_lease(held)
        app.state.lease = lease
        if not held:
            logger.error(MSG_LEASE_NOT_HELD)
            await log_event(sessionmaker, "error", "engine", MSG_LEASE_NOT_HELD, now=now)

        def lease_ok() -> bool:
            return lease.held and state.lease_held

        # 2. This run's row (and the previous run), and the settings changed from the UI.
        runs = EngineRuns(sessionmaker)
        previous: PreviousRun | None = None
        run_record_error: str | None = None
        try:
            previous = await runs.begin(
                now, lease_held=held, version=__version__, mode=settings.trading_mode
            )
        except Exception as exc:
            # Fail closed (review fix, round 2): arming is refused until this run's row exists
            # and the previous run was read (the engine loop retries every 10 s), and every
            # intent write inserts the row first or raises (then it is retried and alerted).
            # previous stays None, so this start resumes nothing and re-arm stays disarmed.
            logger.error(
                "Could not record this engine run (%s): arming is refused until it is recorded "
                "(retried every 10 s). The previous run could not be checked for an unfinished "
                "kill switch or disarm, so none was resumed; re-arm after restart stays "
                "disarmed for this start.",
                type(exc).__name__,
            )
            run_record_error = _start_error("engine_runs", exc)
        store = EngineSettingsStore(sessionmaker, clock)
        await store.load()
        # 3. Alerts (event log, and Discord when a webhook is set).
        alerts = AlertService(
            settings=settings,
            store=store,
            clock=clock,
            mode=settings.trading_mode,
            sessionmaker=sessionmaker,
            transport=discord_transport,
        )
        await alerts.start()
        # 4. The paper venues: only with the lease, in PAPER mode, with market data on. Their
        # adapters get the engine's PaperPermit; its order-manager and grid callables are
        # bound below, once those exist (until then it refuses: "still starting").
        active_call: LateBound[bool] = LateBound("active_call")
        grid_gate: LateBound[str | None] = LateBound("grid_gate")
        broker: PaperBroker | None = None
        broker_error: str | None = None  # why the paper venues did not start (arming says it)
        trading_adapters: dict[AdapterKey, VenueAdapter] = {}
        if (
            held
            and settings.trading_mode == TradingMode.PAPER
            and settings.market_data_enabled
            and hub.venues
        ):
            broker = PaperBroker(
                settings=settings,
                config=paper_config or PaperConfig.from_settings(settings),
                market=hub,
                sessionmaker=sessionmaker,
                clock=clock,
                scheduler=sched,
                alerts=alerts,
                # Every paper write and reload needs the lease: a lost lease halts the venue.
                store=LeaseGuardedPaperStore(SqlPaperStore(sessionmaker), lease_ok),
            )
            try:
                await broker.start()
            except Exception as exc:
                # Fail closed and say why: arming then names this start error (with the
                # migrate hint for a database error) instead of "market data is off".
                if is_database_error(exc):
                    logger.error(
                        "The paper venues could not start (%s): this engine cannot trade. Is "
                        "the database migrated? Run from engine/: %s",
                        type(exc).__name__,
                        migrate_command(),
                    )
                else:
                    logger.exception("The paper venues could not start: this engine cannot trade")
                broker_error = _start_error("the paper venues could not start", exc)
                broker = None
            if broker is not None:
                permit = make_paper_permit(
                    state, lease_held=lease_ok, active_call=active_call, grid_gate=grid_gate
                )
                for venue in broker.venues:
                    trading_adapters[(venue, MAIN_ACCOUNT)] = broker.adapter(
                        venue, MAIN_ACCOUNT, trading_permit=permit
                    )
        # 5. Risk, the order manager, the grid supervisor, and the late bindings.
        risk = RiskEngine(
            settings=settings,
            state=state,
            market=hub,
            lease_held=lease_ok,
            # Check 16 also counts every paper position, owned by a grid or not.
            positions_value=paper_positions_value(broker) if broker is not None else None,
        )
        om = OrderManager(
            adapters=trading_adapters,
            sessionmaker=sessionmaker,
            clock=clock,
            scheduler=sched,
            mode=settings.trading_mode,
            risk=risk,
            alerts=alerts,
            config=OrderManagerConfig(reconcile_interval_s=float(settings.reconcile_interval_s)),
            lighter_tier=settings.lighter_account_tier,
            market_usage=_market_usage(hub),
        )
        deps = SupervisorDeps(
            om=om,
            market=hub,
            paper=broker,
            sessionmaker=sessionmaker,
            clock=clock,
            scheduler=sched,
            settings=settings,
            state=state,
            lease_held=lease_ok,
            alerts=alerts,
            store=store,
        )
        supervisor = make_supervisor(deps)
        risk.bind(om, supervisor)
        om.set_position_expectation(supervisor.expected_positions)
        active_call.bind(om.is_active_call)
        grid_gate.bind(supervisor.grid_gate)
        controller = EngineController(
            settings=settings,
            state=state,
            lease=lease,
            runs=runs,
            store=store,
            alerts=alerts,
            om=om,
            supervisor=supervisor,
            broker=broker,
            market=hub,
            sessionmaker=sessionmaker,
            clock=clock,
            scheduler=sched,
            previous=previous,
            config=engine_config,
        )
        controller.startup_error = broker_error  # None when the paper venues started
        controller.run_record_error = run_record_error  # None when runs.begin() worked
        om.add_listener(controller)
        hub.add_connection_listener(controller.on_venue_connection)
        engine_loop = EngineLoop(
            state=state,
            om=om,
            supervisor=supervisor,
            controller=controller,
            sessionmaker=sessionmaker,
            clock=clock,
            scheduler=sched,
            interval_s=controller.config.loop_interval_s,
            alive_every=controller.config.alive_every,
        )
        controller.engine_loop = engine_loop
        app.state.orders = om
        app.state.paper = broker
        app.state.supervisor = supervisor
        app.state.risk = risk
        app.state.alerts = alerts
        app.state.engine_control = controller
        app.state.engine_runs = runs
        app.state.engine_settings = store
        app.state.engine_loop = engine_loop
        # 6. Start: the previous run's facts first (the runners overwrite them), then the order
        # manager (boot reconciliation in the background), the runners, and the controller
        # (the engine loop, the boot resume of an unfinished kill or disarm, then re-arm).
        await controller.load_boot_facts()
        try:
            await om.start()
            controller.after_order_manager_start()
            await supervisor.start()
        except Exception as exc:
            # Fail closed: the engine keeps serving market data, but nothing can arm. A
            # database error is logged by type name only (its text can echo stored values).
            if is_database_error(exc):
                logger.error(
                    "The trading engine did not start completely (%s): is the database "
                    "migrated? Run from engine/: %s",
                    type(exc).__name__,
                    migrate_command(),
                )
            else:
                logger.exception("The trading engine did not start completely")
            controller.startup_error = _start_error("the trading engine did not start", exc)
        await controller.start()
        try:
            yield
        finally:
            # --- shutdown (best effort: one failing step must not skip the others). Nothing
            # here cancels an order: resting orders outlive the process (D-103).
            # The engine run's final record comes right after the controller stopped (its
            # last attempt at any unsaved kill or disarm intent): from then on the arm and kill
            # state cannot change, and its alert (if even that record fails) is still sent by
            # the alert service, which stops later.
            steps: list[tuple[str, Callable[[], Any]]] = [
                ("the engine controller", controller.stop),
                ("the engine run", lambda: controller.record_run_end(clock())),
                ("the grid supervisor", supervisor.stop),
                ("the order manager", om.stop),
            ]
            if broker is not None:
                steps.append(("the paper venues", broker.stop))
            steps.append(("the alerts", lambda: alerts.stop(2.0)))
            steps.append(("the trading lease", lease.release))
            for what, step in steps:
                try:
                    await step()
                except Exception as exc:
                    logger.error("Stopping %s failed (%s)", what, type(exc).__name__)
            try:
                await hub.stop()
            except Exception as exc:
                logger.error("Stopping market data failed (%s)", type(exc).__name__)
            # close() is idempotent, so adapters the hub already closed are fine here.
            for (venue_id, account), adapter in app.state.adapters.items():
                try:
                    await adapter.close()
                except Exception as exc:
                    logger.error(
                        "Closing adapter %s/%s failed (%s)", venue_id, account, type(exc).__name__
                    )
            await log_event(sessionmaker, "info", "engine", "Engine stopped", now=clock())
            await db_engine.dispose()

    dev = settings.app_env == AppEnv.DEV
    app = FastAPI(
        title="Terminal engine",
        version=__version__,
        lifespan=lifespan,
        # No Swagger UI page, not even in dev: FastAPI's page loads an unpinned script from a
        # CDN (swagger-ui-dist@5, no integrity hash) into the engine's own origin, outside the
        # exact-pin policy (DECISIONS D-007). The raw schema stays available in dev for tools.
        docs_url=None,
        openapi_url="/api/openapi.json" if dev else None,
        redoc_url=None,
        telemetry=_TELEMETRY_OFF,
    )
    app.state.settings = settings
    app.state.clock = clock
    # tt_session (prod) or tt_session_dev (dev): see app.auth.sessions.session_cookie_name.
    app.state.session_cookie = session_cookie_name(settings.app_env)
    # Sessions remember which password hash they were made under; changing the hash in .env
    # (and restarting) signs out every older session (app.auth.sessions).
    secret = settings.operator_password_hash
    app.state.pw_fingerprint = password_fingerprint(
        secret.get_secret_value() if secret is not None else None
    )
    app.state.ws_heartbeat_interval_s = heartbeat_interval_s
    app.state.ws_session_recheck_s = session_recheck_s

    register_exception_handlers(app)
    # add_middleware wraps from the inside out: the last one added runs first. NoStore runs
    # outermost so even the origin check's 403 gets the no-store header.
    app.add_middleware(OriginCheckMiddleware, allowed_origins=settings.allowed_origins)
    app.add_middleware(NoStoreApiMiddleware)

    # Every HTTP route declares a pydantic response_model (or is a body-less 204 Response):
    # without one, FastAPI's default encoder would send a bare Decimal as a JSON float
    # ("1e-08", precision lost), breaking D-006. tests/test_api_routes.py enforces this for
    # every route; _install_decimal_encoder above is only the backstop.
    app.include_router(health_api.router)
    app.include_router(auth_api.router)
    app.include_router(system_api.router)
    app.include_router(venues_api.router)
    app.include_router(market_api.router)
    app.include_router(grids_api.router)
    app.include_router(engine_api.router)
    app.include_router(engine_api.kill_router)
    app.include_router(trading_api.router)
    app.include_router(ws_api.router)
    return app
