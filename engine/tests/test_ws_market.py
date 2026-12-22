"""/ws market data: subscribe acks before data, errors with ids, limits, detach (§11)."""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

import pytest
from helpers import ALLOWED_ORIGIN, AppFactory, login
from market_fakes import FAKE_NOW, FakeMarketAdapter, make_book, perp_meta
from starlette.testclient import TestClient, WebSocketTestSession

from app.core.config import Settings
from app.domain.enums import VenueId
from app.domain.models import Ticker
from app.engine.market_data.config import HubConfig
from app.venues.base import MAIN_ACCOUNT
from app.venues.stubs import STUB_CLASSES

HL, BN = VenueId.HYPERLIQUID, VenueId.BINANCE
GOOD = {"Origin": ALLOWED_ORIGIN}
FAST = HubConfig(
    connect_retry_initial_s=0.02, health_check_s=0.02, ticker_push_s=0.05, book_push_s=0.05
)


def _adapters(settings: Settings) -> dict[Any, Any]:
    adapters: dict[Any, Any] = {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}
    hl = FakeMarketAdapter.for_venue(HL)(
        settings, markets=[perp_meta(HL, b) for b in ["BTC", "SOL"] + [f"C{i}" for i in range(110)]]
    )
    hl.tickers = [Ticker(venue=HL, symbol="SOL-PERP", mark=Decimal("109.67"), ts=FAKE_NOW)]
    adapters[(HL, MAIN_ACCOUNT)] = hl
    return adapters


def market_client(make_client: AppFactory, **overrides: Any) -> TestClient:
    overrides.setdefault("market_data_enabled", True)
    client = make_client(app_kwargs={"adapter_factory": _adapters, "hub_config": FAST}, **overrides)
    login(client)
    if overrides["market_data_enabled"]:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get("/api/market/status").json()["venues"][0]["state"] == "ready":
                break
            time.sleep(0.02)
    return client


def next_non_heartbeat(ws: WebSocketTestSession, limit: int = 200) -> dict[str, Any]:
    for _ in range(limit):
        message = ws.receive_json()
        # Heartbeats and (Phase 4) grids_runtime are periodic background messages.
        if message["type"] not in ("heartbeat", "grids_runtime"):
            return message
    raise AssertionError("no non-heartbeat message arrived")


def sub(
    id_: str, channel: str = "book", venue: str = "hyperliquid", symbol: str = "SOL-PERP", **kw: Any
) -> dict[str, Any]:
    return {
        "type": "subscribe",
        "id": id_,
        "channel": channel,
        "venue": venue,
        "symbol": symbol,
        **kw,
    }


def test_subscribe_is_acked_before_its_data(make_client: AppFactory) -> None:
    client = market_client(make_client)
    hl = client.app.state.adapters[(HL, MAIN_ACCOUNT)]  # type: ignore[attr-defined]
    hub = client.app.state.market_data  # type: ignore[attr-defined]
    # The pinned SOL-PERP book already holds data, so the subscribe pushes it at once.
    deadline = time.monotonic() + 5
    while "SOL-PERP" not in hl.book_handlers and time.monotonic() < deadline:
        time.sleep(0.01)
    from app.engine.market_data.streams import StreamKey

    hub.on_book(
        StreamKey("book", HL, "SOL-PERP"),
        make_book(
            HL,
            "SOL-PERP",
            bids=[("109.65", "12.40"), ("109.64", "3.02")],
            asks=[("109.66", "8.10")],
            seq=7,
        ),
    )
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.send_json(sub("s12", symbol="sol-perp", depth=1))
        ack = next_non_heartbeat(ws)
        assert ack == {
            "type": "subscribed",
            "id": "s12",
            "channel": "book",
            "venue": "hyperliquid",
            "symbol": "SOL-PERP",
            "timeframe": None,
        }
        book = next_non_heartbeat(ws)
        assert book["type"] == "book" and book["seq"] == 7
        assert book["bids"] == [["109.65", "12.40"]]  # depth 1, strings
        assert book["asks"] == [["109.66", "8.10"]]
        assert book["ts"].endswith("Z") and book["received_at"].endswith("Z")
        # a duplicate subscribe is acknowledged again and changes nothing
        ws.send_json(sub("s13"))
        assert next_non_heartbeat(ws)["id"] == "s13"
        ws.send_json(
            {
                "type": "unsubscribe",
                "id": "s14",
                "channel": "book",
                "venue": "hyperliquid",
                "symbol": "SOL-PERP",
            }
        )
        assert next_non_heartbeat(ws) == {
            "type": "unsubscribed",
            "id": "s14",
            "channel": "book",
            "venue": "hyperliquid",
            "symbol": "SOL-PERP",
            "timeframe": None,
        }
        # unsubscribing a key the connection does not hold is acknowledged too
        ws.send_json(
            {
                "type": "unsubscribe",
                "id": "s15",
                "channel": "trades",
                "venue": "binance",
                "symbol": "BTC-PERP",
            }
        )
        assert next_non_heartbeat(ws)["type"] == "unsubscribed"


def test_ticker_and_trades_subscriptions(make_client: AppFactory) -> None:
    client = market_client(make_client)
    deadline = time.monotonic() + 5
    while not client.get("/api/market/tickers").json()["tickers"] and time.monotonic() < deadline:
        time.sleep(0.02)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        ws.send_json(sub("t1", channel="ticker"))
        assert next_non_heartbeat(ws)["type"] == "subscribed"
        tickers = next_non_heartbeat(ws)
        assert tickers["type"] == "tickers"
        assert tickers["tickers"][0]["mark"] == "109.67"
        ws.send_json(sub("t2", channel="trades", symbol="BTC-PERP"))
        assert next_non_heartbeat(ws)["id"] == "t2"
        snapshot = next_non_heartbeat(ws)
        assert snapshot == {
            "type": "trades",
            "venue": "hyperliquid",
            "symbol": "BTC-PERP",
            "snapshot": True,
            "trades": [],
        }
        ws.send_json(sub("t3", channel="candles", symbol="BTC-PERP", timeframe="15m"))
        assert next_non_heartbeat(ws)["timeframe"] == "15m"


@pytest.mark.parametrize(
    ("message", "code", "text"),
    [
        (sub("e1", symbol="XYZ-PERP"), "unknown_market", "Unknown market XYZ-PERP on hyperliquid."),
        (
            sub("e2", symbol="SOL-USDC-PERP"),
            "unknown_market",
            "Unknown market SOL-USDC-PERP on hyperliquid.",
        ),
        (
            sub("e3", venue="okx"),
            "venue_unavailable",
            "OKX market data is not available right now: it arrives in Phase 6.",
        ),
        (
            sub("e4", venue="lighter"),
            "venue_unavailable",
            "Lighter market data is not available right now: adapter not built yet.",
        ),
        (
            sub("e5", venue="binance"),
            "venue_unavailable",
            "Binance market data is not available right now: switched off in MARKET_DATA_VENUES.",
        ),
    ],
)
def test_subscribe_errors_carry_the_request_id(
    make_client: AppFactory, message: dict[str, Any], code: str, text: str
) -> None:
    client = market_client(make_client, market_data_venues="hyperliquid,lighter")
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        ws.send_json(message)
        assert next_non_heartbeat(ws) == {
            "type": "error",
            "code": code,
            "message": text,
            "id": message["id"],
        }


BAD = (
    "Expected a ping, subscribe or unsubscribe message (docs/ARCHITECTURE.md, "
    "Phase 2 contract §11)."
)


@pytest.mark.parametrize(
    "message",
    [
        sub("b1", symbol="SOL-USDT-PERP"),  # does not parse
        sub("b2", channel="candles"),  # candles need a timeframe
        sub("b3", timeframe="1m"),  # only candles take one
        sub("b4", depth=0),
        sub("b5", depth=51),
        sub("b6", depth=20.0),
        sub("b7", channel="orders"),
        sub("b8", venue="kraken"),
        {**sub("b9"), "extra": True},
    ],
)
def test_malformed_subscribes_are_bad_messages(
    make_client: AppFactory, message: dict[str, Any]
) -> None:
    client = market_client(make_client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        ws.send_json(message)
        assert next_non_heartbeat(ws) == {
            "type": "error",
            "code": "bad_message",
            "message": BAD,
            "id": message["id"],
        }
        ws.send_json({"type": "ping", "id": "still-open"})
        assert next_non_heartbeat(ws)["id"] == "still-open"


def test_depth_is_ignored_for_other_channels(make_client: AppFactory) -> None:
    client = market_client(make_client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        ws.send_json(sub("d1", channel="trades", depth=999))
        assert next_non_heartbeat(ws)["type"] == "subscribed"


def test_market_data_switched_off(client: TestClient) -> None:
    login(client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        ws.send_json(sub("m1"))
        assert next_non_heartbeat(ws) == {
            "type": "error",
            "code": "market_data_disabled",
            "message": "Market data is switched off (MARKET_DATA_ENABLED=false).",
            "id": "m1",
        }
        ws.send_json({"type": "ping", "id": "p"})
        assert next_non_heartbeat(ws)["type"] == "pong"


def test_one_hundred_subscriptions_per_connection(make_client: AppFactory) -> None:
    client = market_client(make_client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        for i in range(100):
            if i == 55:
                time.sleep(2.5)  # stay inside the 60-message burst: let the bucket refill
            ws.send_json(sub(f"c{i}", channel="ticker", symbol=f"C{i}-PERP"))
        ws.send_json(sub("c100", channel="ticker", symbol="C100-PERP"))
        replies = []
        while len(replies) < 101:
            message = next_non_heartbeat(ws)
            if message["type"] in ("subscribed", "error"):
                replies.append(message)
        assert all(m["type"] == "subscribed" for m in replies[:100])
        assert replies[100] == {
            "type": "error",
            "code": "too_many_subscriptions",
            "message": "This connection already has 100 subscriptions.",
            "id": "c100",
        }


def test_client_messages_are_rate_limited(make_client: AppFactory) -> None:
    client = market_client(make_client)
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        for i in range(80):
            ws.send_json({"type": "ping", "id": f"p{i}"})
        replies = []
        while len(replies) < 80:
            message = next_non_heartbeat(ws)
            replies.append(message)
        limited = [m for m in replies if m["type"] == "error"]
        assert limited, "a burst of 80 must exceed the 60-message burst"
        assert all(m["code"] == "rate_limited" for m in limited)
        assert all(m["message"] == "Too many messages: at most 20 per second." for m in limited)
        assert {m["id"] for m in limited} <= {f"p{i}" for i in range(80)}
        assert sum(m["type"] == "pong" for m in replies) >= 60


def test_a_closed_connection_detaches_from_the_hub(make_client: AppFactory) -> None:
    client = market_client(make_client)
    hub = client.app.state.market_data  # type: ignore[attr-defined]
    with client.websocket_connect("/ws", headers=GOOD) as ws:
        ws.receive_json()
        ws.send_json(sub("x1", channel="trades", symbol="BTC-PERP"))
        assert next_non_heartbeat(ws)["type"] == "subscribed"
        assert len(hub._sink_keys) == 1
    deadline = time.monotonic() + 5
    while hub._sink_keys and time.monotonic() < deadline:
        time.sleep(0.01)
    assert hub._sink_keys == {}
