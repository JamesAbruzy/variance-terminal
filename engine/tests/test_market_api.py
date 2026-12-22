"""GET /api/market/*: shapes, errors (404, 422, 429, 503) and the switched-off mode."""

from __future__ import annotations

import time
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from helpers import AppFactory, login
from market_fakes import (
    FAKE_NOW,
    FakeMarketAdapter,
    make_candle,
    make_funding,
    perp_meta,
    spot_meta,
)
from starlette.testclient import TestClient

from app.core.config import Settings
from app.domain.enums import Timeframe, VenueId
from app.domain.models import Ticker
from app.engine.market_data.config import HubConfig
from app.venues.base import MAIN_ACCOUNT
from app.venues.errors import (
    UnknownSymbolError,
    VenueDataError,
    VenueRateLimited,
    VenueUnavailable,
)
from app.venues.stubs import STUB_CLASSES

HL, LI, BN = VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE
FAST = HubConfig(connect_retry_initial_s=0.02, health_check_s=0.02, ticker_push_s=0.05)
ISO_Z = "Z"


def _adapters(settings: Settings) -> dict[Any, Any]:
    hl = FakeMarketAdapter.for_venue(HL)(
        settings, markets=[perp_meta(HL, "BTC"), perp_meta(HL, "SOL"), spot_meta(HL, "HYPE")]
    )
    hl.tickers = [
        Ticker(
            venue=HL,
            symbol="SOL-PERP",
            mid=Decimal("109.675"),
            mark=Decimal("109.67"),
            volume_24h_quote=Decimal("112193451.5923001319"),
            funding=make_funding(HL, "SOL-PERP", "0.000009941"),
            ts=FAKE_NOW,
        )
    ]
    hl.candles[("SOL-PERP", Timeframe.M1)] = [
        make_candle(
            HL,
            "SOL-PERP",
            Timeframe.M1,
            FAKE_NOW + timedelta(minutes=i),
            close="109.633",
            closed=i == 0,
        )
        for i in range(2)
    ]
    bn = FakeMarketAdapter.for_venue(BN)(
        settings,
        markets=[
            perp_meta(BN, "SOL"),
            perp_meta(BN, "SOL", "USDC", tick_size=Decimal("0.0100")),
            spot_meta(BN, "SOL", "USDC"),
        ],
    )
    adapters: dict[Any, Any] = {
        (venue, MAIN_ACCOUNT): STUB_CLASSES[venue](settings) for venue in VenueId
    }
    adapters[(HL, MAIN_ACCOUNT)] = hl
    adapters[(BN, MAIN_ACCOUNT)] = bn
    return adapters  # Lighter stays a placeholder stub: "adapter not built yet"


def market_client(make_client: AppFactory, **overrides: Any) -> TestClient:
    overrides.setdefault("market_data_enabled", True)
    client = make_client(app_kwargs={"adapter_factory": _adapters, "hub_config": FAST}, **overrides)
    login(client)
    if overrides["market_data_enabled"]:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            states = {
                v["id"]: v["state"] for v in client.get("/api/market/status").json()["venues"]
            }
            if states.get("hyperliquid") == "ready" and states.get("binance") in (
                "ready",
                "disabled",
            ):
                break
            time.sleep(0.02)
    return client


def adapter(client: TestClient, venue: VenueId) -> Any:
    return client.app.state.adapters[(venue, MAIN_ACCOUNT)]  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- auth and headers


@pytest.mark.parametrize(
    "path",
    [
        "/api/market/markets",
        "/api/market/watchlist",
        "/api/market/tickers",
        "/api/market/candles?venue=hyperliquid&symbol=SOL-PERP&timeframe=1m",
        "/api/market/status",
    ],
)
def test_every_endpoint_needs_a_session(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "not_authenticated"


def test_responses_are_not_cached(make_client: AppFactory) -> None:
    client = market_client(make_client)
    assert client.get("/api/market/markets").headers["cache-control"] == "no-store"


# --------------------------------------------------------------------------- shapes


def test_markets(make_client: AppFactory) -> None:
    client = market_client(make_client)
    body = client.get("/api/market/markets").json()
    assert [(v["id"], v["state"], v["error"]) for v in body["venues"]] == [
        ("hyperliquid", "ready", None),
        ("lighter", "disabled", "adapter not built yet"),
        ("binance", "ready", None),
    ]
    assert body["venues"][0]["market_count"] == 3
    assert body["venues"][0]["markets_loaded_at"].endswith(ISO_Z)
    symbols = [(m["venue"], m["symbol"]) for m in body["markets"]]
    assert symbols == [
        ("hyperliquid", "BTC-PERP"),
        ("hyperliquid", "SOL-PERP"),
        ("hyperliquid", "HYPE/USDC"),
        ("binance", "SOL-PERP"),
        ("binance", "SOL-USDC-PERP"),
        ("binance", "SOL/USDC"),
    ]
    usdc = body["markets"][4]
    assert usdc == {
        "venue": "binance",
        "symbol": "SOL-USDC-PERP",
        "venue_symbol": "SOLUSDC",
        "market_type": "perp",
        "base": "SOL",
        "quote": "USDC",
        "tick_size": "0.0100",  # a string, trailing zeros kept
        "lot_size": "0.001",
        "min_size": "0.001",
        "min_notional": "10",
        "max_leverage": None,
        "maker_fee": None,
        "taker_fee": None,
        "max_price_sig_figs": None,
        "asset": "SOL",
        "asset_note": None,
    }
    spot = client.get("/api/market/markets", params={"venue": "binance", "market_type": "spot"})
    assert [m["symbol"] for m in spot.json()["markets"]] == ["SOL/USDC"]
    assert len(spot.json()["venues"]) == 3


def test_watchlist(make_client: AppFactory) -> None:
    client = market_client(make_client)
    body = client.get("/api/market/watchlist").json()
    assert body["bases"] == ["BTC", "ETH", "SOL", "HYPE", "LIT", "PRL"]
    assert body["entries"] == [
        {
            "venue": "hyperliquid",
            "symbol": "BTC-PERP",
            "base": "BTC",
            "quote": "USDC",
            "market_type": "perp",
            "asset": "BTC",
            "asset_note": None,
        },
        {
            "venue": "hyperliquid",
            "symbol": "SOL-PERP",
            "base": "SOL",
            "quote": "USDC",
            "market_type": "perp",
            "asset": "SOL",
            "asset_note": None,
        },
        {
            "venue": "binance",
            "symbol": "SOL-PERP",
            "base": "SOL",
            "quote": "USDT",
            "market_type": "perp",
            "asset": "SOL",
            "asset_note": None,
        },
        {
            "venue": "binance",
            "symbol": "SOL-USDC-PERP",
            "base": "SOL",
            "quote": "USDC",
            "market_type": "perp",
            "asset": "SOL",
            "asset_note": None,
        },
    ]


def test_tickers(make_client: AppFactory) -> None:
    client = market_client(make_client)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not client.get("/api/market/tickers").json()["tickers"]:
        time.sleep(0.02)
    body = client.get("/api/market/tickers").json()
    assert body["server_time"].endswith(ISO_Z)
    (row,) = body["tickers"]
    assert row["venue"] == "hyperliquid" and row["symbol"] == "SOL-PERP"
    assert row["mid"] == "109.675" and row["mark"] == "109.67"
    assert row["volume_24h_quote"] == "112193451.5923001319"
    assert row["funding"] == {
        "rate": "0.000009941",
        "interval_hours": 1,
        "rate_1h": "0.000009941",
        "next_funding_time": None,
        "unit_confirmed": False,
    }
    assert row["price_source"] is None and row["bid"] is None
    filtered = client.get("/api/market/tickers", params={"venue": "binance"}).json()
    assert filtered["tickers"] == []


def test_candles(make_client: AppFactory) -> None:
    client = market_client(make_client)
    response = client.get(
        "/api/market/candles",
        params={"venue": "hyperliquid", "symbol": "sol-perp", "timeframe": "1m"},
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["venue"], body["symbol"], body["timeframe"]) == ("hyperliquid", "SOL-PERP", "1m")
    assert body["candles"][0] == {
        "open_time": "2026-10-10T12:00:00.000Z",
        "open": "109.633",
        "high": "109.633",
        "low": "109.633",
        "close": "109.633",
        "volume": "1.5",
        "closed": True,
    }
    assert body["candles"][1]["closed"] is False
    called = adapter(client, HL).called("get_candles")
    assert called == [("SOL-PERP", Timeframe.M1, None, 500)]


def test_candles_end_and_limit_are_passed(make_client: AppFactory) -> None:
    client = market_client(make_client)
    response = client.get(
        "/api/market/candles",
        params={
            "venue": "hyperliquid",
            "symbol": "SOL-PERP",
            "timeframe": "1m",
            "limit": 1,
            "end": "2026-10-10T12:01:00.000Z",
        },
    )
    assert response.status_code == 200
    assert len(response.json()["candles"]) == 1
    (_symbol, _tf, end, limit) = adapter(client, HL).called("get_candles")[-1]
    assert end == FAKE_NOW + timedelta(minutes=1) and limit == 1


def test_status(make_client: AppFactory) -> None:
    client = market_client(make_client)
    body = client.get("/api/market/status").json()
    assert body["enabled"] is True and body["server_time"].endswith(ISO_Z)
    venues = {v["id"]: v for v in body["venues"]}
    assert list(venues) == ["hyperliquid", "lighter", "binance"]
    hl = venues["hyperliquid"]
    assert hl["state"] == "ready" and hl["connected"] is True
    assert hl["links"][0]["name"] == "ws" and hl["links"][0]["latency_ms"] == 12
    assert hl["subscriptions"] == {"book": 2, "trades": 0, "candles": 0}  # the pinned books
    assert {b["symbol"] for b in hl["books"]} == {"BTC-PERP", "SOL-PERP"}
    assert venues["lighter"]["state"] == "disabled"
    assert venues["lighter"]["last_error"] == "adapter not built yet"
    assert venues["lighter"]["rest_budget"] is None
    # The budget names its unit (Phase 3): the fakes keep the base class's "weight".
    assert hl["rest_budget"] == {
        "limit": 600,
        "remaining": 600,
        "window_seconds": 60,
        "unit": "weight",
    }


def _prl_adapters(settings: Settings) -> dict[Any, Any]:
    adapters: dict[Any, Any] = {
        (venue, MAIN_ACCOUNT): STUB_CLASSES[venue](settings) for venue in VenueId
    }
    adapters[(LI, MAIN_ACCOUNT)] = FakeMarketAdapter.for_venue(LI)(
        settings, markets=[perp_meta(LI, "PRL"), perp_meta(LI, "BB")]
    )
    adapters[(BN, MAIN_ACCOUNT)] = FakeMarketAdapter.for_venue(BN)(
        settings, markets=[perp_meta(BN, "PRL"), perp_meta(BN, "SOL")]
    )
    return adapters


def test_markets_carry_their_asset_and_the_clash_note(make_client: AppFactory) -> None:
    # D-075: the owner's PRL is Lighter's. Binance's PRL is a different coin, tagged in the
    # market list (the static table only); BB stays apart on both venues (D-076).
    client = make_client(
        app_kwargs={"adapter_factory": _prl_adapters, "hub_config": FAST},
        market_data_enabled=True,
        market_data_venues="lighter,binance",
    )
    login(client)
    deadline = time.monotonic() + 5
    body: dict[str, Any] = {}
    while time.monotonic() < deadline:
        body = client.get("/api/market/markets").json()
        if len(body["markets"]) == 4:
            break
        time.sleep(0.02)
    listed = {(m["venue"], m["symbol"]): (m["asset"], m["asset_note"]) for m in body["markets"]}
    assert listed == {
        ("lighter", "BB-PERP"): (
            "BB@lighter",
            "Lighter's BB is a different coin from BB on other venues (a known ticker clash): "
            "never compared.",
        ),
        ("lighter", "PRL-PERP"): ("PRL", None),
        ("binance", "PRL-PERP"): (
            "PRL@binance",
            "Binance's PRL is a different coin from PRL on other venues (a known ticker clash): "
            "never compared.",
        ),
        ("binance", "SOL-PERP"): ("SOL", None),
    }
    # The watchlist lists only the asset its base names: Lighter's PRL, not Binance's.
    entries = client.get("/api/market/watchlist").json()["entries"]
    assert [(e["venue"], e["symbol"], e["asset"], e["asset_note"]) for e in entries] == [
        ("binance", "SOL-PERP", "SOL", None),
        ("lighter", "PRL-PERP", "PRL", None),
    ]


# --------------------------------------------------------------------------- errors


def _candles(client: TestClient, **params: Any) -> Any:
    query = {"venue": "hyperliquid", "symbol": "SOL-PERP", "timeframe": "1m", **params}
    return client.get("/api/market/candles", params=query)


def test_unknown_market_is_404(make_client: AppFactory) -> None:
    client = market_client(make_client)
    response = _candles(client, symbol="XYZ-PERP")
    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "unknown_market", "message": "Unknown market XYZ-PERP on hyperliquid."}
    }
    # The alias parses, but Hyperliquid's SOL-USDC-PERP would be SOL-PERP: not a market there.
    alias = _candles(client, symbol="SOL-USDC-PERP")
    assert alias.status_code == 404


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"venue": "kraken"}, "venue"),
        ({"timeframe": "2m"}, "timeframe"),
        ({"limit": 0}, "limit"),
        ({"limit": 1001}, "limit"),
        ({"end": "yesterday"}, "end"),
        ({"end": "2026-10-10T12:00:00"}, "end"),  # naive: we never guess a timezone
        ({"symbol": "SOL-USDT-PERP"}, "symbol"),
        ({"symbol": "XRP-USDC-PERP"}, "symbol"),
    ],
)
def test_bad_parameters_are_422(
    make_client: AppFactory, params: dict[str, Any], field: str
) -> None:
    client = market_client(make_client)
    response = _candles(client, **params)
    assert response.status_code == 422
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("validation_error", "Invalid request.")
    assert any(item["loc"][-1] == field for item in error["fields"])


def test_rate_limited_is_429_with_retry_after(make_client: AppFactory) -> None:
    client = market_client(make_client)
    adapter(client, HL).candles_error = VenueRateLimited(2.2, venue=HL)
    response = _candles(client)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "3"
    assert response.json() == {
        "error": {
            "code": "venue_rate_limited",
            "message": "Hyperliquid market data is rate-limited; try again in 3 seconds.",
            "retry_after": 3,
        }
    }
    adapter(client, HL).candles_error = VenueRateLimited(0.0, venue=HL)
    assert _candles(client, limit=2).json()["error"]["retry_after"] == 1  # at least 1


def test_venue_unavailable_is_503(make_client: AppFactory) -> None:
    client = market_client(make_client)
    adapter(client, HL).candles_error = VenueUnavailable("blocked in this region (HTTP 451)")
    response = _candles(client)
    assert response.status_code == 503
    assert response.json()["error"] == {
        "code": "venue_unavailable",
        "message": (
            "Hyperliquid market data is not available right now: blocked in this region (HTTP 451)."
        ),
    }
    placeholder = _candles(client, venue="lighter")
    assert placeholder.status_code == 503
    assert placeholder.json()["error"]["message"] == (
        "Lighter market data is not available right now: adapter not built yet."
    )
    later = _candles(client, venue="okx")
    assert later.json()["error"]["message"] == (
        "OKX market data is not available right now: it arrives in Phase 6."
    )


def test_an_unreadable_candle_answer_is_503_and_a_dropped_market_404(
    make_client: AppFactory,
) -> None:
    # What Lighter's candle_rows() or Binance's parse_rest_klines() raise for a body they
    # cannot read: the chart gets "not available right now", never an internal error.
    client = market_client(make_client)
    quiet = TestClient(client.app, raise_server_exceptions=False, base_url=str(client.base_url))
    quiet.cookies = client.cookies
    adapter(client, HL).candles_error = VenueDataError("expected a list, got dict", field="c")
    response = _candles(quiet, limit=3)
    assert response.status_code == 503
    assert response.json()["error"] == {
        "code": "venue_unavailable",
        "message": (
            "Hyperliquid market data is not available right now: the venue sent a candle "
            "response that could not be read."
        ),
    }
    adapter(client, HL).candles_error = UnknownSymbolError(HL, "SOL-PERP")
    response = _candles(quiet, limit=4)
    assert response.status_code == 404
    assert response.json()["error"] == {
        "code": "unknown_market",
        "message": "Unknown market SOL-PERP on hyperliquid.",
    }


def test_switched_off_venue_is_503(make_client: AppFactory) -> None:
    client = market_client(make_client, market_data_venues="hyperliquid")
    response = _candles(client, venue="binance")
    assert response.status_code == 503
    assert response.json()["error"]["message"] == (
        "Binance market data is not available right now: switched off in MARKET_DATA_VENUES."
    )


def test_market_data_switched_off(make_client: AppFactory) -> None:
    client = market_client(make_client, market_data_enabled=False)
    markets = client.get("/api/market/markets").json()
    assert markets["markets"] == []
    assert [(v["id"], v["state"], v["error"]) for v in markets["venues"]] == [
        ("hyperliquid", "disabled", None),
        ("lighter", "disabled", None),
        ("binance", "disabled", None),
    ]
    assert client.get("/api/market/watchlist").json()["entries"] == []
    assert client.get("/api/market/tickers").json()["tickers"] == []
    status = client.get("/api/market/status").json()
    assert status["enabled"] is False
    assert all(v["state"] == "disabled" for v in status["venues"])
    response = _candles(client)
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "market_data_disabled",
            "message": "Market data is switched off (MARKET_DATA_ENABLED=false).",
        }
    }
    for venue in VenueId:  # no adapter was ever asked to connect
        assert adapter(client, venue).health().connected is False


def test_the_default_test_app_has_market_data_off(client: TestClient) -> None:
    login(client)
    assert client.get("/api/market/status").json()["enabled"] is False
