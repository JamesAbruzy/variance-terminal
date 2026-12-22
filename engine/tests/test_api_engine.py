"""/api/engine (Phase 4 contract §11.1): the status, arm (every refusal code), disarm, the
kill switch, the settings and the Discord webhook. The whole engine runs: market data from an
in-memory fake adapter, the real paper venue, order manager and grid runner. No network."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any

import httpx2
import pytest
from grid_helpers import LIT_SPOT_META, PRL_META, SOL_META
from helpers import ALLOWED_ORIGIN, AppFactory, login, make_settings, query_db
from market_fakes import FakeMarketAdapter
from starlette.testclient import TestClient

from app.core.config import Settings
from app.domain.enums import VenueId
from app.engine.market_data.config import HubConfig
from app.venues.base import MAIN_ACCOUNT
from app.venues.stubs import STUB_CLASSES

LI = VenueId.LIGHTER
FAST = HubConfig(connect_retry_initial_s=0.02, health_check_s=0.02, ticker_push_s=0.05)
GOOD = {"Origin": ALLOWED_ORIGIN}
EVIL = {"Origin": "https://evil.example"}
WEBHOOK = (
    "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz_-SECRETk9Zq"
)

STATUS_KEYS = {
    "trading_mode",
    "arm_state",
    "armed_since",
    "disarm_reason",
    "lease",
    "kill",
    "disarm",
    "boot",
    "auto_rearm",
    "park_far_exits_bps",
    "discord",
    "paper",
    "rate_budgets",
    "open_orders",
    "grids_running",
    "grids_total",
    "parked_exits",
    "arm_report",
    "server_time",
}


def adapters(settings: Settings) -> dict[Any, Any]:
    built: dict[Any, Any] = {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}
    built[(LI, MAIN_ACCOUNT)] = FakeMarketAdapter.for_venue(LI)(
        settings, markets=[SOL_META, PRL_META, LIT_SPOT_META]
    )
    return built


def wait_for(condition: Any, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("condition never became true")
        time.sleep(0.02)


def engine(client: TestClient) -> dict[str, Any]:
    return client.get("/api/engine").json()


def error(response: Any) -> dict[str, Any]:
    return response.json()["error"]


def paper_client(
    make_client: AppFactory,
    *,
    settings: Settings | None = None,
    app_kwargs: dict[str, Any] | None = None,
    reconciled: bool = True,
    **overrides: Any,
) -> TestClient:
    """The engine with Lighter market data (fake) and the paper venue; signed in; the boot
    reconciliation done."""
    kwargs = {"adapter_factory": adapters, "hub_config": FAST, **(app_kwargs or {})}
    if settings is None:
        overrides.setdefault("market_data_enabled", True)
        overrides.setdefault("market_data_venues", "lighter")
        client = make_client(app_kwargs=kwargs, **overrides)
    else:
        client = make_client(settings=settings, app_kwargs=kwargs)
    login(client)
    if reconciled:
        wait_for(lambda: engine(client)["boot"]["reconciled"])
    return client


# --------------------------------------------------------------------------- status


def test_every_route_needs_a_session(client: TestClient) -> None:
    for method, path in [
        ("GET", "/api/engine"),
        ("POST", "/api/engine/arm"),
        ("POST", "/api/engine/disarm"),
        ("POST", "/api/engine/kill"),
        ("PUT", "/api/engine/settings"),
        ("PUT", "/api/engine/discord"),
        ("DELETE", "/api/engine/discord"),
        ("POST", "/api/engine/discord/test"),
    ]:
        response = client.request(method, path, json={})
        assert response.status_code == 401, path
        assert error(response)["code"] == "not_authenticated"


def test_state_changes_need_an_allowed_origin(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    for method, path in [
        ("POST", "/api/engine/arm"),
        ("POST", "/api/engine/kill"),
        ("PUT", "/api/engine/settings"),
    ]:
        response = client.request(method, path, json={"confirm": "ARM"}, headers=EVIL)
        assert response.status_code == 403
    assert engine(client)["arm_state"] == "disarmed"


def test_the_status_after_a_start(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    body = engine(client)
    assert set(body) == STATUS_KEYS
    assert body["trading_mode"] == "paper"
    assert body["arm_state"] == "disarmed"
    assert body["armed_since"] is None
    assert body["disarm_reason"] == "Engine started (every start is DISARMED)."
    assert body["lease"] == {"held": True, "kind": "sqlite_file", "message": None, "lost": False}
    assert body["kill"]["state"] == "idle"
    assert body["kill"]["kill_allowed"] is True
    assert body["disarm"] == {"cancelling": 0}
    assert body["boot"]["reconciled"] is True
    assert body["boot"]["ok"] is True
    assert body["boot"]["orders_from_previous_run"] == 0
    assert body["boot"]["resumed"] is None
    assert body["auto_rearm"]["enabled"] is False
    assert body["auto_rearm"]["this_start"]["result"] == "off"
    assert body["park_far_exits_bps"] == "0"
    assert body["discord"] == {
        "configured": False,
        "source": None,
        "hint": None,
        "failing": False,
        "last_test": None,
    }
    fees = {(f["venue"], f["market_type"]): f for f in body["paper"]["fees"]}
    assert fees[("hyperliquid", "perp")] == {
        "venue": "hyperliquid",
        "market_type": "perp",
        "maker_bps": "1.5",
        "taker_bps": "4.5",
        "overridden": False,
        "below_default": False,
    }
    assert body["paper"]["halted"] == []
    assert (body["paper"]["latency_ms"], body["paper"]["latency_below_default"]) == (50, False)
    (budget,) = body["rate_budgets"]
    assert (budget["venue"], budget["account"]) == ("lighter", "main")
    window = budget["windows"][0]
    assert set(window) == {
        "name",
        "window_seconds",
        "limit",
        "venue_limit",
        "used",
        "used_by",
        "remaining",
    }
    assert (window["name"], window["limit"], window["venue_limit"]) == ("requests", 30, 60)
    assert body["arm_report"] is None


# --------------------------------------------------------------------------- arm


def test_arm_needs_exactly_ARM(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    response = client.post("/api/engine/arm", json={"confirm": "arm"}, headers=GOOD)
    assert response.status_code == 422
    assert error(response) == {
        "code": "arm_confirm_mismatch",
        "message": "Type ARM (in capitals) to arm the engine.",
        "reasons": [],
    }
    assert client.post("/api/engine/arm", json={}, headers=GOOD).status_code == 422
    assert engine(client)["arm_state"] == "disarmed"


def test_arm_disarm_and_the_strip(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    armed = client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert armed.status_code == 200
    body = armed.json()
    assert body["arm_state"] == "armed"
    assert body["armed_since"] is not None
    assert body["arm_report"] == []
    status = client.get("/api/system/status").json()["engine"]
    assert (status["armed"], status["arm_state"]) == (True, "armed")
    # Idempotent.
    assert client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD).status_code == 200
    disarmed = client.post("/api/engine/disarm", headers=GOOD)
    assert disarmed.status_code == 200
    assert disarmed.json()["arm_state"] in ("disarming", "disarmed")
    wait_for(lambda: engine(client)["arm_state"] == "disarmed")
    assert engine(client)["disarm_reason"] == "Disarmed by the operator"


def test_arm_is_refused_in_live_mode(make_client: AppFactory) -> None:
    client = paper_client(make_client, trading_mode="live", reconciled=False)
    response = client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert response.status_code == 409
    assert error(response)["code"] == "live_mode_not_supported"
    assert "live trading arrives in Phase 5" in error(response)["message"]
    assert engine(client)["paper"]["fees"] == []


def test_arm_is_refused_without_market_data(make_client: AppFactory) -> None:
    client = make_client()
    login(client)
    response = client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert response.status_code == 503
    assert error(response)["code"] == "market_data_disabled"


def test_a_second_engine_on_the_same_database_cannot_arm(make_client: AppFactory) -> None:
    first = paper_client(make_client)
    settings = first.app.state.settings  # type: ignore[attr-defined]
    second = paper_client(make_client, settings=settings, reconciled=False)
    lease = engine(second)["lease"]
    assert lease["held"] is False
    assert lease["message"] == (
        "Another engine holds the trading lease: this engine serves market data only."
    )
    response = second.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert response.status_code == 409
    assert error(response)["code"] == "no_trading_lease"
    status = second.get("/api/system/status").json()["engine"]
    assert status["lease_held"] is False
    # The first one still can.
    assert first.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD).status_code == 200


def test_the_kill_switch(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    response = client.post("/api/engine/kill", headers=GOOD)
    assert response.status_code == 202
    body = response.json()
    assert body["arm_state"] == "disarmed"
    assert body["kill"]["state"] in ("running", "done")
    wait_for(lambda: engine(client)["kill"]["state"] == "done")
    done = engine(client)
    assert done["kill"]["finished_at"] is not None
    assert done["kill"]["accounts"][0]["state"] == "done"
    assert "Positions were NOT closed" in done["disarm_reason"]
    # Arming works again after the kill finished.
    assert client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD).status_code == 200


def test_the_kill_switch_checks_the_session_without_writing_it(
    make_client: AppFactory, clock: Any
) -> None:
    """§10.6 (version 4.3): the kill's session check only reads. Marking the session as used
    is a database write, and a write can wait in SQLite's busy timeout (or a Postgres pool)
    exactly when the database is in trouble, which is when the kill switch is needed."""
    client = paper_client(make_client)
    db = client.db_path  # type: ignore[attr-defined]
    client.get("/api/engine")
    before = query_db(db, "SELECT last_seen_at FROM sessions")
    clock.advance(minutes=1)
    assert client.post("/api/engine/kill", headers=GOOD).status_code == 202
    assert query_db(db, "SELECT last_seen_at FROM sessions") == before
    wait_for(lambda: engine(client)["kill"]["state"] == "done")
    # Every other route still marks the session as used (the GET just above did).
    assert query_db(db, "SELECT last_seen_at FROM sessions") != before
    # Without a session the kill is refused like every route (no anonymous kill).
    client.cookies.clear()
    assert client.post("/api/engine/kill", headers=GOOD).status_code == 401


def test_the_kill_switch_answers_while_another_writer_holds_the_database(
    make_client: AppFactory, clock: Any
) -> None:
    """A writer holding SQLite's lock: the kill still answers 202 within its 2 s intent
    timeout. A session write first would have waited the whole 5 s busy timeout and then
    failed the request ("database is locked"), so no cancel would have started at all."""
    client = paper_client(make_client)
    db = client.db_path  # type: ignore[attr-defined]
    clock.advance(minutes=1)  # so marking the session as used would really write a new time
    blocker = sqlite3.connect(db, isolation_level=None, timeout=0.1)
    try:
        blocker.execute("BEGIN IMMEDIATE")  # holds the write lock; readers still read (WAL)
        started = time.monotonic()
        response = client.post("/api/engine/kill", headers=GOOD)
        elapsed = time.monotonic() - started
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert response.status_code == 202, response.text
    assert response.json()["arm_state"] == "disarmed"
    assert elapsed < 4.5, elapsed  # the busy timeout is 5 s
    wait_for(lambda: engine(client)["kill"]["state"] == "done", timeout_s=30.0)


def test_settings(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    response = client.put(
        "/api/engine/settings",
        json={"auto_rearm": True, "park_far_exits_bps": "800.50"},
        headers=GOOD,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["auto_rearm"]["enabled"] is True
    assert body["park_far_exits_bps"] == "800.5"
    status = client.get("/api/system/status").json()["engine"]
    wait_for(lambda: client.get("/api/system/status").json()["engine"]["auto_resume"])
    del status
    off = client.put("/api/engine/settings", json={"auto_rearm": False}, headers=GOOD)
    assert off.json()["auto_rearm"]["enabled"] is False


@pytest.mark.parametrize("value", ["-1", "10000.01", "1.234", "abc", 800.5, True, "NaN"])
def test_invalid_park_bps(make_client: AppFactory, value: Any) -> None:
    client = paper_client(make_client)
    response = client.put("/api/engine/settings", json={"park_far_exits_bps": value}, headers=GOOD)
    assert response.status_code == 422
    assert error(response)["code"] == "validation_error"
    assert engine(client)["park_far_exits_bps"] == "0"


# --------------------------------------------------------------------------- Discord


def test_discord_webhook_set_test_and_remove(make_client: AppFactory) -> None:
    posted: list[dict[str, Any]] = []

    def discord(request: httpx2.Request) -> httpx2.Response:
        posted.append(json.loads(request.content))
        return httpx2.Response(204)

    client = paper_client(
        make_client, app_kwargs={"discord_transport": httpx2.MockTransport(discord)}
    )
    not_set = client.post("/api/engine/discord/test", headers=GOOD)
    assert not_set.status_code == 409
    assert error(not_set)["code"] == "discord_not_configured"

    bad = client.put("/api/engine/discord", json={"url": "https://evil.example/x"}, headers=GOOD)
    assert bad.status_code == 422
    assert error(bad) == {
        "code": "discord_url_invalid",
        "message": "Paste a Discord webhook URL (https://discord.com/api/webhooks/…).",
    }
    assert "evil.example" not in bad.text

    saved = client.put("/api/engine/discord", json={"url": f" {WEBHOOK}\n"}, headers=GOOD)
    assert saved.status_code == 200
    assert saved.json()["discord"] == {
        "configured": True,
        "source": "settings",
        "hint": "…k9Zq",
        "failing": False,
        "last_test": None,
    }
    assert "SECRET" not in saved.text and "123456789012345678" not in saved.text

    tested = client.post("/api/engine/discord/test", headers=GOOD)
    assert tested.json() == {"ok": True, "message": "Test message sent."}
    assert posted[-1]["content"].startswith("[PAPER] INFO Test")
    last = engine(client)["discord"]["last_test"]
    assert (last["ok"], last["message"]) == (True, "Test message sent.")

    removed = client.delete("/api/engine/discord", headers=GOOD)
    assert removed.json()["discord"]["configured"] is False


def test_a_failing_discord_test(make_client: AppFactory) -> None:
    client = paper_client(
        make_client,
        app_kwargs={"discord_transport": httpx2.MockTransport(lambda r: httpx2.Response(404))},
    )
    client.put("/api/engine/discord", json={"url": WEBHOOK}, headers=GOOD)
    tested = client.post("/api/engine/discord/test", headers=GOOD)
    assert tested.json() == {
        "ok": False,
        "message": "Discord answered 404: the webhook was deleted.",
    }
    assert engine(client)["discord"]["failing"] is True


def test_the_environment_webhook(make_client: AppFactory, tmp_path: Any) -> None:
    settings = make_settings(
        tmp_path / "env.db",
        discord_webhook_url=WEBHOOK,
        market_data_enabled=True,
        market_data_venues="lighter",
    )
    client = paper_client(make_client, settings=settings)
    discord = engine(client)["discord"]
    assert (discord["configured"], discord["source"], discord["hint"]) == (True, "env", "…k9Zq")


def test_the_lease_is_released_on_shutdown(make_client: AppFactory) -> None:
    first = paper_client(make_client)
    settings = first.app.state.settings  # type: ignore[attr-defined]
    first.__exit__(None, None, None)
    again = paper_client(make_client, settings=settings)
    assert engine(again)["lease"]["held"] is True
    # The previous run ended cleanly: this start knows it.
    assert engine(again)["boot"]["resumed"] is None


def test_the_arm_report_lists_every_switched_on_grid(make_client: AppFactory) -> None:
    from grid_helpers import grid_config_json

    client = paper_client(make_client)
    created = client.post("/api/grids", json={"config": grid_config_json()}, headers=GOOD)
    grid_id = created.json()["id"]
    assert client.post(f"/api/grids/{grid_id}/enable", headers=GOOD).status_code == 200
    armed = client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert armed.status_code == 200
    (entry,) = armed.json()["arm_report"]
    assert entry["grid_id"] == grid_id
    assert isinstance(entry["started"], bool)
    assert entry["mode"] in ("active", "error", "observe", "stop_exit")
    assert isinstance(entry["reasons"], list) and isinstance(entry["warnings"], list)


def test_a_paper_latency_below_its_default_is_flagged(make_client: AppFactory) -> None:
    # Paper cancels and maker activations then look faster than live: the dashboard warns.
    client = paper_client(make_client, paper_latency_ms=10)
    paper = engine(client)["paper"]
    assert (paper["latency_ms"], paper["latency_below_default"]) == (10, True)


# --------------------------------------------------------------- the kill switch and the lease


def test_a_second_engine_refuses_the_kill_switch(make_client: AppFactory) -> None:
    # It has no trading account: a kill there would cancel nothing and report "done" while the
    # engine that holds the lease keeps trading (a false all-clear).
    from grid_helpers import grid_config_json

    first = paper_client(make_client)
    created = first.post("/api/grids", json={"config": grid_config_json()}, headers=GOOD)
    grid_id = created.json()["id"]
    assert first.post(f"/api/grids/{grid_id}/enable", headers=GOOD).status_code == 200
    assert first.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD).status_code == 200
    settings = first.app.state.settings  # type: ignore[attr-defined]
    second = paper_client(make_client, settings=settings, reconciled=False)
    response = second.post("/api/engine/kill", headers=GOOD)
    assert response.status_code == 409
    assert error(response) == {
        "code": "no_trading_lease",
        "message": (
            "This engine does not hold the trading lease, so it cannot reach the trading "
            "engine's orders. Use the kill switch on the engine that holds the lease."
        ),
    }
    assert engine(second)["kill"] == {
        "state": "idle",
        "kill_allowed": False,
        "started_at": None,
        "finished_at": None,
        "accounts": [],
    }
    # The web reads the same answer from the status poll and the heartbeat (lease_lost false
    # with lease_held false: it never held the lease, so its kill switch reaches nothing).
    assert engine(second)["lease"]["lost"] is False
    status = second.get("/api/system/status").json()["engine"]
    assert (status["lease_held"], status["lease_lost"], status["kill_allowed"]) == (
        False,
        False,
        False,
    )
    first_status = first.get("/api/system/status").json()["engine"]
    assert (first_status["lease_lost"], first_status["kill_allowed"]) == (False, True)
    db = second.db_path  # type: ignore[attr-defined]
    assert query_db(db, "SELECT message FROM event_log WHERE message LIKE 'Kill switch%'") == []
    # The engine that holds the lease is untouched, and its own kill switch works.
    assert engine(first)["arm_state"] == "armed"
    assert engine(first)["kill"]["state"] == "idle"
    killed = first.post("/api/engine/kill", headers=GOOD)
    assert killed.status_code == 202
    wait_for(lambda: engine(first)["kill"]["state"] == "done")


# --------------------------------------------------------------- a database behind the code


def test_paper_venues_that_cannot_start_name_the_database(
    make_client: AppFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A Phase 3 database (migration 0004 forgotten): the paper venues fail on a missing table.
    # Arming must say so, not "market data is switched off".
    from sqlalchemy.exc import OperationalError

    async def missing_table(self: Any) -> None:
        raise OperationalError("SELECT * FROM paper_accounts", {}, Exception("no such table"))

    monkeypatch.setattr("app.main.PaperBroker.start", missing_table)
    with caplog.at_level(logging.ERROR):
        client = paper_client(make_client)
        response = client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert response.status_code == 409
    body = error(response)
    assert body["code"] == "engine_busy"
    assert "the paper venues could not start" in body["message"]
    assert "not migrated" in body["message"] and "alembic upgrade head" in body["message"]
    assert "MARKET_DATA_ENABLED" not in body["message"]
    assert "The paper venues could not start (OperationalError)" in caplog.text
    assert "-m alembic upgrade head" in caplog.text


async def test_the_schema_check_names_tables_missing_from_an_older_database(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    from helpers import sqlite_url

    from app.db.session import make_engine
    from app.main import _warn_if_schema_missing

    db = tmp_path / "phase3.db"
    conn = sqlite3.connect(db)
    try:  # what migrations 0001 to 0003 left: no Phase 4 table
        conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE grids (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    db_engine = make_engine(sqlite_url(db))
    try:
        app = SimpleNamespace(state=SimpleNamespace(db_engine=db_engine))
        with caplog.at_level(logging.ERROR):
            assert await _warn_if_schema_missing(app) is True  # type: ignore[arg-type]
        assert "The database is behind this engine" in caplog.text
        assert "engine_runs, orders, paper_accounts" in caplog.text
        assert "-m alembic upgrade head" in caplog.text
    finally:
        await db_engine.dispose()


async def test_the_schema_check_is_quiet_on_a_migrated_database(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    from helpers import create_schema, sqlite_url

    from app.db.session import make_engine
    from app.main import _warn_if_schema_missing

    db = tmp_path / "current.db"
    create_schema(db)
    db_engine = make_engine(sqlite_url(db))
    try:
        app = SimpleNamespace(state=SimpleNamespace(db_engine=db_engine))
        with caplog.at_level(logging.ERROR):
            assert await _warn_if_schema_missing(app) is False  # type: ignore[arg-type]
        assert "alembic" not in caplog.text
    finally:
        await db_engine.dispose()


# --------------------------------------------------------------- review fixes, round 2 (CONTROL)

MSG_NO_LEASE_SETTINGS = (
    "This engine does not hold the trading lease: another engine is running on this database, "
    "and only that engine uses the re-arm, park-far-exits and Discord settings. Change them on "
    "the engine that holds the lease (this one would not apply them until it restarts)."
)


def test_a_second_engine_refuses_the_engine_settings(make_client: AppFactory) -> None:
    # The engine that trades reads engine_settings once at its start: values saved from a
    # second engine's page looked active there while the trading engine kept its old webhook
    # and park-far-exits default (and re-arm setting) until its next restart.
    first = paper_client(make_client)
    settings = first.app.state.settings  # type: ignore[attr-defined]
    second = paper_client(make_client, settings=settings, reconciled=False)
    assert engine(second)["lease"]["held"] is False
    for method, path, body in (
        ("PUT", "/api/engine/settings", {"park_far_exits_bps": "1234", "auto_rearm": True}),
        ("PUT", "/api/engine/discord", {"url": WEBHOOK}),
        ("DELETE", "/api/engine/discord", None),
        ("POST", "/api/engine/discord/test", None),
    ):
        response = second.request(method, path, json=body, headers=GOOD)
        assert response.status_code == 409, (method, path, response.text)
        assert error(response) == {"code": "no_trading_lease", "message": MSG_NO_LEASE_SETTINGS}
    db = second.db_path  # type: ignore[attr-defined]
    assert query_db(db, "SELECT key FROM engine_settings") == []  # nothing was stored
    status = engine(second)
    assert status["park_far_exits_bps"] == "0" and status["auto_rearm"]["enabled"] is False
    assert status["discord"]["configured"] is False
    # The engine that holds the lease still takes them.
    saved = first.put("/api/engine/settings", json={"park_far_exits_bps": "5"}, headers=GOOD)
    assert saved.status_code == 200 and saved.json()["park_far_exits_bps"] == "5"


def test_an_engine_that_lost_its_lease_refuses_the_engine_settings(
    make_client: AppFactory,
) -> None:
    # Refused too (fail closed), with its own sentence: "another engine is running on this
    # database" may not be true for an engine whose lease was lost.
    client = paper_client(make_client)
    controller = client.app.state.engine_control  # type: ignore[attr-defined]
    controller.lease_lost = True  # what _on_lease_lost sets (no disarm needed here)
    try:
        response = client.put(
            "/api/engine/settings", json={"park_far_exits_bps": "7"}, headers=GOOD
        )
        assert response.status_code == 409
        assert error(response) == {
            "code": "no_trading_lease",
            "message": "This engine lost its trading lease and is trying to get it back. Change "
            "the re-arm, park-far-exits and Discord settings once it holds the lease again (see "
            "the engine status).",
        }
        refused = client.put("/api/engine/discord", json={"url": WEBHOOK}, headers=GOOD)
        assert error(refused)["code"] == "no_trading_lease"
    finally:
        controller.lease_lost = False
    assert engine(client)["park_far_exits_bps"] == "0"  # nothing was stored
    saved = client.put("/api/engine/settings", json={"park_far_exits_bps": "7"}, headers=GOOD)
    assert saved.status_code == 200 and saved.json()["park_far_exits_bps"] == "7"


def test_a_start_that_could_not_record_its_run_refuses_to_arm_until_it_can(
    make_client: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    from app.engine.control import EngineConfig
    from app.engine.runs import EngineRuns

    down = [True]

    class Broken:
        def __call__(self) -> Any:
            raise OperationalError("INSERT INTO engine_runs", {}, Exception("locked"))

    real_begin = EngineRuns.begin
    real_ensure = EngineRuns.ensure_row

    async def failing_begin(self: EngineRuns, now: Any, **kwargs: Any) -> Any:
        real = self._sessionmaker
        self._sessionmaker = Broken()  # type: ignore[assignment]
        try:
            return await real_begin(self, now, **kwargs)
        finally:
            self._sessionmaker = real

    async def ensure_row(self: EngineRuns) -> int:
        if down[0]:
            raise OperationalError("INSERT INTO engine_runs", {}, Exception("locked"))
        return await real_ensure(self)

    monkeypatch.setattr(EngineRuns, "begin", failing_begin)
    monkeypatch.setattr(EngineRuns, "ensure_row", ensure_row)
    client = paper_client(
        make_client,
        app_kwargs={"engine_config": EngineConfig(loop_interval_s=0.05, alive_every=2)},
    )
    db = client.db_path  # type: ignore[attr-defined]
    response = client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert response.status_code == 409
    body = error(response)
    assert body["code"] == "engine_busy"
    assert body["message"].startswith("This engine run could not be recorded (engine_runs: ")
    assert "alembic upgrade head" in body["message"]
    assert query_db(db, "SELECT id FROM engine_runs") == []
    down[0] = False  # the database answers again: the engine loop records the run
    wait_for(lambda: query_db(db, "SELECT id FROM engine_runs") != [])
    wait_for(
        lambda: (
            client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD).status_code == 200
        )
    )
    assert engine(client)["arm_state"] == "armed"


def test_a_kill_pressed_before_stopping_the_engine_is_recorded_at_shutdown(
    make_client: AppFactory,
) -> None:
    # README: press the kill switch before stopping the engine. Its intent write failed, and
    # the shutdown used to record only ended_at / clean_shutdown: the next start, with re-arm
    # on, re-armed itself.
    first = paper_client(make_client)
    settings = first.app.state.settings  # type: ignore[attr-defined]
    db = first.db_path  # type: ignore[attr-defined]
    on = first.put("/api/engine/settings", json={"auto_rearm": True}, headers=GOOD)
    assert on.status_code == 200
    assert first.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD).status_code == 200

    async def write_kill(*_args: Any, **_kwargs: Any) -> bool:
        raise OSError("database is locked")

    first.app.state.engine_runs.write_kill = write_kill  # type: ignore[attr-defined]
    assert first.post("/api/engine/kill", headers=GOOD).status_code == 202
    wait_for(lambda: engine(first)["kill"]["state"] == "done")
    row = "SELECT armed, kill_pending, clean_shutdown FROM engine_runs ORDER BY id DESC LIMIT 1"
    assert query_db(db, row)[0][:2] == (1, 0)  # the kill's write never landed
    first.__exit__(None, None, None)
    assert query_db(db, row)[0] == (0, 1, 0)  # the shutdown recorded it
    again = paper_client(make_client, settings=settings)
    assert engine(again)["boot"]["resumed"] == "kill"
    wait_for(lambda: engine(again)["auto_rearm"]["this_start"]["result"] != "pending", 30.0)
    this_start = engine(again)["auto_rearm"]["this_start"]
    assert this_start["result"] == "stayed_disarmed"
    failed = {check["name"] for check in this_start["checks"] if not check["ok"]}
    assert {"was_armed", "clean_stop"} <= failed
    assert engine(again)["arm_state"] == "disarmed"
