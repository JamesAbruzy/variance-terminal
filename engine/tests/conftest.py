"""Shared test fixtures.

- Every test runs with the engine's environment variables removed AND with ``Settings``'
  ``env_file`` switched off, so neither the developer's shell nor the repo-root .env can leak
  into a test. The second part matters for code that builds Settings itself (alembic/env.py's
  ``load_settings()``, ``get_settings()``): without it, one out-of-range value in a real .env
  made the migration tests fail with "Invalid setting(s) in .env", which looks like broken
  code. (Tests also build their own Settings with ``_env_file=None``.)
- Market data is switched off (``MARKET_DATA_ENABLED=false``) for every test; tests that need
  the hub pass fake adapters (``create_app(adapter_factory=...)``) with market data on.
- Unit tests cannot reach the network (DECISIONS D-066): DNS lookups and outbound connections
  raise ``AssertionError("network access attempted")`` in every test NOT marked ``live``.
- Tests marked ``live`` call real public venue endpoints. They are skipped unless pytest runs
  with ``--live`` (``.venv/Scripts/python -m pytest -q --live -m live``); scripts/check.* skip
  them.
- Each app gets its own temporary SQLite *file* (not ``:memory:``, which is per-connection).
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import ENGINE_ENV_VARS, AppFactory, FakeClock, create_schema, make_settings
from starlette.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import create_app

MSG_NETWORK_BLOCKED = "network access attempted"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--live",
        action="store_true",
        default=False,
        help="also run tests marked 'live' (they call real public venue endpoints)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--live"):
        return
    skip_live = pytest.mark.skip(reason="calls real venue endpoints; run pytest with --live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


def _blocked(*_args: Any, **_kwargs: Any) -> None:
    raise AssertionError(MSG_NETWORK_BLOCKED)


@pytest.fixture(autouse=True)
def _block_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Any DNS lookup or outbound connection fails loudly, except in ``live`` tests.

    socket.connect itself is left alone: on Windows, asyncio's event loop uses a local socket
    pair internally. (A connection to a literal IP address would skip the DNS lookup; every
    venue URL is a host name, so this catches them all.)"""
    if request.node.get_closest_marker("live") is not None:
        return
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


@pytest.fixture
def no_network() -> None:
    """Kept for the Phase 1 tests that ask for it; the autouse ``_block_network`` does the
    work now."""


@pytest.fixture(autouse=True)
def _clean_engine_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ENGINE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # No venue connection unless a test builds its own settings with market data on.
    monkeypatch.setenv("MARKET_DATA_ENABLED", "false")
    # pydantic-settings reads model_config each time a Settings is built, so this reaches
    # every Settings() without an explicit _env_file (helpers.CONFIGURED_ENV_FILE keeps the
    # real value for the test that checks it).
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_client(tmp_path: Path, clock: FakeClock) -> Iterator[AppFactory]:
    """Build a started TestClient: ``make_client(trading_mode="live", ...)``.

    Keyword arguments become Settings overrides; ``settings=`` passes a ready Settings object;
    ``app_kwargs=`` passes extra ``create_app`` arguments (``adapter_factory``, ``hub_config``).
    The client is entered as a context manager so the app's lifespan (startup and shutdown)
    runs. The database file path is available as ``client.db_path``.
    """
    clients: list[TestClient] = []

    def _make(
        *,
        settings: Settings | None = None,
        app_kwargs: dict[str, Any] | None = None,
        **overrides: Any,
    ) -> TestClient:
        if settings is None:
            db_path = tmp_path / f"engine-{len(clients)}.db"
            settings = make_settings(db_path, **overrides)
        else:
            db_path = Path(settings.database_url.split("///", 1)[1])
        create_schema(db_path)
        app = create_app(
            settings,
            clock=clock,
            heartbeat_interval_s=0.05,
            session_recheck_s=0.2,
            **(app_kwargs or {}),
        )
        client = TestClient(app)
        client.__enter__()
        client.db_path = db_path  # type: ignore[attr-defined]
        clients.append(client)
        return client

    yield _make
    for client in reversed(clients):
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client: AppFactory) -> TestClient:
    return make_client()
