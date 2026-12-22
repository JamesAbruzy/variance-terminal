"""Login, logout, sessions, throttle and the origin check (contract §5 and §7)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import httpx2
import pytest
from argon2 import PasswordHasher
from helpers import (
    ALLOWED_ORIGIN,
    PROD_ORIGIN,
    SESSION_COOKIE_NAME,
    TEST_PASSWORD,
    AppFactory,
    FakeClock,
    create_schema,
    login,
    make_settings,
    query_db,
    use_session_token,
)
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import app.api.auth as auth_api
from app.auth.passwords import verify_password
from app.auth.sessions import SESSION_COOKIE_DEV, SESSION_COOKIE_PROD, session_cookie_name
from app.core.config import AppEnv
from app.core.errors import MSG_PASSWORD_HASH_INVALID, MSG_PASSWORD_NOT_CONFIGURED
from app.main import create_app


def parse_set_cookie(response: Any) -> dict[str, str]:
    """Return the session cookie's attributes with lowercase names (values as sent)."""
    header = response.headers["set-cookie"]
    cookie = SimpleCookie()
    cookie.load(header)
    morsel = cookie[SESSION_COOKIE_NAME]
    attrs = {key.lower(): value for key, value in morsel.items() if value}
    attrs["value"] = morsel.value
    attrs["raw"] = header
    return attrs


def error_code(response: Any) -> str:
    return response.json()["error"]["code"]


# --------------------------------------------------------------------------- login


def test_login_ok_sets_secure_session_cookie(client: TestClient) -> None:
    response = login(client)
    assert response.status_code == 204
    assert response.content == b""
    cookie = parse_set_cookie(response)
    raw = cookie["raw"].lower()
    assert "httponly" in raw
    assert "samesite=strict" in raw  # Starlette writes "strict" in lowercase
    assert "path=/" in raw
    assert "max-age=43200" in raw
    assert "secure" not in raw.replace("samesite", "")
    assert len(cookie["value"]) >= 43  # 32 random bytes, URL-safe base64


def test_cookie_secure_flag_only_when_configured(make_client: AppFactory) -> None:
    client = make_client(cookie_secure=True, session_ttl_hours=1)
    response = login(client)
    assert response.status_code == 204
    raw = response.headers["set-cookie"].lower()
    assert "; secure" in raw
    assert "max-age=3600" in raw


def test_wrong_password_is_401(client: TestClient) -> None:
    response = login(client, "definitely wrong password")
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "invalid_password", "message": "Wrong password."}}
    assert "set-cookie" not in response.headers


def test_me_after_login(client: TestClient, clock: FakeClock) -> None:
    login(client)
    response = client.get("/api/auth/me")
    assert response.status_code == 200
    assert response.json() == {
        "authenticated": True,
        "session_expires_at": "2026-10-10T00:00:00.000Z",  # login time + 12 h
        "idle_timeout_minutes": 60,
    }


def test_db_stores_only_sha256_of_token(client: TestClient) -> None:
    response = login(client)
    token = parse_set_cookie(response)["value"]
    rows = query_db(client.db_path, "SELECT * FROM sessions")  # type: ignore[attr-defined]
    assert len(rows) == 1
    flat = " ".join(str(value) for value in rows[0])
    assert token not in flat
    hashes = query_db(client.db_path, "SELECT token_hash FROM sessions")  # type: ignore[attr-defined]
    assert hashes == [(hashlib.sha256(token.encode()).hexdigest(),)]


def test_login_rotates_existing_session(client: TestClient) -> None:
    first = parse_set_cookie(login(client))["value"]
    second = parse_set_cookie(login(client))["value"]
    assert first != second
    rows = query_db(client.db_path, "SELECT token_hash FROM sessions")  # type: ignore[attr-defined]
    assert rows == [(hashlib.sha256(second.encode()).hexdigest(),)]
    use_session_token(client, first)
    assert client.get("/api/auth/me").status_code == 401


def test_login_purges_expired_sessions(client: TestClient, clock: FakeClock) -> None:
    login(client)
    client.cookies.clear()
    clock.advance(hours=13)
    login(client)
    rows = query_db(client.db_path, "SELECT COUNT(*) FROM sessions")  # type: ignore[attr-defined]
    assert rows == [(1,)]


def test_login_events_are_logged_without_secrets(client: TestClient) -> None:
    login(client, "wrong password here")
    response = login(client)
    token = parse_set_cookie(response)["value"]
    rows = query_db(
        client.db_path,  # type: ignore[attr-defined]
        "SELECT level, source, message, data FROM event_log WHERE source = 'auth' ORDER BY id",
    )
    assert [row[:3] for row in rows] == [
        ("warning", "auth", "Login failed"),
        ("info", "auth", "Login succeeded"),
    ]
    for row in rows:
        assert row[3] == '{"client_ip": "testclient"}'
        text = str(row)
        assert TEST_PASSWORD not in text
        assert "wrong password here" not in text
        assert token not in text


# --------------------------------------------------------------------------- validation order


@pytest.mark.parametrize(
    ("body", "loc", "msg_part"),
    [
        ({}, ["body", "password"], "Field required"),
        ({"password": ""}, ["body", "password"], "at least 1"),
        ({"password": "x" * 1025}, ["body", "password"], "at most 1024"),
        ({"password": "long enough pw", "extra": 1}, ["body", "extra"], "Extra inputs"),
        ({"password": 123456789012}, ["body", "password"], "valid string"),
    ],
)
def test_login_body_validation(
    client: TestClient, body: dict[str, Any], loc: list[str], msg_part: str
) -> None:
    response = client.post("/api/auth/login", json=body)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["message"] == "Invalid request."
    assert any(f["loc"] == loc and msg_part in f["msg"] for f in error["fields"]), error
    # The submitted value is never echoed back.
    assert "x" * 50 not in response.text
    assert "long enough pw" not in response.text


def test_invalid_json_body_is_422(client: TestClient) -> None:
    response = client.post(
        "/api/auth/login", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert error_code(response) == "validation_error"


def test_hash_missing_is_503(make_client: AppFactory) -> None:
    client = make_client(operator_password_hash=None)
    response = login(client)
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "operator_password_not_configured",
            "message": MSG_PASSWORD_NOT_CONFIGURED,
        }
    }
    assert MSG_PASSWORD_NOT_CONFIGURED == (
        "Operator password is not configured. Run the hash-password command (README, "
        '"Troubleshooting sign-in") and set OPERATOR_PASSWORD_HASH.'
    )
    # Never a bare "python -m ...": pasted into a shell, that runs the system Python.
    assert "python -m" not in MSG_PASSWORD_NOT_CONFIGURED
    assert client.get("/api/health").status_code == 200  # health still works


@pytest.mark.parametrize(
    "bad_hash",
    [
        "not-a-hash",
        "$argon2id$garbage",
        "$argon2i$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2g",  # argon2i, not argon2id
        "$2b$12$abcdefghijklmnopqrstuuu",  # bcrypt
        # What Docker Compose leaves of "$argon2id$v=19$m=65536,..." pasted WITHOUT quotes:
        # every "$name" is replaced by an empty string.
        "=19=65536,t=3,p=4/abc+def",
    ],
)
def test_invalid_hash_is_503(
    make_client: AppFactory, caplog: pytest.LogCaptureFixture, bad_hash: str
) -> None:
    with caplog.at_level(logging.WARNING, logger="app"):
        client = make_client(operator_password_hash=bad_hash)
    response = login(client)
    assert response.status_code == 503
    assert response.json()["error"]["message"] == MSG_PASSWORD_HASH_INVALID
    assert MSG_PASSWORD_HASH_INVALID == (
        "OPERATOR_PASSWORD_HASH is not a valid argon2id hash. In .env the line must look like "
        "OPERATOR_PASSWORD_HASH='...' with single quotes (without them Docker Compose deletes "
        "parts of the hash). If it already does, regenerate it with the hash-password command "
        '(README, "Troubleshooting sign-in").'
    )
    # The startup warning points at the most likely cause first, without echoing the value.
    assert "single quotes" in caplog.text
    assert bad_hash not in caplog.text


def test_validation_comes_before_missing_hash(make_client: AppFactory) -> None:
    client = make_client(operator_password_hash=None)
    assert client.post("/api/auth/login", json={}).status_code == 422


def test_origin_comes_before_validation(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={}, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


# --------------------------------------------------------------------------- throttle


def test_throttle_after_five_failures(client: TestClient, clock: FakeClock) -> None:
    for _ in range(5):
        assert login(client, "wrong password!").status_code == 401
    sixth = login(client, "wrong password!")
    assert sixth.status_code == 429
    assert sixth.headers["retry-after"] == "900"
    error = sixth.json()["error"]
    assert error == {
        "code": "too_many_attempts",
        "message": "Too many failed sign-in attempts. Try again in 900 seconds.",
        "retry_after": 900,
    }
    # Even the right password is refused (and not checked) while throttled.
    assert login(client).status_code == 429
    # Attempts while throttled are not counted: the wait shrinks as time passes.
    clock.advance(minutes=10)
    later = login(client)
    assert later.status_code == 429
    assert later.headers["retry-after"] == "300"
    # Once the oldest failure leaves the 15-minute window, login works again.
    clock.advance(minutes=5)
    assert login(client).status_code == 204


def test_throttle_is_logged(client: TestClient) -> None:
    for _ in range(6):
        login(client, "wrong password!")
    rows = query_db(
        client.db_path,  # type: ignore[attr-defined]
        "SELECT level, message FROM event_log WHERE message = 'Login throttled'",
    )
    assert rows == [("warning", "Login throttled")]


def test_success_resets_failures(client: TestClient) -> None:
    for _ in range(4):
        login(client, "wrong password!")
    assert login(client).status_code == 204
    for _ in range(4):
        assert login(client, "wrong password!").status_code == 401
    assert login(client).status_code == 204


def test_throttle_respects_settings(make_client: AppFactory, clock: FakeClock) -> None:
    client = make_client(login_max_failures=2, login_window_minutes=1)
    login(client, "wrong password!")
    login(client, "wrong password!")
    response = login(client)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "60"
    clock.advance(seconds=59.5)
    assert login(client).headers["retry-after"] == "1"  # rounded up, at least 1
    clock.advance(seconds=0.5)
    assert login(client).status_code == 204


def test_throttle_logged_once_per_block(client: TestClient, clock: FakeClock) -> None:
    # A flood of throttled attempts must not grow the event log without limit.
    for _ in range(5):
        login(client, "wrong password!")
    for _ in range(20):
        assert login(client, "wrong password!").status_code == 429
    sql = "SELECT COUNT(*) FROM event_log WHERE message = 'Login throttled'"
    assert query_db(client.db_path, sql) == [(1,)]  # type: ignore[attr-defined]
    # A new block (after the window, five new failures) is reported again.
    clock.advance(minutes=15)
    for _ in range(5):
        login(client, "wrong password!")
    assert login(client, "wrong password!").status_code == 429
    assert query_db(client.db_path, sql) == [(2,)]  # type: ignore[attr-defined]


def test_throttle_is_global_not_per_ip(tmp_path: Path, clock: FakeClock) -> None:
    # uvicorn trusts X-Forwarded-For whenever it trusts proxy headers (the plain dev command
    # does for 127.0.0.1), so a client could pick a fresh "IP" per attempt. One global key
    # means that buys nothing.
    db_path = tmp_path / "global.db"
    create_schema(db_path)
    app = create_app(make_settings(db_path), clock=clock)
    proxied = ProxyHeadersMiddleware(app, trusted_hosts="*")
    with TestClient(proxied) as client:  # type: ignore[arg-type]
        for i in range(5):
            spoofed = {"X-Forwarded-For": f"10.9.9.{i}"}
            assert login(client, "wrong password!", headers=spoofed).status_code == 401
        other = {"X-Forwarded-For": "10.0.0.9"}
        assert login(client, headers=other).status_code == 429  # even the right password
        assert login(client).status_code == 429
    # The (client-chosen) IP is still recorded, for information only.
    rows = query_db(db_path, "SELECT data FROM event_log WHERE message = 'Login failed'")
    assert rows[0] == ('{"client_ip": "10.9.9.0"}',)


async def test_concurrent_logins_cannot_bypass_the_throttle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before the login lock, 20 parallel wrong passwords were ALL checked (no 429 at all),
    # and each argon2 check holds 64 MiB of memory at the same time.
    calls = 0
    running = 0
    max_running = 0
    guard = threading.Lock()

    def counting_verify(password_hash: str, password: str) -> bool:
        nonlocal calls, running, max_running
        with guard:
            calls += 1
            running += 1
            max_running = max(max_running, running)
        try:
            time.sleep(0.02)  # give other requests every chance to overlap
            return verify_password(password_hash, password)
        finally:
            with guard:
                running -= 1

    monkeypatch.setattr(auth_api, "verify_password", counting_verify)
    db_path = tmp_path / "race.db"
    create_schema(db_path)
    app = create_app(make_settings(db_path, login_max_failures=5))
    transport = httpx2.ASGITransport(app=app, client=("10.0.0.9", 1234))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=transport, base_url="http://test") as http,
    ):
        responses = await asyncio.gather(
            *(http.post("/api/auth/login", json={"password": "wrong password!"}) for _ in range(20))
        )
    codes = sorted(response.status_code for response in responses)
    assert codes == [401] * 5 + [429] * 15
    assert calls == 5  # throttled requests never reach argon2
    assert max_running == 1  # one password check at a time
    sql = "SELECT COUNT(*) FROM event_log WHERE message = 'Login throttled'"
    assert query_db(db_path, sql) == [(1,)]


# --------------------------------------------------------------------------- password change

OTHER_PASSWORD_HASH = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(
    "a completely different password"
)


def test_changing_the_password_hash_ends_old_sessions(make_client: AppFactory) -> None:
    client = make_client()
    db_path: Path = client.db_path  # type: ignore[attr-defined]
    http_token = parse_set_cookie(login(client))["value"]
    # The operator changes OPERATOR_PASSWORD_HASH and restarts: same database, new hash.
    new_settings = make_settings(db_path, operator_password_hash=OTHER_PASSWORD_HASH)
    restarted = make_client(settings=new_settings)

    use_session_token(restarted, http_token)
    response = restarted.get("/api/auth/me")
    assert response.status_code == 401
    assert error_code(response) == "not_authenticated"
    assert query_db(db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]  # deleted on discovery

    # The live feed refuses an old session too.
    ws_token = parse_set_cookie(login(client))["value"]
    use_session_token(restarted, ws_token)
    with (
        restarted.websocket_connect("/ws", headers={"Origin": ALLOWED_ORIGIN}) as ws,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        ws.receive_json()
    assert closed.value.code == 4401
    assert query_db(db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]


def test_same_password_hash_keeps_sessions_across_restarts(make_client: AppFactory) -> None:
    # A plain restart (or the dev --reload loop) must not sign the operator out.
    client = make_client()
    token = parse_set_cookie(login(client))["value"]
    db_path: Path = client.db_path  # type: ignore[attr-defined]
    restarted = make_client(settings=make_settings(db_path))
    use_session_token(restarted, token)
    assert restarted.get("/api/auth/me").status_code == 200


# --------------------------------------------------------------------------- logout & expiry


def test_logout_deletes_session_and_clears_cookie(client: TestClient) -> None:
    token = parse_set_cookie(login(client))["value"]
    response = client.post("/api/auth/logout")
    assert response.status_code == 204
    raw = response.headers["set-cookie"].lower()
    assert raw.startswith(f'{SESSION_COOKIE_NAME}="";') or raw.startswith(
        f"{SESSION_COOKIE_NAME}=;"
    )
    for part in ("max-age=0", "path=/", "httponly", "samesite=strict"):
        assert part in raw
    assert query_db(client.db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]  # type: ignore[attr-defined]
    # The old cookie no longer works.
    use_session_token(client, token)
    response = client.get("/api/auth/me")
    assert response.status_code == 401
    assert error_code(response) == "not_authenticated"
    rows = query_db(
        client.db_path,  # type: ignore[attr-defined]
        "SELECT message FROM event_log WHERE message = 'Logged out'",
    )
    assert rows == [("Logged out",)]


def test_logout_is_idempotent(client: TestClient) -> None:
    assert client.post("/api/auth/logout").status_code == 204  # no cookie at all
    use_session_token(client, "unknown-token")
    response = client.post("/api/auth/logout")
    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()
    rows = query_db(
        client.db_path,  # type: ignore[attr-defined]
        "SELECT COUNT(*) FROM event_log WHERE message = 'Logged out'",
    )
    assert rows == [(0,)]


def test_logout_secure_cookie_when_configured(make_client: AppFactory) -> None:
    client = make_client(cookie_secure=True)
    response = client.post("/api/auth/logout")
    assert "; secure" in response.headers["set-cookie"].lower()


def test_logout_checks_origin(client: TestClient) -> None:
    login(client)
    response = client.post("/api/auth/logout", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert client.get("/api/auth/me").status_code == 200  # still signed in


def test_idle_expiry(client: TestClient, clock: FakeClock) -> None:
    login(client)
    clock.advance(minutes=61)
    response = client.get("/api/auth/me")
    assert response.status_code == 401
    assert error_code(response) == "not_authenticated"
    assert query_db(client.db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]  # type: ignore[attr-defined]


def test_activity_resets_idle_timer(client: TestClient, clock: FakeClock) -> None:
    login(client)
    for _ in range(3):
        clock.advance(minutes=59)
        assert client.get("/api/system/status").status_code == 200


def test_absolute_expiry(client: TestClient, clock: FakeClock) -> None:
    login(client)
    # Stay active every 50 minutes; the session still ends 12 h after login.
    for _ in range(14):  # 14 x 50 min = 11 h 40 min
        clock.advance(minutes=50)
        assert client.get("/api/auth/me").status_code == 200
    clock.advance(minutes=20)  # exactly 12 h
    assert client.get("/api/auth/me").status_code == 401
    assert query_db(client.db_path, "SELECT COUNT(*) FROM sessions") == [(0,)]  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- origin check


@pytest.mark.parametrize(
    "origin", ["https://evil.example", "null", "http://127.0.0.1:5174", "http://127.0.0.1"]
)
def test_bad_origin_is_403(client: TestClient, origin: str) -> None:
    response = login(client, headers={"Origin": origin})
    assert response.status_code == 403
    assert response.json() == {
        "error": {"code": "origin_not_allowed", "message": "Request origin is not allowed."}
    }
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "origin", [ALLOWED_ORIGIN, "http://localhost:5173/", "HTTP://LOCALHOST:5173"]
)
def test_allowed_origin_passes(client: TestClient, origin: str) -> None:
    assert login(client, headers={"Origin": origin}).status_code == 204


@pytest.mark.parametrize("origin", [PROD_ORIGIN, "HTTP://LOCALHOST:8080", "http://localhost:8080/"])
def test_prod_allows_the_tunnel_origin(make_client: AppFactory, origin: str) -> None:
    client = make_client(app_env="prod")
    assert login(client, headers={"Origin": origin}).status_code == 204


@pytest.mark.parametrize("origin", [PROD_ORIGIN, "http://localhost:8080"])
def test_dev_refuses_the_tunnel_origin(client: TestClient, origin: str) -> None:
    # Each mode trusts only the origin it serves (cookies are shared across localhost ports).
    assert login(client, headers={"Origin": origin}).status_code == 403
    assert client.post("/api/auth/logout", headers={"Origin": origin}).status_code == 403


@pytest.mark.parametrize("origin", [ALLOWED_ORIGIN, "http://localhost:5173"])
def test_prod_refuses_the_vite_dev_origin(make_client: AppFactory, origin: str) -> None:
    # Any other local Vite project runs on :5173 too; it must not reach the VPS engine.
    client = make_client(app_env="prod")
    assert login(client).status_code == 204  # signed in (no Origin header: curl-like)
    assert login(client, headers={"Origin": origin}).status_code == 403
    assert client.post("/api/auth/logout", headers={"Origin": origin}).status_code == 403
    assert client.get("/api/auth/me").status_code == 200  # still signed in
    with (
        client.websocket_connect("/ws", headers={"Origin": origin}) as ws,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        ws.receive_json()
    assert closed.value.code == 4403


def test_missing_origin_is_allowed(client: TestClient) -> None:
    assert login(client).status_code == 204


def test_origin_not_checked_for_get(client: TestClient) -> None:
    response = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert response.status_code == 200


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_other_unsafe_methods_check_origin(client: TestClient, method: str) -> None:
    response = client.request(method, "/api/venues", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    response = client.request(method, "/api/venues", headers={"Origin": ALLOWED_ORIGIN})
    assert response.status_code == 405


def test_custom_allowed_origins(make_client: AppFactory) -> None:
    client = make_client(allowed_origins="http://127.0.0.1:9999")
    assert login(client, headers={"Origin": ALLOWED_ORIGIN}).status_code == 403
    assert login(client, headers={"Origin": "http://127.0.0.1:9999"}).status_code == 204


def test_wrong_password_with_unhashed_value_in_cookie_does_not_leak(client: TestClient) -> None:
    login(client)
    # A request with a garbage cookie gets a clean 401, never a 500.
    use_session_token(client, "x" * 5000)
    assert client.get("/api/auth/me").status_code == 401
    assert TEST_PASSWORD not in client.get("/api/auth/me").text


# --------------------------------------------------------------------------- cookie per APP_ENV


def test_session_cookie_name_depends_on_app_env() -> None:
    # Cookies are kept per host, not per port: dev (127.0.0.1:5173) and the VPS tunnel
    # (127.0.0.1:8080) would overwrite each other's session with one shared name.
    assert session_cookie_name(AppEnv.PROD) == SESSION_COOKIE_PROD == "tt_session"
    assert session_cookie_name(AppEnv.DEV) == SESSION_COOKIE_DEV == "tt_session_dev"


def test_prod_uses_tt_session_and_ignores_the_dev_cookie(make_client: AppFactory) -> None:
    prod = make_client(app_env="prod")
    response = login(prod)
    assert response.headers["set-cookie"].startswith(f"{SESSION_COOKIE_PROD}=")
    token = response.cookies[SESSION_COOKIE_PROD]
    prod.cookies.clear()
    prod.cookies.set(SESSION_COOKIE_DEV, token)  # right token, but under the dev name
    assert prod.get("/api/auth/me").status_code == 401
    prod.cookies.clear()
    prod.cookies.set(SESSION_COOKIE_PROD, token)
    assert prod.get("/api/auth/me").status_code == 200


def test_dev_and_prod_sessions_coexist_in_one_browser(make_client: AppFactory) -> None:
    # A browser sends BOTH cookies to every 127.0.0.1 port; each engine reads only its own.
    dev = make_client()
    prod = make_client(app_env="prod")
    dev_token = login(dev).cookies[SESSION_COOKIE_DEV]
    prod_token = login(prod).cookies[SESSION_COOKIE_PROD]
    for client in (dev, prod):
        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE_DEV, dev_token)
        client.cookies.set(SESSION_COOKIE_PROD, prod_token)
        assert client.get("/api/auth/me").status_code == 200
    # Signing out of dev clears only the dev cookie; the prod session keeps working.
    response = dev.post("/api/auth/logout")
    assert response.headers["set-cookie"].lower().startswith(f"{SESSION_COOKIE_DEV}=")
    assert dev.get("/api/auth/me").status_code == 401
    assert prod.get("/api/auth/me").status_code == 200
