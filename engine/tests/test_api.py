"""HTTP API: health, protected routes, status, venues and the error envelope."""

from __future__ import annotations

import builtins
import logging
import re
import sys
import types
from pathlib import Path

import pytest
from helpers import (
    SESSION_COOKIE_NAME,
    START_TIME,
    VENUE_ORDER,
    AppFactory,
    FakeClock,
    login,
    make_settings,
    query_db,
)
from starlette.testclient import TestClient

from app.core.errors import MSG_DATABASE_UNAVAILABLE as MSG_DB
from app.core.errors import migrate_command, python_command
from app.domain.enums import VenueId
from app.main import create_app

ISO_MS_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

VENUE_FIELDS = {
    "id",
    "name",
    "kind",
    "products",
    "adapter",
    "keys_required",
    "keys_configured",
    "docs",
    "market_data_phase",
    "trading_phase",
    "account_tier",
    "max_open_orders_per_market",
    "maker_fee",
    "maker_fee_by_type",
}


def test_health(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "0.1.0"}
    assert response.headers["cache-control"] == "no-store"


def test_health_needs_no_password_hash(make_client: AppFactory) -> None:
    client = make_client(operator_password_hash=None)
    assert client.get("/api/health").json() == {"status": "ok", "version": "0.1.0"}


@pytest.mark.parametrize("path", ["/api/auth/me", "/api/system/status", "/api/venues"])
def test_protected_routes_need_a_session(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 401
    assert response.json() == {
        "error": {"code": "not_authenticated", "message": "Not signed in or session expired."}
    }
    assert response.headers["cache-control"] == "no-store"


def test_unknown_api_route_is_404_envelope(client: TestClient) -> None:
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Not found."}}
    assert response.headers["cache-control"] == "no-store"


def test_wrong_method_is_405_envelope(client: TestClient) -> None:
    response = client.get("/api/auth/login")
    assert response.status_code == 405
    assert response.json() == {
        "error": {"code": "method_not_allowed", "message": "Method not allowed."}
    }
    assert "POST" in response.headers["allow"]


def test_status_defaults(client: TestClient) -> None:
    login(client)
    response = client.get("/api/system/status")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"version", "app_env", "trading_mode", "engine", "venues", "server_time"}
    assert body["version"] == "0.1.0"
    assert body["app_env"] == "dev"
    assert body["trading_mode"] == "paper"
    assert body["engine"] == {
        "armed": False,
        "armed_since": None,
        "started_at": "2026-10-09T12:00:00.000Z",
        "auto_resume": False,
        "grids_running": 0,
        "grids_total": 0,
        "open_orders": 0,
        "parked_exits": 0,
        "rate_budget_remaining": None,
        # Phase 4: the engine loop ran once before the first request (the fake clock's time).
        "last_loop_at": "2026-10-09T12:00:00.000Z",
        "last_venue_read_at": None,
        "arm_state": "disarmed",
        "kill_state": "idle",
        "lease_held": True,  # this test's engine holds its database's trading lease
        "lease_lost": False,
        "kill_allowed": True,
    }
    assert [venue["id"] for venue in body["venues"]] == VENUE_ORDER
    for venue in body["venues"]:
        assert venue == {
            "id": venue["id"],
            "connected": False,
            "latency_ms": None,
            "last_heard_at": None,
        }
    assert ISO_MS_Z.match(body["server_time"])


def test_status_live_mode_is_still_disarmed(make_client: AppFactory) -> None:
    client = make_client(trading_mode="live", app_env="prod")
    login(client)
    body = client.get("/api/system/status").json()
    assert body["trading_mode"] == "live"
    assert body["app_env"] == "prod"
    assert body["engine"]["armed"] is False


def test_live_mode_logs_a_warning(
    make_client: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="app"):
        make_client(trading_mode="live")
    assert "live trading is not implemented yet" in caplog.text


def test_venues(client: TestClient) -> None:
    login(client)
    response = client.get("/api/venues")
    assert response.status_code == 200
    venues = response.json()
    assert [venue["id"] for venue in venues] == VENUE_ORDER
    # Phase 2: the three market-data venues have read-only adapters; the other four keep their
    # stubs until Phase 6 (contract Part 3, sections 7.10 and 12.7). Pinned here, not read
    # from the factory, so a wrong factory entry fails this test.
    assert {venue["id"]: venue["adapter"] for venue in venues} == {
        "hyperliquid": "read_only",
        "lighter": "read_only",
        "variational": "not_implemented",
        "risex": "not_implemented",
        "binance": "read_only",
        "okx": "not_implemented",
        "bybit": "not_implemented",
    }
    for venue in venues:
        assert set(venue) == VENUE_FIELDS
        assert venue["keys_configured"] is False
        assert venue["docs"] == f"docs/venues/{venue['id']}.md"
    assert venues[0] == {
        "id": "hyperliquid",
        "name": "Hyperliquid",
        "kind": "perp_dex",
        "products": ["perp", "spot"],
        "adapter": "read_only",
        "keys_required": True,
        "keys_configured": False,
        "docs": "docs/venues/hyperliquid.md",
        "market_data_phase": 2,
        "trading_phase": 5,
        "account_tier": None,
        "max_open_orders_per_market": None,
        # Phase 4 (§10.14): in PAPER mode the account's fee IS the paper fee (the base tier).
        "maker_fee": "0.00015",
        "maker_fee_by_type": {"perp": "0.00015", "spot": "0.0004"},
    }
    by_id = {venue["id"]: venue for venue in venues}
    # Lighter's tier is a setting (D-078): Standard by default, 30 open orders per market. No
    # other venue has a tier or a known cap before its trading phase.
    assert (by_id["lighter"]["account_tier"], by_id["lighter"]["max_open_orders_per_market"]) == (
        "standard",
        30,
    )
    assert all(
        venue["account_tier"] is None and venue["max_open_orders_per_market"] is None
        for venue in venues
        if venue["id"] != "lighter"
    )
    # Venues without a paper venue: the fee is unknown (needs keys, D-060), never zero.
    for venue_id in ("variational", "risex", "okx", "bybit"):
        assert by_id[venue_id]["maker_fee"] is None
        assert by_id[venue_id]["maker_fee_by_type"] == {"perp": None, "spot": None}
    assert by_id["binance"]["maker_fee_by_type"] == {"perp": "0.0002", "spot": "0.001"}
    # Lighter Standard pays no maker fee; a string, like every decimal on the wire.
    assert by_id["lighter"]["maker_fee"] == "0"
    assert by_id["lighter"]["maker_fee_by_type"] == {"perp": "0", "spot": "0"}
    assert by_id["variational"]["keys_required"] is False
    assert by_id["variational"]["products"] == ["perp"]
    # No public trading API (docs/venues/variational.md): no trading phase at all.
    assert by_id["variational"]["trading_phase"] is None
    assert by_id["variational"]["market_data_phase"] == 6
    assert by_id["risex"]["products"] == ["perp"]
    assert by_id["binance"]["kind"] == "cex"
    assert by_id["binance"]["market_data_phase"] == 2
    assert by_id["binance"]["trading_phase"] == 6
    assert by_id["okx"]["market_data_phase"] == 6


def test_venues_report_the_premium_tier(make_client: AppFactory) -> None:
    client = make_client(lighter_account_tier="premium")
    login(client)
    lighter = next(v for v in client.get("/api/venues").json() if v["id"] == "lighter")
    assert (lighter["account_tier"], lighter["max_open_orders_per_market"]) == ("premium", 1000)
    assert lighter["maker_fee"] == "0.00004"  # Premium's undiscounted 0.4 bps
    assert lighter["maker_fee_by_type"] == {"perp": "0.00004", "spot": "0.00004"}


def test_live_mode_venues_keep_the_phase_3_fees(make_client: AppFactory) -> None:
    # LIVE mode: Lighter by tier, every other venue unknown until Phase 5 reads the account.
    client = make_client(trading_mode="live")
    login(client)
    by_id = {v["id"]: v for v in client.get("/api/venues").json()}
    assert by_id["lighter"]["maker_fee"] == "0"
    assert by_id["hyperliquid"]["maker_fee"] is None
    assert by_id["binance"]["maker_fee_by_type"] == {"perp": None, "spot": None}


def test_venues_keys_configured(make_client: AppFactory) -> None:
    client = make_client(
        hyperliquid_account_address="0xabc",
        hyperliquid_api_wallet_private_key="0xkey",
        lighter_account_index="7",  # only 1 of Lighter's 3 variables
        okx_api_key="k",
        okx_api_secret="s",
        okx_api_passphrase="p",
        bybit_api_key="k",  # 1 of 2
    )
    login(client)
    by_id = {venue["id"]: venue for venue in client.get("/api/venues").json()}
    assert by_id["hyperliquid"]["keys_configured"] is True
    assert by_id["okx"]["keys_configured"] is True
    assert by_id["lighter"]["keys_configured"] is False
    assert by_id["bybit"]["keys_configured"] is False
    assert by_id["variational"]["keys_required"] is False
    assert by_id["variational"]["keys_configured"] is False


def test_openapi_json_dev_only_and_no_swagger_ui(make_client: AppFactory) -> None:
    # No Swagger UI page in any mode: FastAPI's page runs an unpinned CDN script inside the
    # engine's origin. The raw schema stays available in dev for local tools.
    dev = make_client(app_env="dev")
    assert dev.get("/api/openapi.json").status_code == 200
    for path in ("/api/docs", "/docs", "/redoc", "/docs/oauth2-redirect"):
        assert dev.get(path).status_code == 404, path
    prod = make_client(app_env="prod")
    for path in ("/api/openapi.json", "/api/docs", "/docs", "/redoc"):
        assert prod.get(path).status_code == 404, path
    # Nothing the engine serves points at a CDN.
    assert "cdn.jsdelivr.net" not in dev.get("/api/openapi.json").text


def test_unhandled_error_is_generic_500(
    make_client: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client()

    @client.app.get("/api/boom")  # type: ignore[attr-defined]
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    raw = TestClient(client.app, raise_server_exceptions=False)  # type: ignore[arg-type]
    with raw, caplog.at_level(logging.ERROR, logger="app"):
        response = raw.get("/api/boom")
    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "internal_error", "message": "Internal server error."}
    }
    assert "secret internal detail" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "secret internal detail" in caplog.text  # the traceback stays in the server log


def test_startup_and_shutdown_events_logged(make_client: AppFactory) -> None:
    client = make_client()
    rows = query_db(client.db_path, "SELECT level, source, message, data FROM event_log")  # type: ignore[attr-defined]
    assert rows == [
        ("info", "engine", "Engine started (DISARMED, mode=paper, version=0.1.0)", None)
    ]
    client.__exit__(None, None, None)
    rows = query_db(client.db_path, "SELECT message FROM event_log ORDER BY id")  # type: ignore[attr-defined]
    assert rows[-1] == ("Engine stopped",)


def test_create_app_has_no_module_level_app() -> None:
    import app.main as main_module

    assert not hasattr(main_module, "app")
    assert callable(create_app)


def test_missing_tables_logs_a_hint(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    db_path = tmp_path / "empty.db"  # no schema created
    app = create_app(make_settings(db_path), clock=FakeClock())
    with caplog.at_level(logging.ERROR, logger="app"), TestClient(app) as raw:
        assert raw.get("/api/health").status_code == 200
    assert "alembic upgrade head" in caplog.text
    # The hint names the Python running the engine (the venv's), not a bare "python" that
    # may be a system Python without alembic, in a form that pastes into the shell as is.
    assert f"Run from engine/: {migrate_command()}" in caplog.text
    assert sys.executable.replace("'", "''") in caplog.text


# --------------------------------------------------------------------------- database unavailable


def test_unmigrated_database_is_503_not_500(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_path = tmp_path / "unmigrated.db"  # "alembic upgrade head" was never run
    app = create_app(make_settings(db_path), clock=FakeClock())
    with caplog.at_level(logging.DEBUG), TestClient(app) as raw:
        response = login(raw)  # the right password: fails only when the session is written
        raw.cookies.set(SESSION_COOKIE_NAME, "x")
        assert raw.get("/api/system/status").status_code == 503
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "database_unavailable", "message": MSG_DB}}
    assert response.headers["cache-control"] == "no-store"
    assert "alembic upgrade head" in MSG_DB
    assert "python -m" not in MSG_DB  # a bare "python" may be a system Python (see README)
    # One short line per failure, and no traceback (driver messages can echo connection details).
    assert "Database unavailable on POST /api/auth/login (OperationalError)" in caplog.text
    assert f"run from engine/: {migrate_command()}" in caplog.text
    assert "Traceback" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


# --------------------------------------------------------------------------- paste-able hints
# The log hints must run when pasted. In PowerShell (the README's Windows shell) a quoted path
# alone is a string, and the next word fails with "Unexpected token '-m'"; it needs "& '...'".

WIN_VENV = r"C:\Users\me\Desktop\Terminal trade\engine\.venv\Scripts\python.exe"


@pytest.mark.parametrize(
    ("exe", "windows", "expected"),
    [
        (WIN_VENV, True, f"& '{WIN_VENV}'"),  # a space: call operator + single quotes
        (r"C:\venv\Scripts\python.exe", True, r"C:\venv\Scripts\python.exe"),  # plain: bare
        (r"C:\Users\O'Neil\py.exe", True, r"& 'C:\Users\O''Neil\py.exe'"),  # ' is doubled
        (r"C:\a$b\py.exe", True, r"& 'C:\a$b\py.exe'"),  # $ stays literal in single quotes
        (
            "/home/me/terminal/engine/.venv/bin/python",
            False,
            "/home/me/terminal/engine/.venv/bin/python",
        ),
        ("/home/me/my terminal/.venv/bin/python", False, "'/home/me/my terminal/.venv/bin/python'"),
        ("", True, r".venv\Scripts\python"),  # unknown interpreter path: the README's form
        ("", False, ".venv/bin/python"),
    ],
)
def test_python_command_pastes_into_the_shell(exe: str, windows: bool, expected: str) -> None:
    assert python_command(exe, windows=windows) == expected


def test_migrate_command_uses_this_python() -> None:
    assert migrate_command(WIN_VENV, windows=True) == f"& '{WIN_VENV}' -m alembic upgrade head"
    assert migrate_command().endswith(" -m alembic upgrade head")
    assert migrate_command() == f"{python_command(sys.executable)} -m alembic upgrade head"


def _raise_refused() -> None:
    raise ConnectionRefusedError("connection refused")


# The same code, but its frame reports the module "sqlalchemy.fake_pool": that is how a refused
# Postgres connection looks (asyncpg's OS error passes through SQLAlchemy's pool unwrapped).
_raise_refused_in_db_layer = types.FunctionType(
    _raise_refused.__code__,
    {"__name__": "sqlalchemy.fake_pool", "__builtins__": builtins},
)


def test_connection_errors_from_the_database_layer_are_503(make_client: AppFactory) -> None:
    client = make_client()

    @client.app.get("/api/db-down")  # type: ignore[attr-defined]
    async def db_down() -> None:
        _raise_refused_in_db_layer()

    @client.app.get("/api/other-down")  # type: ignore[attr-defined]
    async def other_down() -> None:
        _raise_refused()  # e.g. a venue connection in a later phase: not a database problem

    assert client.get("/api/db-down").status_code == 503
    assert client.get("/api/db-down").json()["error"]["code"] == "database_unavailable"
    response = client.get("/api/other-down")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"


def test_status_survives_a_skewed_venue_latency(client: TestClient) -> None:
    # Clock skew makes "receive time - venue time" slightly negative. mark_heard stores it as
    # 0, so one adapter's value cannot turn the status of EVERY venue into a 500.
    login(client)
    adapter = client.app.state.adapters[(VenueId.LIGHTER, "main")]  # type: ignore[attr-defined]
    adapter.mark_heard(START_TIME, -3)
    response = client.get("/api/system/status")
    assert response.status_code == 200
    lighter = next(v for v in response.json()["venues"] if v["id"] == "lighter")
    assert lighter["latency_ms"] == 0
    assert lighter["last_heard_at"] == "2026-10-09T12:00:00.000Z"
