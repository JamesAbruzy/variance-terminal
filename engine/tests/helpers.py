"""Plain helpers and constants shared by the tests (fixtures live in conftest.py)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from sqlalchemy import create_engine
from starlette.testclient import TestClient

from app.core.config import Settings
from app.db import models  # noqa: F401 - registers tables on Base.metadata
from app.db.base import Base

ENGINE_DIR = Path(__file__).resolve().parents[1]

# Settings' real env_file, read when this module is imported (by conftest, before any fixture
# runs). The autouse fixture in conftest.py switches env_file off for every test, so a test
# that checks the configured value must use this instead of Settings.model_config.
CONFIGURED_ENV_FILE = Settings.model_config.get("env_file")

TEST_PASSWORD = "correct horse battery staple"
# Cheap parameters keep tests fast; verify() reads the parameters from the hash itself.
TEST_PASSWORD_HASH = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(TEST_PASSWORD)

ALLOWED_ORIGIN = "http://127.0.0.1:5173"  # dev: the Vite dev server
PROD_ORIGIN = "http://127.0.0.1:8080"  # prod: the SSH tunnel to nginx
# Tests run with APP_ENV=dev, whose session cookie is tt_session_dev (prod: tt_session).
SESSION_COOKIE_NAME = "tt_session_dev"
START_TIME = datetime(2026, 10, 9, 12, 0, 0, tzinfo=UTC)

# Every variable the engine reads (ARCHITECTURE.md §4).
ENGINE_ENV_VARS = (
    "APP_ENV",
    "TRADING_MODE",
    "LOG_LEVEL",
    "DATABASE_URL",
    "OPERATOR_PASSWORD_HASH",
    "SESSION_TTL_HOURS",
    "SESSION_IDLE_MINUTES",
    "LOGIN_MAX_FAILURES",
    "LOGIN_WINDOW_MINUTES",
    "COOKIE_SECURE",
    "ALLOWED_ORIGINS",
    "MARKET_DATA_ENABLED",
    "MARKET_DATA_VENUES",
    "MARKET_DATA_BASES",
    "LIGHTER_ACCOUNT_TIER",
    # Phase 4 (contract §10.1)
    "PAPER_STARTING_BALANCE",
    "PAPER_FEES",
    "PAPER_LATENCY_MS",
    "RECONCILE_INTERVAL_S",
    "RISK_MAX_ORDER_NOTIONAL_USD",
    "RISK_MAX_OPEN_ORDERS",
    "RISK_MAX_GROSS_EXPOSURE_USD",
    "DISCORD_WEBHOOK_URL",
    "HYPERLIQUID_ACCOUNT_ADDRESS",
    "HYPERLIQUID_API_WALLET_PRIVATE_KEY",
    "LIGHTER_ACCOUNT_INDEX",
    "LIGHTER_API_KEY_INDEX",
    "LIGHTER_API_PRIVATE_KEY",
    "RISEX_ACCOUNT_ADDRESS",
    "RISEX_SIGNER_PRIVATE_KEY",
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "OKX_API_KEY",
    "OKX_API_SECRET",
    "OKX_API_PASSPHRASE",
    "BYBIT_API_KEY",
    "BYBIT_API_SECRET",
)

VENUE_ORDER = ["hyperliquid", "lighter", "variational", "risex", "binance", "okx", "bybit"]


class FakeClock:
    """A clock tests can move forward instantly."""

    def __init__(self, start: datetime = START_TIME) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def sqlite_url(path: Path, *, driver: str = "aiosqlite") -> str:
    # as_posix(): "C:/Users/..." works in SQLite URLs on Windows; backslashes do not.
    return f"sqlite+{driver}:///{path.as_posix()}"


def create_schema(db_path: Path) -> None:
    """Create all tables with a plain synchronous engine (faster than running migrations)."""
    engine = create_engine(sqlite_url(db_path, driver="pysqlite"))
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()


def make_settings(db_path: Path, **overrides: Any) -> Settings:
    # Market data is OFF unless a test asks for it (with fake adapters): unit tests never
    # open a venue connection (DECISIONS D-066).
    values: dict[str, Any] = {
        "database_url": sqlite_url(db_path),
        "operator_password_hash": TEST_PASSWORD_HASH,
        "market_data_enabled": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# make_client(**settings_overrides) -> started TestClient (fixture in conftest.py)
AppFactory = Callable[..., TestClient]


def use_session_token(client: TestClient, token: str) -> None:
    """Replace the client's cookies with just this session token."""
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, token)


def login(client: TestClient, password: str = TEST_PASSWORD, **kwargs: Any) -> Any:
    return client.post("/api/auth/login", json={"password": password}, **kwargs)


def query_db(db_path: Path, sql: str) -> list[tuple[Any, ...]]:
    """Read the test database directly with the standard library (no app code involved)."""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()
