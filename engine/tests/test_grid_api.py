"""/api/grids: CRUD, preview, errors, the event log, grids_total, and that nothing trades
(Phase 3 contract §9.5). Market data comes from in-memory fake adapters (no network)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from grid_helpers import (
    LIT_SPOT_META,
    PREMIUM_FEE,
    PRL_META,
    SOL_BOOK,
    SOL_META,
    STANDARD_FEE,
    grid_config,
    grid_config_json,
    sol_market,
    ticker,
)
from helpers import ALLOWED_ORIGIN, AppFactory, login, query_db
from market_fakes import FAKE_NOW, FakeMarketAdapter, make_book
from starlette.testclient import TestClient

from app.api.schemas import GridRuntimeSummary
from app.core.config import Settings
from app.domain.enums import VenueId
from app.domain.models import MarketMeta, Ticker
from app.engine.market_data.config import HubConfig
from app.engine.market_data.streams import StreamKey
from app.grid.maths import MarketContext, preview_grid
from app.grid.status import GridStatus
from app.venues.base import MAIN_ACCOUNT
from app.venues.stubs import STUB_CLASSES

LI = VenueId.LIGHTER
FAST = HubConfig(connect_retry_initial_s=0.02, health_check_s=0.02, ticker_push_s=0.05)
EVIL = {"Origin": "https://evil.example"}
GOOD = {"Origin": ALLOWED_ORIGIN}
CONFIG = grid_config_json()  # §6.1: Lighter SOL-PERP, 12 rungs, $500


def _adapters(settings: Settings) -> dict[Any, Any]:
    adapters: dict[Any, Any] = {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}
    lighter = FakeMarketAdapter.for_venue(LI)(settings, markets=[SOL_META, PRL_META, LIT_SPOT_META])
    lighter.tickers = [Ticker(venue=LI, symbol="SOL-PERP", mid=Decimal("110.3"), ts=FAKE_NOW)]
    adapters[(LI, MAIN_ACCOUNT)] = lighter
    return adapters


def wait_for(condition: Any, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("condition never became true")
        time.sleep(0.01)


def grid_client(make_client: AppFactory, **overrides: Any) -> TestClient:
    overrides.setdefault("market_data_enabled", True)
    overrides.setdefault("market_data_venues", "lighter")
    client = make_client(app_kwargs={"adapter_factory": _adapters, "hub_config": FAST}, **overrides)
    login(client)
    if overrides["market_data_enabled"]:

        def lighter_ready() -> bool:
            venues = client.get("/api/market/status").json()["venues"]
            return {v["id"]: v["state"] for v in venues}["lighter"] == "ready"

        wait_for(lighter_ready)
    return client


def create(client: TestClient, config: dict[str, Any] | None = None) -> Any:
    return client.post("/api/grids", json={"config": config or CONFIG})


def error(response: Any) -> dict[str, Any]:
    return response.json()["error"]


def hub(client: TestClient) -> Any:
    return client.app.state.market_data  # type: ignore[attr-defined]


# Phase 4: the runtime of a grid that never ran (zeros and nulls, §11.3).
NEVER_RAN = {
    "status": "stopped",
    "status_reason": None,
    "mode": "stopped",
    "open_orders": 0,
    "rest_cap": None,
    "bids_live": 0,
    "exits_live": 0,
    "parked_exits": 0,
    "settling_rungs": 0,
    "inventory_size": "0",
    "inventory_cost_usd": "0",
    "inventory_value_usd": None,
    "avg_entry": None,
    "realised_pnl_usd": "0",
    "unrealised_pnl_usd": None,
    "open_lot_fees_usd": "0",
    "fees_usd": "0",
    "funding_usd": "0",
    "funding_estimate_usd": "0",
    "funding_simulated": False,
    "cycles": 0,
    "volume_usd": "0",
    "rebalance_count": 0,
    "ladder_epoch": 0,
    "range_min": None,
    "range_max": None,
    "dust_size": "0",
    "stop_price": None,
    "stop_state": "none",
    "ref_price": None,
    "updated_at": None,
}


def grids_total(client: TestClient) -> int:
    return client.get("/api/system/status").json()["engine"]["grids_total"]


# --------------------------------------------------------------------------- auth


ROUTES = [
    ("GET", "/api/grids"),
    ("POST", "/api/grids"),
    ("POST", "/api/grids/preview"),
    ("GET", "/api/grids/1"),
    ("PUT", "/api/grids/1"),
    ("DELETE", "/api/grids/1"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_needs_a_session(client: TestClient, method: str, path: str) -> None:
    response = client.request(method, path, json={"config": CONFIG, "revision": 1})
    assert response.status_code == 401
    assert error(response)["code"] == "not_authenticated"


@pytest.mark.parametrize(("method", "path"), [r for r in ROUTES if r[0] != "GET"])
def test_a_bad_origin_is_refused(make_client: AppFactory, method: str, path: str) -> None:
    client = grid_client(make_client)
    response = client.request(method, path, json={"config": CONFIG, "revision": 1}, headers=EVIL)
    assert response.status_code == 403
    assert error(response)["code"] == "origin_not_allowed"
    assert client.get("/api/grids").json() == {"grids": []}  # nothing was saved


# --------------------------------------------------------------------------- CRUD


def test_create_list_get_update_delete(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    assert client.get("/api/grids").json() == {"grids": []}
    assert grids_total(client) == 0

    created = create(client)
    assert created.status_code == 201
    body = created.json()
    assert body == {
        "id": 1,
        "revision": 1,
        "status": "stopped",
        "enabled": False,
        "created_at": "2026-10-09T12:00:00.000Z",
        "updated_at": "2026-10-09T12:00:00.000Z",
        "config": CONFIG,
        "runtime": NEVER_RAN,
    }
    assert created.headers["cache-control"] == "no-store"
    assert grids_total(client) == 1
    assert client.get("/api/grids").json() == {"grids": [body]}
    assert client.get("/api/grids/1").json() == body

    changed = grid_config_json(take_profit_bps="12.5", total_usd="600")
    updated = client.put("/api/grids/1", json={"revision": 1, "config": changed}, headers=GOOD)
    assert updated.status_code == 200
    assert (updated.json()["revision"], updated.json()["config"]) == (2, changed)
    assert updated.json()["created_at"] == body["created_at"]

    deleted = client.delete("/api/grids/1", headers=GOOD)
    assert deleted.status_code == 204 and deleted.content == b""
    assert grids_total(client) == 0
    assert client.get("/api/grids/1").status_code == 404


def test_decimals_are_stored_as_strings(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    config = grid_config_json(range={"min_price": "104.150", "max_price": "110.30"})
    assert create(client, config).json()["config"] == config  # trailing zeros kept
    raw = query_db(client.db_path, "SELECT config FROM grids")[0][0]  # type: ignore[attr-defined]
    stored = json.loads(raw)
    assert stored["range"] == {"min_price": "104.150", "max_price": "110.30"}
    assert stored["total_usd"] == "500"


def test_grids_total_is_counted_at_startup(make_client: AppFactory, tmp_path: Any) -> None:
    client = grid_client(make_client)
    create(client)
    create(client)
    settings = client.app.state.settings  # type: ignore[attr-defined]
    client.__exit__(None, None, None)
    again = make_client(settings=settings, app_kwargs={"adapter_factory": _adapters})
    login(again)
    assert grids_total(again) == 2
    assert [g["id"] for g in again.get("/api/grids").json()["grids"]] == [1, 2]


def test_a_failed_startup_count_leaves_zero(
    make_client: AppFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(_sessionmaker: Any) -> int:
        raise RuntimeError("no grids table")

    monkeypatch.setattr("app.main.count_grids", broken)
    with caplog.at_level("ERROR", logger="app"):
        client = make_client()
    login(client)
    assert grids_total(client) == 0
    assert "Could not count the saved grids (RuntimeError); grids_total stays 0" in caplog.text


# --------------------------------------------------------------------------- errors


def test_unknown_grid_is_404(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    expected = {"error": {"code": "grid_not_found", "message": "Grid 7 does not exist."}}
    assert client.get("/api/grids/7").json() == expected
    put = client.put("/api/grids/7", json={"revision": 1, "config": CONFIG}, headers=GOOD)
    assert (put.status_code, put.json()) == (404, expected)
    gone = client.delete("/api/grids/7", headers=GOOD)
    assert (gone.status_code, gone.json()) == (404, expected)


@pytest.mark.parametrize("grid_id", ["0", "-1", "2147483648", "abc"])
def test_impossible_grid_ids_are_422(make_client: AppFactory, grid_id: str) -> None:
    client = grid_client(make_client)
    assert client.get(f"/api/grids/{grid_id}").status_code == 422


def test_a_stale_revision_is_409(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    create(client)
    client.put("/api/grids/1", json={"revision": 1, "config": CONFIG}, headers=GOOD)
    stale = client.put("/api/grids/1", json={"revision": 1, "config": CONFIG}, headers=GOOD)
    assert stale.status_code == 409
    assert stale.json() == {
        "error": {
            "code": "grid_conflict",
            "message": "Grid 1 was changed in another tab or window (it is now at revision 2). "
            "Reload it before saving.",
        }
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": "PRL-PERP"},
        {"venue": "hyperliquid"},
        {"symbol": "LIT/USDC", "market_type": "spot"},
    ],
)
def test_identity_changes_are_422(make_client: AppFactory, changes: dict[str, Any]) -> None:
    client = grid_client(make_client)
    create(client)
    response = client.put(
        "/api/grids/1", json={"revision": 1, "config": grid_config_json(**changes)}, headers=GOOD
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "grid_identity_changed",
            "message": "A grid's venue, account, symbol and market type cannot change. Create "
            "a new grid instead.",
        }
    }


@pytest.mark.parametrize(
    "config",
    [
        grid_config_json(total_usd=500.0),  # a float
        grid_config_json(take_profit_bps="0"),
        {**CONFIG, "notes": "unknown key"},
        {k: v for k, v in CONFIG.items() if k != "risk"},
        grid_config_json(account="grid-sol"),
    ],
)
def test_invalid_configs_are_validation_errors(
    make_client: AppFactory, config: dict[str, Any]
) -> None:
    client = grid_client(make_client)
    response = create(client, config)
    assert response.status_code == 422
    body = error(response)
    assert (body["code"], body["message"]) == ("validation_error", "Invalid request.")
    assert body["fields"] and all(
        field["loc"][:2] == ["body", "config"] for field in body["fields"]
    )


def test_a_grid_the_maths_refuses_is_grid_invalid(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    config = grid_config_json(
        symbol="PRL-PERP", leverage=10, range={"min_price": "1.30", "max_price": "1.50"}
    )
    response = create(client, config)
    assert response.status_code == 422
    body = error(response)
    assert body["code"] == "grid_invalid"
    assert body["message"] == "This grid cannot be saved: Lighter allows at most 5x on PRL-PERP."
    # ALL the issues of the engine's preview (no book on Save: no price, no book), errors first
    # as they come.
    assert [i["code"] for i in body["issues"]] == ["leverage_too_high", "no_price", "no_book"]
    assert body["issues"][0] == {
        "code": "leverage_too_high",
        "severity": "error",
        "field": "leverage",
        "rung": None,
        "message": "Lighter allows at most 5x on PRL-PERP.",
    }
    assert client.get("/api/grids").json() == {"grids": []}
    # Below the venue's minimum order value: refused too (spec safety rule 8).
    tiny = create(client, grid_config_json(total_usd="100"))
    assert error(tiny)["code"] == "grid_invalid"
    assert error(tiny)["message"].startswith("This grid cannot be saved: Rung 1 at 104.15 ")
    assert {i["code"] for i in error(tiny)["issues"]} >= {"rung_below_min_notional"}
    # An update is checked the same way.
    create(client)
    bad_update = client.put(
        "/api/grids/1", json={"revision": 1, "config": grid_config_json(total_usd="100")}
    )
    assert error(bad_update)["code"] == "grid_invalid"
    assert client.get("/api/grids/1").json()["revision"] == 1


def test_warnings_do_not_block_save(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    config = grid_config_json(risk={"max_open_orders": None, "max_position_usd": "100"})
    assert create(client, config).status_code == 201  # venue_order_cap, max position: warnings


def test_market_data_switched_off_is_503(make_client: AppFactory) -> None:
    client = grid_client(make_client, market_data_enabled=False)
    for response in (
        create(client),
        client.post("/api/grids/preview", json={"config": CONFIG}),
    ):
        assert response.status_code == 503
        assert response.json() == {
            "error": {
                "code": "market_data_disabled",
                "message": "Market data is switched off (MARKET_DATA_ENABLED=false).",
            }
        }
    # Reading and deleting saved grids needs no market data.
    assert client.get("/api/grids").json() == {"grids": []}


def test_a_venue_still_loading_is_503(make_client: AppFactory) -> None:
    gate = asyncio.Event()  # never set: the markets never finish loading

    class SlowLighter(FakeMarketAdapter.for_venue(LI)):  # type: ignore[misc]
        async def get_markets(self) -> list[MarketMeta]:
            await gate.wait()
            return await super().get_markets()

    def adapters(settings: Settings) -> dict[Any, Any]:
        built = _adapters(settings)
        built[(LI, MAIN_ACCOUNT)] = SlowLighter(settings, markets=[SOL_META])
        return built

    client = make_client(
        app_kwargs={"adapter_factory": adapters, "hub_config": FAST},
        market_data_enabled=True,
        market_data_venues="lighter",
    )
    login(client)
    response = create(client)
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "venue_unavailable",
            "message": "Lighter market data is not available right now: its markets are still "
            "loading.",
        }
    }


def test_a_venue_without_market_data_is_503(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    response = create(client, grid_config_json(venue="okx"))
    assert response.status_code == 503
    assert error(response) == {
        "code": "venue_unavailable",
        "message": "OKX market data is not available right now: it arrives in Phase 6.",
    }


def test_an_unknown_market_is_404(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    response = create(client, grid_config_json(symbol="DOGE-PERP"))
    assert response.status_code == 404
    assert error(response) == {
        "code": "unknown_market",
        "message": "Unknown market DOGE-PERP on lighter.",
    }


def test_a_stored_row_that_no_longer_validates_is_500(
    make_client: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = grid_client(make_client)
    create(client)
    conn = sqlite3.connect(client.db_path)  # type: ignore[attr-defined]
    try:
        conn.execute("UPDATE grids SET config = '{}'")  # a hand-edited, broken row
        conn.commit()
    finally:
        conn.close()
    with caplog.at_level("ERROR", logger="app"):
        for response in (client.get("/api/grids"), client.get("/api/grids/1")):
            assert response.status_code == 500
            assert response.json() == {
                "error": {"code": "internal_error", "message": "Internal server error."}
            }
    assert "Grid 1 cannot be read" in caplog.text
    # It can still be deleted (only its identity columns are read).
    assert client.delete("/api/grids/1", headers=GOOD).status_code == 204


# --------------------------------------------------------------------------- preview


def book_json(book: Any) -> dict[str, Any]:
    return {
        "bids": [[str(p), str(s)] for p, s in book.bids],
        "asks": [[str(p), str(s)] for p, s in book.asks],
    }


def test_preview_with_a_request_book_is_the_engines_maths(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    request = {
        "config": CONFIG,
        "market": {
            "book": book_json(SOL_BOOK),
            "ticker": {"mid": None, "last": None, "mark": None},
        },
    }
    response = client.post("/api/grids/preview", json=request, headers=GOOD)
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "request"
    expected = preview_grid(grid_config(), sol_market(ticker=ticker()))
    assert body["result"] == expected.model_dump(mode="json")
    assert body["result"]["stats"]["can_rest_now"] == 5  # §7.12
    # Issues never make a preview fail, and a ticker alone gives the reference price.
    alone = client.post(
        "/api/grids/preview",
        json={
            "config": CONFIG,
            "market": {"book": None, "ticker": {"mid": "100", "last": None, "mark": None}},
        },
    ).json()
    assert alone["result"]["ref_price"] == "100"
    assert [i["code"] for i in alone["result"]["issues"]] == ["price_outside_range", "no_book"]
    # A grid that cannot be saved still previews.
    bad = client.post(
        "/api/grids/preview", json={"config": grid_config_json(total_usd="100"), "market": None}
    )
    assert bad.status_code == 200
    assert "rung_below_min_notional" in [i["code"] for i in bad.json()["result"]["issues"]]


def test_preview_from_the_engines_live_data(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    # No book yet: the reference price comes from the live ticker (mid 110.3).
    wait_for(lambda: hub(client).live_ticker(LI, "SOL-PERP") is not None)
    before = client.post("/api/grids/preview", json={"config": CONFIG}).json()
    assert before["source"] == "live"
    assert before["result"]["ref_price"] == "110.3"
    assert "no_book" in [i["code"] for i in before["result"]["issues"]]
    # The pinned watchlist book arrives: the preview uses it.
    hub(client).on_book(
        StreamKey("book", LI, "SOL-PERP"),
        make_book(
            LI,
            "SOL-PERP",
            bids=[("110.299", "5.200"), ("110.298", "3.100"), ("110.297", "40.000")],
            asks=[("110.300", "4.000"), ("110.301", "8.000")],
        ),
    )
    live = client.post("/api/grids/preview", json={"config": CONFIG, "market": None}).json()
    assert live["source"] == "live"
    expected = preview_grid(
        grid_config(), MarketContext(SOL_META, SOL_BOOK, ticker(mid="110.3"), 30, STANDARD_FEE)
    )
    assert live["result"] == expected.model_dump(mode="json")
    assert live["result"]["stats"]["book_levels"] == 3


@pytest.mark.parametrize(
    "book",
    [
        {"bids": [["110.1", "1"], ["110.2", "1"]], "asks": []},  # unsorted
        {"bids": [["110.3", "1"]], "asks": [["110.3", "1"]]},  # locked
        {"bids": [["110.3", "0"]], "asks": []},  # a zero size
        {"bids": [[110.3, "1"]], "asks": []},  # a float
        {"bids": [[str(200 - i), "1"] for i in range(51)], "asks": []},  # 51 levels
        {"bids": [["110.3"]], "asks": []},
    ],
)
def test_an_invalid_preview_book_is_422(make_client: AppFactory, book: dict[str, Any]) -> None:
    client = grid_client(make_client)
    response = client.post(
        "/api/grids/preview", json={"config": CONFIG, "market": {"book": book, "ticker": None}}
    )
    assert response.status_code == 422
    assert error(response)["code"] == "validation_error"


@pytest.mark.parametrize(
    "market",
    [
        # Bids-only with an extreme ticker: the exit slippage once needed more than 50 digits
        # and the maths raised InvalidOperation (a 500).
        {"book": {"bids": [["1E+30", "1"]], "asks": []}, "ticker": None},
        {"book": None, "ticker": {"mid": "1E-30", "last": None, "mark": None}},
        {"book": {"bids": [["110.3", "1E+19"]], "asks": []}, "ticker": None},  # an absurd size
        {"book": {"bids": [["0.0000000000001", "1"]], "asks": []}, "ticker": None},  # < 1E-12
        {"book": None, "ticker": {"mid": None, "last": "1000000000001", "mark": None}},
    ],
)
def test_preview_prices_and_sizes_outside_sane_bounds_are_422(
    make_client: AppFactory, market: dict[str, Any]
) -> None:
    client = grid_client(make_client)
    response = client.post("/api/grids/preview", json={"config": CONFIG, "market": market})
    assert response.status_code == 422
    assert error(response)["code"] == "validation_error"


def test_preview_values_at_the_bounds_still_preview(make_client: AppFactory) -> None:
    # The extremes the request may carry (prices 1E-12 and 1E+12, a size of 1E+18) give an
    # answer, never an exception: 1E+12 bids against a 1E-12 mid is the worst slippage.
    client = grid_client(make_client)
    for market in (
        {
            "book": {"bids": [["1000000000000", "1000000000000000000"]], "asks": []},
            "ticker": {"mid": "0.000000000001", "last": None, "mark": None},
        },
        {
            "book": {"bids": [["0.000000000001", "0.000000000001"]], "asks": []},
            "ticker": {"mid": "1000000000000", "last": None, "mark": None},
        },
    ):
        response = client.post("/api/grids/preview", json={"config": CONFIG, "market": market})
        assert response.status_code == 200, response.text
        assert response.json()["result"]["stats"]["exit_slippage_bps"] is not None


@pytest.mark.parametrize(
    "config",
    [
        # Rung prices that are exact binary fractions (100 x (17/16)^5, 1.25^9): the maths
        # used to refuse them as "built from a float" and Save answered 500.
        grid_config_json(
            range={"min_price": "100", "max_price": "200"},
            ladder={"rungs": None, "spacing": "manual", "spacing_bps": "625", "placement": 0},
        ),
        grid_config_json(
            range={"min_price": "1", "max_price": "10"},
            ladder={"rungs": None, "spacing": "manual", "spacing_bps": "2500", "placement": 0},
            total_usd="5000",
        ),
        grid_config_json(
            grid_type="bin",
            range=None,
            bins={"anchor_price": "100", "bin_step_bps": 625, "lo": -5, "hi": 5},
            ladder={"rungs": None, "spacing": "auto", "spacing_bps": None, "placement": 0},
        ),
    ],
)
def test_binary_fraction_rungs_preview_and_save(
    make_client: AppFactory, config: dict[str, Any]
) -> None:
    client = grid_client(make_client)
    preview = client.post("/api/grids/preview", json={"config": config, "market": None})
    assert preview.status_code == 200, preview.text
    assert [i["severity"] for i in preview.json()["result"]["issues"]].count("error") == 0
    created = create(client, config)
    assert created.status_code == 201, created.text


def test_the_take_profit_must_cover_the_tiers_maker_fee(make_client: AppFactory) -> None:
    # Lighter Premium pays 0.4 bps a side: a 0.8 bps take-profit loses money on every cycle,
    # so it cannot be saved. On Standard (no fee) the same grid is fine.
    thin_tp = grid_config_json(take_profit_bps="0.8")
    premium = grid_client(make_client, lighter_account_tier="premium")
    refused = create(premium, thin_tp)
    assert refused.status_code == 422
    body = error(refused)
    assert body["code"] == "grid_invalid"
    assert body["message"].startswith(
        "This grid cannot be saved: A 0.8 bps take-profit does not cover the maker fee on "
        "SOL-PERP: 0.4 bps on the buy and again on the sell"
    )
    assert "take_profit_below_fees" in [i["code"] for i in body["issues"]]
    preview = premium.post("/api/grids/preview", json={"config": thin_tp, "market": None})
    stats = preview.json()["result"]["stats"]
    assert (stats["round_trip_fee_bps"], stats["net_take_profit_bps"]) == ("0.81", "-0.01")
    # The engine's preview uses the tier's fee, exactly like the maths with PREMIUM_FEE.
    request = {"config": CONFIG, "market": {"book": book_json(SOL_BOOK), "ticker": None}}
    answer = premium.post("/api/grids/preview", json=request).json()["result"]
    assert answer == preview_grid(grid_config(), sol_market(cap=1000, fee=PREMIUM_FEE)).model_dump(
        mode="json"
    )
    assert create(premium).status_code == 201  # 10 bps clears 0.81 bps
    standard = grid_client(make_client)
    assert create(standard, thin_tp).status_code == 201


def test_a_preview_ticker_price_must_be_positive(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    response = client.post(
        "/api/grids/preview",
        json={
            "config": CONFIG,
            "market": {"book": None, "ticker": {"mid": "0", "last": None, "mark": None}},
        },
    )
    assert response.status_code == 422


# --------------------------------------------------------------------------- event log


def test_the_event_log(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    create(client)
    client.put("/api/grids/1", json={"revision": 1, "config": CONFIG}, headers=GOOD)
    client.delete("/api/grids/1", headers=GOOD)
    rows = query_db(
        client.db_path,  # type: ignore[attr-defined]
        "SELECT level, source, message, data FROM event_log WHERE source LIKE 'grid:%' ORDER BY id",
    )
    data = {"grid_id": 1, "venue": "lighter", "symbol": "SOL-PERP"}
    assert [(level, source, message, json.loads(raw)) for level, source, message, raw in rows] == [
        ("info", "grid:1", "Grid 1 created: SOL-PERP on Lighter, static, 12 rungs, $500", data),
        ("info", "grid:1", "Grid 1 updated (revision 2)", data),
        ("info", "grid:1", "Grid 1 deleted: SOL-PERP on Lighter", data),
    ]


# --------------------------------------------------------------------------- nothing trades

TRADING_AND_ACCOUNT = (
    "place_order",
    "amend_order",
    "_submit_order",
    "_submit_amend",
    "cancel_order",
    "cancel_all",
    "get_balances",
    "get_positions",
    "get_open_orders",
    "get_fills",
    "get_order",
    "subscribe_account",
    "unsubscribe_account",
)


def test_saving_and_previewing_never_touch_trading_or_accounts(make_client: AppFactory) -> None:
    client = grid_client(make_client)
    called: list[str] = []

    def spy(name: str) -> Any:
        async def refuse(*_args: Any, **_kwargs: Any) -> Any:
            called.append(name)
            raise AssertionError(f"{name} must never be called on a real adapter")

        return refuse

    for adapter in client.app.state.adapters.values():  # type: ignore[attr-defined]
        for name in TRADING_AND_ACCOUNT:
            # Instance attributes win over the class's methods, so every call path is caught.
            setattr(adapter, name, spy(name))

    assert create(client).status_code == 201
    assert client.put("/api/grids/1", json={"revision": 1, "config": CONFIG}).status_code == 200
    assert client.post("/api/grids/preview", json={"config": CONFIG}).status_code == 200
    preview_request = {"config": CONFIG, "market": {"book": book_json(SOL_BOOK), "ticker": None}}
    assert client.post("/api/grids/preview", json=preview_request).status_code == 200
    assert client.get("/api/grids").status_code == 200
    assert client.delete("/api/grids/1").status_code == 204
    assert called == []
    engine = client.get("/api/system/status").json()["engine"]
    assert (engine["armed"], engine["grids_running"], engine["open_orders"]) == (False, 0, 0)


# ------------------------------------------------------------------- running grids (Phase 4)


def engine_status(client: TestClient) -> dict[str, Any]:
    return client.get("/api/engine").json()


def ready_client(make_client: AppFactory, **overrides: Any) -> TestClient:
    """A grid client whose boot reconciliation finished (the paper venue is running)."""
    client = grid_client(make_client, **overrides)
    wait_for(lambda: engine_status(client)["boot"]["reconciled"])
    return client


PHASE_4_ROUTES = [
    ("POST", "/api/grids/1/enable"),
    ("POST", "/api/grids/1/disable"),
    ("POST", "/api/grids/1/cancel"),
    ("POST", "/api/grids/1/adopt-position"),
    ("GET", "/api/grids/1/runtime"),
]


@pytest.mark.parametrize(("method", "path"), PHASE_4_ROUTES)
def test_phase_4_routes_need_a_session(client: TestClient, method: str, path: str) -> None:
    assert client.request(method, path).status_code == 401


def test_switch_a_grid_on_and_off(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    on = client.post("/api/grids/1/enable", headers=GOOD)
    assert on.status_code == 200
    body = on.json()
    assert body["enabled"] is True
    assert body["runtime"]["mode"] in ("observe", "stopped")
    # Disarmed: the grid waits for the engine (both switches must be on). This fake venue
    # sends no book, so the runner reports the market down first (the more serious status).
    wait_for(lambda: client.get("/api/grids/1").json()["status"] in ("disarmed", "venue_down"))
    assert client.get("/api/grids").json()["grids"][0]["enabled"] is True
    runtime = client.get("/api/grids/1/runtime")
    assert runtime.status_code == 200
    assert set(runtime.json()) == {"grid_id", "summary", "rungs", "carry_over", "orders", "fills"}
    off = client.post("/api/grids/1/disable", headers=GOOD)
    assert off.status_code == 200
    assert off.json()["enabled"] is False
    db = client.db_path  # type: ignore[attr-defined]
    events = [row[0] for row in query_db(db, "SELECT message FROM event_log")]
    assert "Grid 1 switched ON" in events
    assert "Grid 1 switched OFF" in events


def test_cancel_switches_the_grid_off(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    client.post("/api/grids/1/enable", headers=GOOD)
    response = client.post("/api/grids/1/cancel", headers=GOOD)
    assert (response.status_code, response.json()["enabled"]) == (200, False)


def test_one_switched_on_grid_per_market(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    create(client)
    assert client.post("/api/grids/1/enable", headers=GOOD).status_code == 200
    second = client.post("/api/grids/2/enable", headers=GOOD)
    assert second.status_code == 409
    assert error(second) == {
        "code": "grid_market_busy",
        "message": (
            "Grid 1 already trades SOL-PERP on Lighter with account main: one switched-on grid "
            "per market and account until per-grid sub-accounts (Phase 5)."
        ),
    }
    assert client.get("/api/grids/2").json()["enabled"] is False


def test_switching_on_is_refused_in_live_mode(make_client: AppFactory) -> None:
    client = grid_client(make_client, trading_mode="live")
    create(client)
    response = client.post("/api/grids/1/enable", headers=GOOD)
    assert response.status_code == 409
    assert error(response)["code"] == "live_mode_not_supported"
    assert client.get("/api/grids/1").json()["enabled"] is False


def test_switching_on_is_refused_without_the_lease(make_client: AppFactory) -> None:
    first = ready_client(make_client)
    create(first)
    settings = first.app.state.settings  # type: ignore[attr-defined]
    second = make_client(
        settings=settings, app_kwargs={"adapter_factory": _adapters, "hub_config": FAST}
    )
    login(second)
    for path in ("/api/grids/1/enable", "/api/grids/1/disable"):
        response = second.post(path, headers=GOOD)
        assert (response.status_code, error(response)["code"]) == (409, "no_trading_lease")


class _Refusal:
    ok = False
    mode = None
    reasons = ("Grid 1 needs $500 of USDC for its bids, but the paper account has $0.",)
    issues = ()
    warnings = ()


def test_a_grid_the_runner_refuses_is_grid_cannot_start(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)

    async def refuse(grid_id: int) -> Any:
        return _Refusal()

    client.app.state.supervisor.enable = refuse  # type: ignore[attr-defined]
    response = client.post("/api/grids/1/enable", headers=GOOD)
    assert response.status_code == 409
    body = error(response)
    assert body["code"] == "grid_cannot_start"
    assert body["message"].startswith("Grid 1 cannot start: Grid 1 needs $500")
    assert body["reasons"] == list(_Refusal.reasons)
    assert body["issues"] == []


def test_saving_a_running_grid_reloads_it(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    client.post("/api/grids/1/enable", headers=GOOD)
    reloaded: list[int] = []
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    original = supervisor.reload

    async def spy(grid_id: int, record: Any) -> None:
        reloaded.append(grid_id)
        await original(grid_id, record)

    supervisor.reload = spy
    changed = grid_config_json(take_profit_bps="12.5")
    response = client.put("/api/grids/1", json={"revision": 1, "config": changed}, headers=GOOD)
    assert response.status_code == 200
    assert reloaded == [1]


class GridBusy(Exception):
    """Named like the runner's class: the API recognises it by name."""


def test_saving_a_grid_that_is_busy_is_409(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    client.post("/api/grids/1/enable", headers=GOOD)

    @asynccontextmanager
    async def busy(grid_id: int) -> AsyncIterator[None]:
        raise GridBusy("switching off")
        yield  # pragma: no cover

    client.app.state.supervisor.reload_guard = busy  # type: ignore[attr-defined]
    response = client.put("/api/grids/1", json={"revision": 1, "config": CONFIG}, headers=GOOD)
    assert response.status_code == 409
    assert error(response)["code"] == "grid_busy"
    assert error(response)["message"].endswith("; save again once it has finished.")
    assert client.get("/api/grids/1").json()["revision"] == 1  # nothing was saved


def test_delete_rules(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    client.post("/api/grids/1/enable", headers=GOOD)
    response = client.delete("/api/grids/1", headers=GOOD)
    assert response.status_code == 409
    assert error(response) == {
        "code": "grid_running",
        "message": "Switch grid 1 off first; it has 0 open orders.",
    }
    client.post("/api/grids/1/disable", headers=GOOD)
    wait_for(lambda: client.delete("/api/grids/1", headers=GOOD).status_code == 204)
    assert client.get("/api/grids/1").status_code == 404


def test_delete_asks_again_when_the_grid_holds_inventory(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    holding = GridRuntimeSummary.never_ran(GridStatus.STOPPED).model_copy(
        update={"inventory_size": Decimal("0.395")}
    )
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    supervisor.summaries = lambda: {1: holding}
    response = client.delete("/api/grids/1", headers=GOOD)
    assert response.status_code == 409
    assert error(response) == {
        "code": "grid_has_inventory",
        "message": (
            "Grid 1 still holds 0.395 SOL: deleting it leaves that position unmanaged on the "
            "paper account."
        ),
    }
    confirmed = client.delete("/api/grids/1", params={"confirm_inventory": "true"}, headers=GOOD)
    assert confirmed.status_code == 204


def test_adopt_needs_a_position_mismatch(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    response = client.post("/api/grids/1/adopt-position", headers=GOOD)
    assert response.status_code == 409
    assert error(response)["code"] == "no_position_mismatch"


def test_the_runtime_of_a_grid_that_never_ran(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    body = client.get("/api/grids/1/runtime").json()
    assert body["grid_id"] == 1
    assert body["summary"] == NEVER_RAN
    assert (body["rungs"], body["carry_over"], body["orders"], body["fills"]) == ([], [], [], [])
    assert client.get("/api/grids/9/runtime").status_code == 404


def test_the_save_check_uses_the_paper_fee_of_the_market_type(make_client: AppFactory) -> None:
    # PAPER mode (§10.14): Lighter Standard pays no maker fee, so a 1 bps take-profit saves.
    client = ready_client(make_client)
    assert create(client, grid_config_json(take_profit_bps="1")).status_code == 201


# ----------------------------------------------------- a save that would fire the stop loss
#
# Whether a save (or switching on with saved changes) would fire the stop at once is the
# runner's answer (``GridSupervisor.stop_check``): these API tests fake it to pin what the API
# does with each answer; the "real runner" tests below run the reviewers' probes against the
# real supervisor and check that its answer matches what the reload then really does.


def holding(**values: Any) -> GridRuntimeSummary:
    """A runner summary for grid 1 holding 0.4 SOL, the last price 110.3 (the fake ticker)."""
    update: dict[str, Any] = {"inventory_size": Decimal("0.4"), "ref_price": Decimal("110.3")}
    update.update(values)
    return GridRuntimeSummary.never_ran(GridStatus.DISARMED, mode="observe").model_copy(
        update=update
    )


# Range 114 to 120 with a 300 bps stop.
STOP_ABOVE = grid_config_json(
    range={"min_price": "114", "max_price": "120"}, risk={"stop_loss_bps": "300"}
)
STOP_BELOW = grid_config_json(risk={"stop_loss_bps": "300"})
FIRES = (
    "Grid 1: with these settings the stop loss would be 110.58, at or above the price 110.3: "
    "it would fire at once and sell the 0.4 SOL the grid holds."
)
FIX_SAVE = (
    " Move the range or the stop loss below the price, or save again with confirm_stop=true "
    "to accept that."
)


class StopCheckSpy:
    """``supervisor.stop_check``: records what it was asked, answers ``answer``."""

    def __init__(self, answer: str | BaseException | None = None) -> None:
        self.answer = answer
        self.calls: list[tuple[int, Any]] = []

    def __call__(self, grid_id: int, record: Any = None) -> str | None:
        self.calls.append((grid_id, record))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def running_holding_client(make_client: AppFactory, answer: Any) -> tuple[TestClient, Any]:
    """Grid 1 switched on, holding 0.4 SOL, the runner's stop check answering ``answer``."""
    client = ready_client(make_client)
    create(client)
    assert client.post("/api/grids/1/enable", headers=GOOD).status_code == 200
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    supervisor.summaries = lambda: {1: holding()}
    spy = StopCheckSpy(answer)
    supervisor.stop_check = spy
    return client, spy


def put(client: TestClient, revision: int, config: Any, **params: str) -> Any:
    return client.put(
        "/api/grids/1",
        params=params,
        json={"revision": revision, "config": config},
        headers=GOOD,
    )


def grid_events(client: TestClient) -> list[tuple[str, str]]:
    db = client.db_path  # type: ignore[attr-defined]
    return [(r[0], r[1]) for r in query_db(db, "SELECT level, message FROM event_log")]


def confirm_logged(client: TestClient) -> bool:
    return any("confirm_stop" in message for _level, message in grid_events(client))


def test_saving_a_running_grid_refuses_a_stop_that_would_fire(make_client: AppFactory) -> None:
    client, spy = running_holding_client(make_client, FIRES)
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    reloaded: list[int] = []
    original = supervisor.reload

    async def reload_spy(grid_id: int, record: Any) -> None:
        reloaded.append(grid_id)
        await original(grid_id, record)

    supervisor.reload = reload_spy
    response = put(client, 1, STOP_ABOVE)
    assert response.status_code == 409
    assert error(response) == {"code": "grid_stop_would_fire", "message": FIRES + FIX_SAVE}
    # The runner was asked about the settings being saved, not the stored ones.
    ((grid_id, record),) = spy.calls
    assert grid_id == 1
    assert str(record.config.range.min_price) == "114"
    assert client.get("/api/grids/1").json()["revision"] == 1  # nothing was saved
    assert reloaded == []  # nothing was reloaded
    # The operator confirms: saved and reloaded, and the event log keeps what was accepted.
    confirmed = put(client, 1, STOP_ABOVE, confirm_stop="true")
    assert confirmed.status_code == 200
    assert confirmed.json()["revision"] == 2
    assert reloaded == [1]
    assert (
        "warning",
        f"Grid 1 saved with confirm_stop=true, accepted by the operator: {FIRES}",
    ) in grid_events(client)


def test_a_save_the_runner_says_fires_nothing_is_not_asked(make_client: AppFactory) -> None:
    # The review's false refusal: the API's own copy of the stop maths always counted the new
    # ladder, so dragging the range above the price (which fires nothing: the runner counts a
    # new ladder only once the price reaches it) was refused with "the stop would fire".
    client, spy = running_holding_client(make_client, None)
    assert put(client, 1, STOP_ABOVE).status_code == 200
    assert len(spy.calls) == 1
    assert not confirm_logged(client)


def test_confirm_stop_is_not_logged_when_nothing_was_refused(make_client: AppFactory) -> None:
    client, _spy = running_holding_client(make_client, None)
    assert put(client, 1, STOP_BELOW, confirm_stop="true").status_code == 200
    assert not confirm_logged(client)


def test_no_price_to_check_against_asks_first(make_client: AppFactory) -> None:
    # The runner cannot tell without a price: fail closed while the grid holds something.
    client, _spy = running_holding_client(make_client, None)
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    supervisor.summaries = lambda: {1: holding(ref_price=None)}
    response = put(client, 1, STOP_ABOVE)
    assert response.status_code == 409
    assert error(response) == {
        "code": "grid_stop_would_fire",
        "message": (
            "Grid 1 holds 0.4 SOL and there is no live price to check its new stop loss "
            "against: the stop could fire at once and sell that position at market. Wait for "
            "the price, or save again with confirm_stop=true to accept that."
        ),
    }


def test_a_runner_without_a_live_price_asks_first(make_client: AppFactory) -> None:
    # The runner's check reads the price NOW and says it has none (``StopPriceUnknown``): the
    # summary's last price (110.3 here) may be from before the grid was switched off.
    from app.strategies.grid.stoploss import StopPriceUnknown

    client, _spy = running_holding_client(make_client, StopPriceUnknown("no price"))
    response = put(client, 1, STOP_ABOVE)
    assert response.status_code == 409
    assert error(response)["message"].startswith(
        "Grid 1 holds 0.4 SOL and there is no live price to check its new stop loss against"
    )
    assert put(client, 1, STOP_ABOVE, confirm_stop="true").status_code == 200


def test_a_stop_check_that_cannot_run_asks_first(make_client: AppFactory) -> None:
    client, _spy = running_holding_client(make_client, RuntimeError("boom"))
    response = put(client, 1, STOP_ABOVE)
    assert response.status_code == 409
    assert error(response) == {
        "code": "grid_stop_would_fire",
        "message": (
            "Grid 1 holds 0.4 SOL, and whether its new stop loss would fire at once could not "
            "be checked (RuntimeError): it could sell that position at market. Try again, or "
            "save again with confirm_stop=true to accept that."
        ),
    }


def test_nothing_held_or_no_stop_is_never_asked(make_client: AppFactory) -> None:
    client, spy = running_holding_client(make_client, RuntimeError("boom"))
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    # Nothing held: a stop that fires only cancels the bids and stops the grid; no sale.
    supervisor.summaries = lambda: {1: holding(inventory_size=Decimal("0"), ref_price=None)}
    assert put(client, 1, STOP_ABOVE).status_code == 200
    # No stop loss at all: the runner is not even asked.
    supervisor.summaries = lambda: {1: holding()}
    asked = len(spy.calls)
    no_stop = grid_config_json(range={"min_price": "114", "max_price": "120"})
    assert put(client, 2, no_stop).status_code == 200
    assert len(spy.calls) == asked


def test_switching_on_with_saved_changes_refuses_a_stop_that_would_fire(
    make_client: AppFactory,
) -> None:
    client = ready_client(make_client)
    create(client)
    assert client.post("/api/grids/1/enable", headers=GOOD).status_code == 200
    assert client.post("/api/grids/1/disable", headers=GOOD).status_code == 200
    wait_for(lambda: client.get("/api/grids/1").json()["runtime"]["mode"] == "stopped")
    # Saved while switched off: nothing reloads now, the settings apply on the next switch-on.
    assert put(client, 1, STOP_ABOVE).status_code == 200
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    supervisor.summaries = lambda: {1: holding(mode="stopped")}
    spy = StopCheckSpy(FIRES)
    supervisor.stop_check = spy
    response = client.post("/api/grids/1/enable", headers=GOOD)
    assert response.status_code == 409
    lead = "Switching grid 1 on applies its saved settings. "
    assert error(response) == {
        "code": "grid_stop_would_fire",
        "message": lead + FIRES + " Move the range or the stop loss below the price, or switch "
        "it on with confirm_stop=true to accept that.",
    }
    ((_grid, record),) = spy.calls  # asked about the stored (pending) revision
    assert record.revision == 2
    assert client.get("/api/grids/1").json()["enabled"] is False
    confirmed = client.post("/api/grids/1/enable", params={"confirm_stop": "true"}, headers=GOOD)
    assert confirmed.status_code == 200
    assert confirmed.json()["enabled"] is True
    assert (
        "warning",
        f"Grid 1 switched ON with confirm_stop=true, accepted by the operator: {lead}{FIRES}",
    ) in grid_events(client)


def test_switching_on_without_saved_changes_is_not_asked(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client, STOP_ABOVE)
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    supervisor.summaries = lambda: {1: holding(mode="stopped")}
    spy = StopCheckSpy(FIRES)
    supervisor.stop_check = spy
    # A grid that never ran has nothing pending: its stop is the one it was saved with.
    assert client.post("/api/grids/1/enable", headers=GOOD).status_code == 200
    assert spy.calls == []


def test_an_engine_that_runs_nothing_never_refuses() -> None:
    # Without the trading lease the supervisor runs nothing: no reload, no switch-on.
    from app.engine.control import ReadOnlySupervisor

    assert ReadOnlySupervisor.stop_check(None, 1) is None  # type: ignore[arg-type]


# ----------------------------------------------- the stop check against a real grid runner


async def _world_holding_one_sol(tmp_path: Any, config: Any) -> tuple[Any, int]:
    """The reviewers' probe: a Lighter SOL-PERP grid bought 1 SOL at 99.9 (armed, paper)."""
    from runner_fakes import build_world

    from app.domain.enums import Side

    world = await build_world(tmp_path / "engine.db")
    grid_id = await world.create_grid(config)
    await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
    assert (await world.enable(grid_id)).ok
    world.arm()
    await world.advance(2)
    await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
    await world.feed(world.trade("t1", price="99.900", size="5", side=Side.SELL))
    await world.advance(2)
    return world, grid_id


async def _save_and_reload(world: Any, grid_id: int, config: Any) -> None:
    """What PUT /api/grids/{id} does after its check (as with confirm_stop=true)."""
    from app.grid.store import get_grid, update_grid

    record = await get_grid(world.sessionmaker, grid_id)

    async def save() -> None:
        async with world.supervisor.reload_guard(grid_id):
            saved = await update_grid(
                world.sessionmaker, grid_id, record.revision, config, world.now
            )
            await world.supervisor.reload(grid_id, saved)

    await world.wait(asyncio.get_running_loop().create_task(save()))
    await world.advance(5)


async def _refusal(world: Any, grid_id: int, config: Any) -> Any:
    import dataclasses

    from app.api.grids import stop_refusal
    from app.grid.store import get_grid

    record = await get_grid(world.sessionmaker, grid_id)
    return stop_refusal(
        world.supervisor, grid_id, dataclasses.replace(record, config=config), enabling=False
    )


def _dynamic(take_profit_bps: str) -> Any:
    from runner_fakes import sol_grid_config

    return sol_grid_config(
        grid_type="dynamic",
        dynamic={
            "mode": "trailing",
            "trailing_trigger_bps": "50",
            "exit_grace_seconds": 300,
            "schedule_minutes": 240,
            "schedule_min_move_bps": "100",
            "cooldown_seconds": 0,
            "max_rebalances_per_day": 100,
        },
        range={"min_price": "98", "max_price": "102"},
        ladder={"rungs": 4},
        take_profit_bps=take_profit_bps,
        risk={"stop_loss_bps": "300"},
    )


async def test_a_range_dragged_above_the_price_is_not_refused_and_fires_nothing(
    tmp_path: Any,
) -> None:
    from runner_fakes import sol_grid_config

    world, grid_id = await _world_holding_one_sol(
        tmp_path, sol_grid_config(risk={"stop_loss_bps": "300"})
    )
    try:
        runner = world.runner(grid_id)
        assert runner.open_qty() == Decimal("1")
        moved = sol_grid_config(
            range={"min_price": "105", "max_price": "115"}, risk={"stop_loss_bps": "300"}
        )
        assert await _refusal(world, grid_id, moved) is None
        await _save_and_reload(world, grid_id, moved)
        assert (runner.rt.stop_state, runner.open_qty()) == ("none", Decimal("1"))
    finally:
        await world.close()


async def test_a_take_profit_edit_on_a_dynamic_grid_that_moved_is_not_refused(
    tmp_path: Any,
) -> None:
    # The second probe: a trailing grid moved down to about 94-98 and bought there; its saved
    # range is still 98-102 (stop 95.06, above the price 94), but a take-profit edit keeps the
    # moved range, so nothing fires and nothing may be refused.
    from runner_fakes import build_world

    from app.domain.enums import Side
    from app.orders.types import OrderPurpose

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await world.create_grid(_dynamic("50"))
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        assert (await world.enable(grid_id)).ok
        world.arm()
        await world.advance(2)
        await world.feed(world.book(bids=[("96.000", "50")], asks=[("96.010", "50")]))
        await world.advance(5)
        await world.feed(world.book(bids=[("94.000", "50")], asks=[("94.010", "50")]))
        await world.advance(5)
        runner = world.runner(grid_id)
        assert runner.rt.ladder_epoch >= 1  # it trailed down
        top = max(o.price for o in world.live_by_purpose(grid_id, OrderPurpose.BID))
        bid, ask = top - Decimal("0.02"), top - Decimal("0.01")
        await world.feed(world.book(bids=[(str(bid), "50")], asks=[(str(ask), "50")]))
        await world.feed(world.trade("t1", price=str(bid), size="5", side=Side.SELL))
        await world.advance(3)
        await world.feed(world.book(bids=[("94.000", "50")], asks=[("94.010", "50")]))
        await world.advance(3)
        held = runner.open_qty()
        assert held > 0
        assert await _refusal(world, grid_id, _dynamic("60")) is None
        await _save_and_reload(world, grid_id, _dynamic("60"))
        assert (runner.rt.stop_state, runner.open_qty()) == ("none", held)
    finally:
        await world.close()


async def test_a_tighter_stop_below_the_range_is_refused_and_would_fire(tmp_path: Any) -> None:
    # The other side: the price fell below the range (95; the 300 bps stop is at 93.12). A
    # 50 bps stop puts it at 95.52, above the price: the check says so, and applying it anyway
    # (what confirm_stop=true does) really fires the stop and sells.
    from runner_fakes import sol_grid_config

    world, grid_id = await _world_holding_one_sol(
        tmp_path, sol_grid_config(risk={"stop_loss_bps": "300"})
    )
    try:
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("95.000", "50")], asks=[("95.010", "50")]))
        await world.advance(2)
        assert runner.rt.stop_state == "none"
        tighter = sol_grid_config(risk={"stop_loss_bps": "50"})
        refusal = await _refusal(world, grid_id, tighter)
        assert refusal is not None
        assert "the stop loss would be 95.52, at or above the price 95.005" in refusal.reason
        assert refusal.message == refusal.reason + FIX_SAVE
        await _save_and_reload(world, grid_id, tighter)
        assert runner.rt.stop_state == "hit"
        assert runner.open_qty() == 0
    finally:
        await world.close()


# --------------------------------------------------------------------------- enable warnings


def test_switching_on_shows_and_logs_the_arm_checks_warnings(make_client: AppFactory) -> None:
    # The documented flow "arm, then switch a 5x grid on" never showed the leverage warning:
    # only arming reported it.
    client = ready_client(make_client)
    create(client, grid_config_json(leverage=5))
    response = client.post("/api/grids/1/enable", headers=GOOD)
    assert response.status_code == 200
    (warning,) = response.json()["warnings"]
    assert warning.startswith("Paper reserves margin at 1x and never liquidates: the 5x")
    assert ("warning", f"Grid 1: {warning}") in grid_events(client)


def test_switching_on_with_nothing_to_say_answers_no_warnings(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)
    response = client.post("/api/grids/1/enable", headers=GOOD)
    assert (response.status_code, response.json()["warnings"]) == (200, [])


class _StartedNotTrading:
    ok = True
    mode = "error"
    reasons = ("Grid 1 needs $500 of USDC for its bids, but the paper account has $0.",)
    issues = ()
    warnings = ("A paper fee below the venue's default makes paper PnL look better.",)


def test_switching_on_reports_why_the_grid_is_not_trading(make_client: AppFactory) -> None:
    client = ready_client(make_client)
    create(client)

    async def started(grid_id: int) -> Any:
        return _StartedNotTrading()

    client.app.state.supervisor.enable = started  # type: ignore[attr-defined]
    response = client.post("/api/grids/1/enable", headers=GOOD)
    assert response.status_code == 200
    assert response.json()["warnings"] == [
        "A paper fee below the venue's default makes paper PnL look better.",
        "Grid 1 needs $500 of USDC for its bids, but the paper account has $0.",
    ]
    events = grid_events(client)
    assert (
        "warning",
        "Grid 1: A paper fee below the venue's default makes paper PnL look better.",
    ) in events
    assert (
        "warning",
        "Grid 1 is switched ON but did not start trading: Grid 1 needs $500 of USDC for its "
        "bids, but the paper account has $0.",
    ) in events


# --------------------------------------------------------------------------- live status


def test_a_grids_status_is_the_runners_live_one(make_client: AppFactory) -> None:
    # The stored column is written on the runner's next tick; the answer must not lag it.
    client = ready_client(make_client)
    create(client)
    supervisor = client.app.state.supervisor  # type: ignore[attr-defined]
    supervisor.summaries = lambda: {1: holding()}  # the runner says "disarmed"
    stored = query_db(client.db_path, "SELECT status FROM grids")  # type: ignore[attr-defined]
    assert stored == [("stopped",)]
    body = client.get("/api/grids/1").json()
    assert body["status"] == body["runtime"]["status"] == "disarmed"
    listed = client.get("/api/grids").json()["grids"][0]
    assert listed["status"] == "disarmed"
