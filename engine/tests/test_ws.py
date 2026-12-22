"""WebSocket feed: handshake close codes, hello + heartbeats, ping/pong and session ending.

The test app sends a heartbeat every 0.05 s and re-checks the session every 0.2 s.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from helpers import (
    ALLOWED_ORIGIN,
    SESSION_COOKIE_NAME,
    START_TIME,
    VENUE_ORDER,
    AppFactory,
    FakeClock,
    login,
    make_settings,
    query_db,
)
from sqlalchemy.exc import OperationalError
from starlette.testclient import TestClient, WebSocketTestSession
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from app.api.schemas import WsPong
from app.api.ws import _Connection
from app.auth.sessions import hash_token
from app.main import create_app

ISO_MS_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
GOOD = {"Origin": ALLOWED_ORIGIN}
# Phase 2 changed the text, and every error now carries the request's id (null when the bad
# message had no readable one; Phase 2 contract §11.2-11.3).
BAD_MESSAGE = {
    "type": "error",
    "code": "bad_message",
    "message": (
        "Expected a ping, subscribe or unsubscribe message (docs/ARCHITECTURE.md, "
        "Phase 2 contract §11)."
    ),
    "id": None,
}


def expect_close(client: TestClient, headers: dict[str, str] | None) -> WebSocketDisconnect:
    with (
        client.websocket_connect("/ws", headers=dict(headers or {})) as ws,
        pytest.raises(WebSocketDisconnect) as exc,
    ):
        ws.receive_json()
    return exc.value


def next_non_heartbeat(ws: WebSocketTestSession, limit: int = 50) -> dict[str, Any]:
    for _ in range(limit):
        message = ws.receive_json()
        # Heartbeats and (Phase 4) grids_runtime are periodic background messages.
        if message["type"] not in ("heartbeat", "grids_runtime"):
            return message
    raise AssertionError("no non-heartbeat message arrived")


def wait_for_close(ws: WebSocketTestSession, seconds: float = 5.0) -> WebSocketDisconnect:
    deadline = time.monotonic() + seconds
    with pytest.raises(WebSocketDisconnect) as exc:
        while time.monotonic() < deadline:
            ws.receive_json()
    return exc.value


# --------------------------------------------------------------------------- handshake


@pytest.mark.parametrize(
    "headers",
    [None, {"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": ""}],
)
def test_bad_or_missing_origin_closes_4403(client: TestClient, headers: Any) -> None:
    login(client)  # even a valid session does not help
    closed = expect_close(client, headers)
    assert closed.code == 4403
    assert closed.reason == "origin not allowed"


def test_origin_checked_before_session(client: TestClient) -> None:
    assert expect_close(client, {"Origin": "https://evil.example"}).code == 4403


def test_no_session_closes_4401(client: TestClient) -> None:
    closed = expect_close(client, GOOD)
    assert closed.code == 4401
    assert closed.reason == "not authenticated"


def test_unknown_token_closes_4401(client: TestClient) -> None:
    client.cookies.set(SESSION_COOKIE_NAME, "not-a-real-token")
    assert expect_close(client, GOOD).code == 4401


def test_idle_session_closes_4401(client: TestClient, clock: FakeClock) -> None:
    login(client)
    clock.advance(minutes=61)
    assert expect_close(client, GOOD).code == 4401


def test_allowed_origin_is_normalised(client: TestClient) -> None:
    login(client)
    with client.websocket_connect("/ws", headers={"Origin": "HTTP://LOCALHOST:5173/"}) as ws:
        assert ws.receive_json()["type"] == "hello"


# --------------------------------------------------------------------------- feed


def test_hello_then_heartbeats(client: TestClient) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        hello = ws.receive_json()
        assert set(hello) == {"type", "version", "server_time", "heartbeat_interval_ms"}
        assert hello["type"] == "hello"
        assert hello["version"] == "0.1.0"
        assert hello["heartbeat_interval_ms"] == 50  # the test app's interval
        assert ISO_MS_Z.match(hello["server_time"])

        for expected_seq in (1, 2, 3):
            beat = ws.receive_json()
            while beat["type"] == "grids_runtime":  # Phase 4: sent after the first beat
                beat = ws.receive_json()
            assert beat["type"] == "heartbeat"
            assert beat["seq"] == expected_seq
            assert set(beat) == {"type", "seq", "server_time", "engine", "venues"}
            assert ISO_MS_Z.match(beat["server_time"])
            assert beat["engine"] == {
                "armed": False,
                "trading_mode": "paper",
                "last_loop_at": "2026-10-09T12:00:00.000Z",  # the engine loop ran
                "last_venue_read_at": None,
                # Phase 4 (D-124): the strip's states and counters, every heartbeat.
                "arm_state": "disarmed",
                "kill_state": "idle",
                "lease_held": True,
                "lease_lost": False,
                "kill_allowed": True,
                "open_orders": 0,
                "grids_running": 0,
                "grids_total": 0,
                "parked_exits": 0,
                "rate_budget_remaining": None,
                "auto_resume": False,
            }
            assert [venue["id"] for venue in beat["venues"]] == VENUE_ORDER
            for venue in beat["venues"]:
                assert venue["connected"] is False
                assert venue["latency_ms"] is None
                assert venue["last_heard_at"] is None


def test_grids_runtime_follows_the_first_heartbeat_and_only_changes_are_sent(
    client: TestClient,
) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        assert ws.receive_json()["type"] == "hello"
        assert ws.receive_json()["type"] == "heartbeat"
        message = ws.receive_json()
        assert message["type"] == "grids_runtime"
        assert set(message) == {"type", "server_time", "grids"}
        assert message["grids"] == []
        assert ISO_MS_Z.match(message["server_time"])
        # Nothing changed: the next messages are heartbeats only.
        for _ in range(5):
            assert ws.receive_json()["type"] == "heartbeat"


def test_default_heartbeat_interval_is_one_second(make_client: AppFactory) -> None:
    from app.main import create_app

    client = make_client()
    app = create_app(client.app.state.settings)  # type: ignore[attr-defined]
    assert app.state.ws_heartbeat_interval_s == 1.0
    assert app.state.ws_session_recheck_s == 10.0


def test_heartbeat_reports_live_mode(make_client: AppFactory) -> None:
    client = make_client(trading_mode="live")
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()  # hello
        assert ws.receive_json()["engine"]["trading_mode"] == "live"


def test_ping_pong(client: TestClient) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()  # hello
        ws.send_json({"type": "ping", "id": "abc-123"})
        pong = next_non_heartbeat(ws)
        assert set(pong) == {"type", "id", "server_time"}
        assert pong["type"] == "pong"
        assert pong["id"] == "abc-123"
        assert ISO_MS_Z.match(pong["server_time"])
        ws.send_json({"type": "ping", "id": "x" * 64})
        assert next_non_heartbeat(ws)["id"] == "x" * 64


@pytest.mark.parametrize(
    ("frame", "error_id"),
    [
        ("not json", None),
        ("[1, 2]", None),
        ('"ping"', None),
        ("{}", None),
        ('{"type": "pong", "id": "a"}', "a"),  # a readable id is echoed even on an error
        ('{"type": "ping"}', None),
        ('{"type": "ping", "id": ""}', None),
        ('{"type": "ping", "id": 5}', None),
        ('{"type": "ping", "id": "' + "x" * 65 + '"}', None),
        ('{"type": "ping", "id": "a", "extra": 1}', "a"),
    ],
)
def test_bad_messages_get_error_and_connection_stays_open(
    client: TestClient, frame: str, error_id: str | None
) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()  # hello
        ws.send_text(frame)
        assert next_non_heartbeat(ws) == {**BAD_MESSAGE, "id": error_id}
        # Still open: heartbeats keep coming and a valid ping is answered.
        assert ws.receive_json()["type"] in {"heartbeat", "pong"}
        ws.send_json({"type": "ping", "id": "after"})
        assert next_non_heartbeat(ws)["id"] == "after"


def test_binary_frame_gets_error(client: TestClient) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()  # hello
        ws.send_bytes(b'{"type": "ping", "id": "a"}')
        assert next_non_heartbeat(ws) == BAD_MESSAGE


# --------------------------------------------------------------------------- session ending


def test_logout_closes_open_socket_4401(client: TestClient) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()  # hello
        ws.receive_json()  # first heartbeat
        assert client.post("/api/auth/logout").status_code == 204
        closed = wait_for_close(ws)
        assert closed.code == 4401


def test_absolute_expiry_closes_socket_4401(client: TestClient, clock: FakeClock) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()  # hello
        clock.advance(hours=12)
        assert wait_for_close(ws).code == 4401


def test_idle_timeout_closes_socket_4401(client: TestClient, clock: FakeClock) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()  # hello
        clock.advance(minutes=61)  # no HTTP requests in between: the socket alone is not activity
        assert wait_for_close(ws).code == 4401


def test_socket_does_not_refresh_last_seen(client: TestClient, clock: FakeClock) -> None:
    login(client)
    before = query_db(client.db_path, "SELECT last_seen_at FROM sessions")  # type: ignore[attr-defined]
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        clock.advance(minutes=5)
        # Long enough for at least one database re-check (every 0.2 s in tests).
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            ws.receive_json()
    after = query_db(client.db_path, "SELECT last_seen_at FROM sessions")  # type: ignore[attr-defined]
    assert before == after


# --------------------------------------------------------------------------- database failures
# SECURITY.md: the session token and its hash are never logged. Database errors carry the
# query's values (here: the token hash) unless they are hidden, so these paths log the error
# type only and close with 1011 (the browser then retries with backoff).

LEAK_TOKEN = "known-test-token-0123456789"


def _assert_no_token_in_log(caplog: pytest.LogCaptureFixture, token: str) -> None:
    assert token not in caplog.text
    assert hash_token(token) not in caplog.text
    assert "[parameters:" not in caplog.text


def test_database_error_in_handshake_closes_1011_without_logging_the_token(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(make_settings(tmp_path / "unmigrated.db"), clock=FakeClock())
    with caplog.at_level(logging.DEBUG), TestClient(app) as raw:
        raw.cookies.set(SESSION_COOKIE_NAME, LEAK_TOKEN)
        closed = expect_close(raw, GOOD)
    assert closed.code == 1011
    assert "WebSocket handshake failed (OperationalError)" in caplog.text
    assert "Traceback" not in caplog.text
    _assert_no_token_in_log(caplog, LEAK_TOKEN)


def test_database_error_in_session_recheck_closes_1011_without_logging_the_token(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    login(client)
    token = client.cookies[SESSION_COOKIE_NAME]
    with caplog.at_level(logging.DEBUG), client.websocket_connect("/ws", headers=GOOD) as ws:
        assert ws.receive_json()["type"] == "hello"
        db = sqlite3.connect(client.db_path)  # type: ignore[attr-defined]
        try:
            db.execute("DROP TABLE sessions")  # the next re-check (every 0.2 s) fails
            db.commit()
        finally:
            db.close()
        assert wait_for_close(ws).code == 1011
    assert "WebSocket feed: database error (OperationalError)" in caplog.text
    _assert_no_token_in_log(caplog, token)


def test_database_error_handler_closes_a_websocket_instead_of_crashing(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    # Starlette also runs the app's exception handlers for WebSocket routes; a WebSocket has
    # no HTTP method and cannot take a JSON response.
    @client.app.websocket("/ws-db-down")  # type: ignore[attr-defined]
    async def db_down(websocket: WebSocket) -> None:
        await websocket.accept()
        raise OperationalError("SELECT 1", {"token_hash": "PARAM-SENTINEL"}, Exception("down"))

    with caplog.at_level(logging.DEBUG):
        closed = expect_close(client, GOOD)  # the real /ws still works...
        assert closed.code == 4401
        with (
            client.websocket_connect("/ws-db-down") as ws,
            pytest.raises(WebSocketDisconnect) as exc,
        ):
            ws.receive_json()
    assert exc.value.code == 1011
    assert "Database unavailable on WEBSOCKET /ws-db-down (OperationalError)" in caplog.text
    assert "PARAM-SENTINEL" not in caplog.text
    assert "AttributeError" not in caplog.text


async def test_a_socket_uvicorn_already_closed_ends_the_feed_as_a_disconnect() -> None:
    # Seen in the Phase 3 integration run: uvicorn closed the socket itself (its keepalive
    # ping timed out) before the app read the disconnect, and the next heartbeat's send raised
    # RuntimeError, which the feed logged as "WebSocket feed failed" with a traceback. The
    # client is gone; that is a disconnect, not a server error.
    class ClosedByServer:
        application_state = WebSocketState.CONNECTED
        app = SimpleNamespace(
            state=SimpleNamespace(
                settings=SimpleNamespace(session_idle_minutes=60),
                ws_heartbeat_interval_s=1.0,
                ws_session_recheck_s=1.0,
                market_data=None,
            )
        )

        async def send_text(self, data: str) -> None:
            raise RuntimeError(
                "Unexpected ASGI message 'websocket.send', after sending 'websocket.close'."
            )

    conn = _Connection(ClosedByServer(), "token", START_TIME)  # type: ignore[arg-type]
    with pytest.raises(WebSocketDisconnect) as exc:
        await conn.send(WsPong(id="p1", server_time=START_TIME))
    assert exc.value.code == 1006


# --------------------------------------------------------------------------- grids_runtime vs REST


def test_the_next_grids_runtime_agrees_with_a_switch_on_or_off(make_client: AppFactory) -> None:
    # Right after a successful switch, the next push must say what the REST answer said (it
    # used to carry the old ``enabled`` for up to a second, and the stored status, which
    # contradicted its own runtime.status).
    from grid_helpers import grid_config_json
    from test_api_engine import paper_client

    client = paper_client(make_client)
    grid_id = client.post("/api/grids", json={"config": grid_config_json()}, headers=GOOD).json()[
        "id"
    ]
    app = client.app  # type: ignore[attr-defined]

    async def stop_the_engine_loop() -> None:
        # Only the API's own refresh may update the grid list from here on: the loop's
        # periodic one would hide a missing refresh.
        for task in list(app.state.engine_control._tasks):
            if task.get_name() == "engine:loop":
                task.cancel()

    client.portal.call(stop_the_engine_loop)  # type: ignore[attr-defined]
    client.portal.call(app.state.engine_loop.refresh_grid_rows)  # type: ignore[attr-defined]

    class Socket:
        application_state = WebSocketState.CONNECTED

    Socket.app = app  # type: ignore[attr-defined]
    conn = _Connection(Socket(), "token", START_TIME)  # type: ignore[arg-type]

    def entry() -> Any:
        return next(g for g in conn.grids_runtime().grids if g.id == grid_id)

    assert entry().enabled is False
    on = client.post(f"/api/grids/{grid_id}/enable", headers=GOOD)
    assert on.status_code == 200
    assert on.json()["enabled"] is True
    assert on.json()["status"] == on.json()["runtime"]["status"]
    pushed = entry()  # what the next heartbeat sends
    assert pushed.enabled is True
    assert pushed.status == pushed.runtime.status
    off = client.post(f"/api/grids/{grid_id}/disable", headers=GOOD)
    assert off.json()["enabled"] is False
    pushed = entry()
    assert pushed.enabled is False
    assert pushed.status == pushed.runtime.status
