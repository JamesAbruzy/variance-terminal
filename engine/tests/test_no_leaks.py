"""No secret may appear in any HTTP body, header, WebSocket message or log line.

Every secret variable is set to a unique sentinel string through the real environment
(the same path production uses), then every endpoint and the WS feed are exercised.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx2
import pytest
from grid_helpers import grid_config_json
from helpers import (
    ALLOWED_ORIGIN,
    SESSION_COOKIE_NAME,
    TEST_PASSWORD,
    TEST_PASSWORD_HASH,
    AppFactory,
    query_db,
    sqlite_url,
)
from test_api_engine import paper_client

from app.auth.sessions import hash_token
from app.core.config import Settings
from app.core.log import DropSecretHeaders, configure_logging

SECRET_ENV_VARS = (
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

# SQLite URLs cannot carry a password, so the "secret" part of DATABASE_URL is a sentinel
# folder name: if the URL leaked anywhere, this string would show up.
DB_SENTINEL = "DBURL-SENTINEL-5c1e"


def test_no_secret_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_client: AppFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinels = {name: f"SENTINEL-{name}-a7f2" for name in SECRET_ENV_VARS}
    for name, value in sentinels.items():
        monkeypatch.setenv(name, value)
    db_dir = tmp_path / DB_SENTINEL
    db_dir.mkdir()
    monkeypatch.setenv("DATABASE_URL", sqlite_url(db_dir / "engine.db"))
    monkeypatch.setenv("OPERATOR_PASSWORD_HASH", TEST_PASSWORD_HASH)
    settings = Settings(_env_file=None)
    assert settings.binance_api_key is not None  # the sentinels really were loaded

    caplog.set_level(logging.DEBUG)
    client = make_client(settings=settings)
    seen: list[str] = []

    def record(response: object) -> None:
        seen.append(response.text)  # type: ignore[attr-defined]
        seen.append(json.dumps(list(response.headers.items())))  # type: ignore[attr-defined]

    record(client.get("/api/health"))
    record(client.get("/api/auth/me"))
    record(client.post("/api/auth/login", json={"password": "wrong password value"}))
    record(client.post("/api/auth/login", json={"password": TEST_PASSWORD, "x": 1}))
    record(
        client.post(
            "/api/auth/login",
            json={"password": TEST_PASSWORD},
            headers={"Origin": "https://evil.example"},
        )
    )
    login_response = client.post("/api/auth/login", json={"password": TEST_PASSWORD})
    assert login_response.status_code == 204
    token = login_response.cookies[SESSION_COOKIE_NAME]
    record(client.get("/api/auth/me"))
    record(client.get("/api/system/status"))
    venues = client.get("/api/venues")
    record(venues)
    assert {v["id"]: v["keys_configured"] for v in venues.json()} == {
        "hyperliquid": True,
        "lighter": True,
        "variational": False,
        "risex": True,
        "binance": True,
        "okx": True,
        "bybit": True,
    }
    for path in (
        "/api/market/markets",
        "/api/market/watchlist",
        "/api/market/tickers",
        "/api/market/candles?venue=binance&symbol=SOL-USDC-PERP&timeframe=1m",
        "/api/market/candles?venue=binance&symbol=bad&timeframe=1m",
        "/api/market/status",
    ):
        record(client.get(path))
    # The grid API (Phase 3). Market data is off here, so a save answers 503; the error
    # paths and the empty list must not leak anything either.
    grid = grid_config_json()
    record(client.get("/api/grids"))
    record(client.post("/api/grids", json={"config": grid}))
    record(client.post("/api/grids", json={"config": {**grid, "total_usd": 1.5}}))
    record(client.post("/api/grids/preview", json={"config": grid}))
    record(client.get("/api/grids/1"))
    record(client.put("/api/grids/1", json={"revision": 1, "config": grid}))
    record(client.delete("/api/grids/1"))
    # Phase 4: the engine control and trading views (market data is off here).
    record(client.get("/api/engine"))
    record(client.post("/api/engine/arm", json={"confirm": "ARM"}))
    record(client.post("/api/engine/discord/test"))
    record(client.get("/api/orders"))
    record(client.get("/api/positions"))
    record(client.get("/api/reconciliation"))
    record(client.get("/api/openapi.json"))
    record(client.get("/api/docs"))  # 404 now (no Swagger UI), but the body is still checked
    record(client.get("/api/nope"))
    record(client.delete("/api/venues"))

    with client.websocket_connect("/ws", headers={"Origin": ALLOWED_ORIGIN}) as ws:
        seen.append(ws.receive_text())  # hello
        seen.append(ws.receive_text())  # heartbeat
        ws.send_text("garbage")
        ws.send_json({"type": "ping", "id": "p1"})
        ws.send_json(
            {
                "type": "subscribe",
                "id": "s1",
                "channel": "book",
                "venue": "binance",
                "symbol": "SOL-USDC-PERP",
            }
        )
        for _ in range(8):
            seen.append(ws.receive_text())

    record(client.post("/api/auth/logout"))
    client.__exit__(None, None, None)  # shutdown logs too

    haystacks = {
        "responses and WS messages": "\n".join(seen),
        "log output": caplog.text,
    }
    secrets = {
        **sentinels,
        "DATABASE_URL": DB_SENTINEL,
        "OPERATOR_PASSWORD_HASH": TEST_PASSWORD_HASH,
        "password": TEST_PASSWORD,
        "wrong password": "wrong password value",
        "session token": token,
        "session token hash": hash_token(token),
    }
    for where, text in haystacks.items():
        for label, value in secrets.items():
            assert value not in text, f"{label} leaked into {where}"
    # The hash's distinctive prefix must not appear either (e.g. a partial print).
    assert "$argon2id$" not in "\n".join(haystacks.values())


# --------------------------------------------------------------------------- uvicorn debug logs


def _header_record(logger_name: str, fmt: str, *args: str) -> logging.LogRecord:
    # Built the way the websockets library logs handshake headers: format + separate args.
    return logging.getLogger(logger_name).makeRecord(
        logger_name, logging.DEBUG, __file__, 1, fmt, args, None
    )


@pytest.mark.parametrize("logger_name", ["uvicorn.error", "websockets.server"])
@pytest.mark.parametrize(
    ("fmt", "args"),
    [
        ("< %s: %s", ("cookie", "tt_session=SESSION-SENTINEL")),
        ("< %s: %s", ("Cookie", "tt_session=SESSION-SENTINEL")),
        ("< %s: %s", ("authorization", "Bearer SESSION-SENTINEL")),
        ("> %s: %s", ("set-cookie", "tt_session=SESSION-SENTINEL; HttpOnly")),
    ],
)
def test_debug_header_lines_with_credentials_are_dropped(
    logger_name: str, fmt: str, args: tuple[str, ...]
) -> None:
    configure_logging("debug")
    configure_logging("debug")  # twice, as tests and --reload do: still one filter
    target = logging.getLogger(logger_name)
    assert sum(isinstance(f, DropSecretHeaders) for f in target.filters) == 1
    assert not target.filter(_header_record(logger_name, fmt, *args))


def test_other_debug_header_lines_still_pass() -> None:
    configure_logging("debug")
    target = logging.getLogger("uvicorn.error")
    assert target.filter(_header_record("uvicorn.error", "< %s: %s", "origin", "http://x"))
    assert target.filter(_header_record("uvicorn.error", "Application startup complete."))


# --------------------------------------------------------------------------- the Discord webhook


ENV_TOKEN = "EnvWebhookToken-SENTINEL-Abc123_xyz-0001"
API_TOKEN = "ApiWebhookToken-SENTINEL-Def456_uvw-0002"
ENV_WEBHOOK = f"https://discord.com/api/webhooks/111111111111111111/{ENV_TOKEN}"
API_WEBHOOK = f"https://discord.com/api/webhooks/222222222222222222/{API_TOKEN}"


def test_the_discord_webhook_never_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_client: AppFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Set by the environment and through the API: neither webhook may appear in any
    response, WebSocket message, log line or event-log row (D-122)."""
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", ENV_WEBHOOK)
    monkeypatch.setenv("DATABASE_URL", sqlite_url(tmp_path / "hooks.db"))
    monkeypatch.setenv("OPERATOR_PASSWORD_HASH", TEST_PASSWORD_HASH)
    monkeypatch.setenv("MARKET_DATA_ENABLED", "true")
    monkeypatch.setenv("MARKET_DATA_VENUES", "lighter")
    settings = Settings(_env_file=None)
    answers = iter([204, 404, 204, 429, 500, 204] + [204] * 50)

    def discord(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(next(answers), json={"retry_after": 0.01})

    caplog.set_level(logging.DEBUG)
    client = paper_client(
        make_client,
        settings=settings,
        app_kwargs={"discord_transport": httpx2.MockTransport(discord)},
    )
    seen: list[str] = []

    def record(response: object) -> None:
        seen.append(response.text)  # type: ignore[attr-defined]
        seen.append(json.dumps(list(response.headers.items())))  # type: ignore[attr-defined]

    good = {"Origin": ALLOWED_ORIGIN}
    record(client.get("/api/engine"))
    record(client.post("/api/engine/discord/test", headers=good))
    record(client.put("/api/engine/discord", json={"url": API_WEBHOOK}, headers=good))
    record(client.put("/api/engine/discord", json={"url": API_WEBHOOK + "x?"}, headers=good))
    record(client.post("/api/engine/discord/test", headers=good))
    record(client.post("/api/engine/discord/test", headers=good))
    record(client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=good))
    record(client.put("/api/engine/settings", json={"auto_rearm": True}, headers=good))
    record(client.post("/api/engine/kill", headers=good))
    record(client.get("/api/engine"))
    record(client.delete("/api/engine/discord", headers=good))
    record(client.get("/api/engine"))
    for path in (
        "/api/system/status",
        "/api/orders",
        "/api/fills",
        "/api/positions",
        "/api/reconciliation",
        "/api/grids",
        "/api/venues",
    ):
        record(client.get(path))
    with client.websocket_connect("/ws", headers=good) as ws:
        for _ in range(4):
            seen.append(ws.receive_text())
    db_path = client.db_path  # type: ignore[attr-defined]
    client.__exit__(None, None, None)
    events = "\n".join(
        f"{row[0]} {row[1]}" for row in query_db(db_path, "SELECT message, data FROM event_log")
    )
    haystacks = {
        "responses and WS messages": "\n".join(seen),
        "log output": caplog.text,
        "event log": events,
    }
    for where, text in haystacks.items():
        for token in (ENV_TOKEN, API_TOKEN, "111111111111111111", "222222222222222222"):
            assert token not in text, f"a webhook leaked into {where}"
    # The hints are there (the last 4 characters only).
    assert "…0001" in "\n".join(seen)
