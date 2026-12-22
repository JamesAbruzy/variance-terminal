"""The app and its market data hub: lifecycle, real venue health in the heartbeat and status,
a venue that fails to connect, and the startup summary line."""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any

import pytest
from helpers import ALLOWED_ORIGIN, AppFactory, login, query_db
from market_fakes import FAKE_NOW, FakeMarketAdapter, perp_meta
from starlette.testclient import TestClient

from app.core.config import Settings
from app.domain.enums import VenueId
from app.domain.models import Ticker
from app.engine.market_data.config import HubConfig
from app.venues.base import MAIN_ACCOUNT
from app.venues.errors import VenueUnavailable
from app.venues.stubs import STUB_CLASSES

HL, LI, BN = VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE
FAST = HubConfig(connect_retry_initial_s=0.02, health_check_s=0.02, ticker_push_s=0.05)


def stubs_only(settings: Settings) -> dict[Any, Any]:
    return {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}


def with_fakes(*, failing: set[VenueId] = frozenset()) -> Any:  # type: ignore[assignment]
    def build(settings: Settings) -> dict[Any, Any]:
        adapters = stubs_only(settings)
        for venue in (HL, LI, BN):
            fake = FakeMarketAdapter.for_venue(venue)(settings, markets=[perp_meta(venue, "BTC")])
            fake.tickers = [
                Ticker(venue=venue, symbol="BTC-PERP", mark=Decimal("82794"), ts=FAKE_NOW)
            ]
            if venue in failing:
                fake.connect_errors = [VenueUnavailable("refused") for _ in range(1000)]
            adapters[(venue, MAIN_ACCOUNT)] = fake
        return adapters

    return build


def wait_for(check: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("condition never became true")


def test_startup_summary_names_market_data(
    make_client: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        make_client(market_data_venues="binance")
    assert "market_data=off venues=binance" in caplog.text


def test_all_placeholders_start_nothing_and_stay_disabled(make_client: AppFactory) -> None:
    client = make_client(
        market_data_enabled=True, app_kwargs={"adapter_factory": stubs_only, "hub_config": FAST}
    )
    login(client)
    status = client.get("/api/market/status").json()
    assert status["enabled"] is True
    assert [(v["id"], v["state"], v["last_error"]) for v in status["venues"]] == [
        ("hyperliquid", "disabled", "adapter not built yet"),
        ("lighter", "disabled", "adapter not built yet"),
        ("binance", "disabled", "adapter not built yet"),
    ]
    assert client.get("/api/health").status_code == 200


def test_fake_venues_report_real_health(make_client: AppFactory) -> None:
    client = make_client(
        market_data_enabled=True, app_kwargs={"adapter_factory": with_fakes(), "hub_config": FAST}
    )
    login(client)
    wait_for(
        lambda: all(
            v["state"] == "ready" for v in client.get("/api/market/status").json()["venues"]
        )
    )
    system = client.get("/api/system/status").json()
    connected = {v["id"]: v["connected"] for v in system["venues"]}
    assert connected == {
        "hyperliquid": True,
        "lighter": True,
        "variational": False,
        "risex": False,
        "binance": True,
        "okx": False,
        "bybit": False,
    }
    assert next(v for v in system["venues"] if v["id"] == "lighter")["latency_ms"] == 12
    wait_for(
        lambda: client.get("/api/system/status").json()["engine"]["last_venue_read_at"] is not None
    )
    with client.websocket_connect("/ws", headers={"Origin": ALLOWED_ORIGIN}) as ws:
        ws.receive_json()  # hello
        beat = ws.receive_json()
        assert beat["type"] == "heartbeat"
        assert [v["connected"] for v in beat["venues"]][:2] == [True, True]
        assert beat["engine"]["last_venue_read_at"] is not None
        assert beat["engine"]["armed"] is False  # still DISARMED: market data arms nothing


def test_a_venue_that_cannot_connect_does_not_stop_the_engine(make_client: AppFactory) -> None:
    client = make_client(
        market_data_enabled=True,
        app_kwargs={"adapter_factory": with_fakes(failing={LI}), "hub_config": FAST},
    )
    login(client)
    wait_for(lambda: client.get("/api/market/status").json()["venues"][0]["state"] == "ready")
    lighter = client.get("/api/market/status").json()["venues"][1]
    assert lighter["state"] == "error" and lighter["last_error"] == "refused"
    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/api/market/markets").status_code == 200


def test_shutdown_stops_the_hub_and_closes_the_adapters(make_client: AppFactory) -> None:
    client = make_client(
        market_data_enabled=True, app_kwargs={"adapter_factory": with_fakes(), "hub_config": FAST}
    )
    login(client)
    wait_for(
        lambda: all(
            v["state"] == "ready" for v in client.get("/api/market/status").json()["venues"]
        )
    )
    adapters = client.app.state.adapters  # type: ignore[attr-defined]
    client.__exit__(None, None, None)
    for venue in (HL, LI, BN):
        assert adapters[(venue, MAIN_ACCOUNT)].closed >= 1
    messages = [
        row[0] for row in query_db(client.db_path, "SELECT message FROM event_log ORDER BY id")
    ]  # type: ignore[attr-defined]
    assert messages[0].startswith("Engine started (DISARMED")
    assert "Hyperliquid market data connected" in messages
    assert messages[-1] == "Engine stopped"


def test_the_default_factory_is_used_when_none_is_given(client: TestClient) -> None:
    adapters = client.app.state.adapters  # type: ignore[attr-defined]
    assert len(adapters) == 7
    assert client.app.state.market_data.venues == []  # type: ignore[attr-defined]
