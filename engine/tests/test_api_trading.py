"""Trading views (Phase 4 contract §11.4): orders, fills, paper accounts, reconciliation and
the paper reset with every refusal. The whole engine runs on in-memory market data."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from grid_helpers import grid_config_json
from helpers import AppFactory, login, query_db
from test_api_engine import GOOD, engine, error, paper_client, wait_for

from app.domain.enums import VenueId
from app.venues.errors import VenueUnavailable


def insert_order(db: Path, **values: Any) -> None:
    row = {
        "mode": "paper",
        "venue": "lighter",
        "account": "main",
        "symbol": "SOL-PERP",
        "client_id": "17",
        "venue_order_id": "paper-lighter-17",
        "venue_client_id": "17",
        "side": "buy",
        "order_type": "limit",
        "time_in_force": "post_only",
        "post_only": 1,
        "reduce_only": 0,
        "price": "105.320",
        "size": "0.395",
        "filled_size": "0",
        "avg_fill_price": None,
        "state": "resting",
        "reject_reason": None,
        "grid_id": 3,
        "purpose": "bid",
        "ladder_epoch": 0,
        "rung_index": 1,
        "created_at": "2026-10-09 12:00:00.000000",
        "sent_at": "2026-10-09 12:00:00.000000",
        "updated_at": "2026-10-09 12:00:01.000000",
        "cancel_attempts": 0,
        "amend_unconfirmed": 0,
    }
    row.update(values)
    conn = sqlite3.connect(db)
    try:
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO orders ({columns}) VALUES ({marks})", list(row.values()))  # noqa: S608
        conn.commit()
    finally:
        conn.close()


def insert_fill(db: Path, **values: Any) -> None:
    row = {
        "mode": "paper",
        "venue": "lighter",
        "account": "main",
        "symbol": "SOL-PERP",
        "fill_id": "paperfill-lighter-9",
        "order_row_id": None,
        "client_id": "17",
        "venue_order_id": "paper-lighter-17",
        "side": "buy",
        "price": "105.320",
        "size": "0.395",
        "fee": "0",
        "fee_asset": "USDC",
        "liquidity": "maker",
        "grid_id": 3,
        "purpose": "bid",
        "ladder_epoch": 0,
        "rung_index": 1,
        "ts": "2026-10-09 12:00:02.000000",
        "received_at": "2026-10-09 12:00:02.000000",
    }
    row.update(values)
    conn = sqlite3.connect(db)
    try:
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO fills ({columns}) VALUES ({marks})", list(row.values()))  # noqa: S608
        conn.commit()
    finally:
        conn.close()


def test_every_route_needs_a_session(client: Any) -> None:
    for method, path in [
        ("GET", "/api/orders"),
        ("GET", "/api/fills"),
        ("GET", "/api/positions"),
        ("GET", "/api/reconciliation"),
        ("POST", "/api/reconciliation/run"),
        ("POST", "/api/paper/reset"),
    ]:
        assert client.request(method, path, json={}).status_code == 401, path


def test_orders_and_fills(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    db = client.db_path  # type: ignore[attr-defined]
    assert client.get("/api/orders").json()["orders"] == []
    insert_order(db)
    insert_order(
        db,
        client_id="18",
        venue_order_id="paper-lighter-18",
        state="filled",
        filled_size="0.395",
        avg_fill_price="105.320",
        closed_at="2026-10-09 12:00:02.000000",
        grid_id=4,
    )
    insert_order(
        db,
        client_id="19",
        venue_order_id=None,
        state="pending",
        unknown_since="2026-10-09 12:00:05.000000",
        cancel_requested_at="2026-10-09 12:00:06.000000",
        cancel_reason="kill",
    )
    insert_fill(db)
    open_orders = client.get("/api/orders").json()["orders"]
    assert [o["client_id"] for o in open_orders] == ["19", "17"]  # newest first
    resting = open_orders[1]
    assert resting == {
        "venue": "lighter",
        "account": "main",
        "mode": "paper",
        "symbol": "SOL-PERP",
        "client_id": "17",
        "venue_order_id": "paper-lighter-17",
        "side": "buy",
        "price": "105.320",
        "size": "0.395",
        "filled_size": "0",
        "avg_fill_price": None,
        "state": "resting",
        "time_in_force": "post_only",
        "post_only": True,
        "reduce_only": False,
        "reject_reason": None,
        "grid_id": 3,
        "purpose": "bid",
        "ladder_epoch": 0,
        "rung_index": 1,
        "created_at": "2026-10-09T12:00:00.000Z",
        "updated_at": "2026-10-09T12:00:01.000Z",
        "closed_at": None,
        "unknown_outcome": False,
        "cancel_requested": False,
        "cancel_reason": None,
    }
    unknown = open_orders[0]
    assert (unknown["unknown_outcome"], unknown["cancel_requested"], unknown["cancel_reason"]) == (
        True,
        True,
        "kill",
    )
    recent = client.get("/api/orders", params={"state": "recent", "grid_id": 4}).json()["orders"]
    assert [o["client_id"] for o in recent] == ["18"]
    assert client.get("/api/orders", params={"venue": "binance"}).json()["orders"] == []
    assert client.get("/api/orders", params={"state": "all"}).status_code == 422
    assert client.get("/api/orders", params={"limit": 501}).status_code == 422
    fills = client.get("/api/fills").json()
    assert fills["fills"] == [
        {
            "venue": "lighter",
            "account": "main",
            "mode": "paper",
            "symbol": "SOL-PERP",
            "fill_id": "paperfill-lighter-9",
            "client_id": "17",
            "side": "buy",
            "price": "105.320",
            "size": "0.395",
            "fee": "0",
            "fee_asset": "USDC",
            "liquidity": "maker",
            "grid_id": 3,
            "purpose": "bid",
            "rung_index": 1,
            "ts": "2026-10-09T12:00:02.000Z",
        }
    ]
    assert "server_time" in fills
    assert client.get("/api/fills", params={"grid_id": 99}).json()["fills"] == []


def test_paper_accounts(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    body = client.get("/api/positions").json()
    (account,) = body["accounts"]
    assert (account["venue"], account["account"], account["mode"]) == ("lighter", "main", "paper")
    assert account["starting_balance"] == "10000"
    assert account["halted"] is None
    assets = {b["asset"]: b for b in account["balances"]}
    assert set(assets) == {"USDC", "USDT"}
    assert assets["USDC"] == {
        "asset": "USDC",
        "total": "10000",
        "available": "10000",
        "locked": "0",
    }
    assert account["positions"] == []
    assert account["equity_usd"] == "20000"
    assert account["rate_budget"]["window_seconds"] == 60


def test_no_paper_accounts_without_market_data(client: Any) -> None:
    login(client)
    assert client.get("/api/positions").json()["accounts"] == []


def test_reconciliation(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    body = client.get("/api/reconciliation").json()
    assert set(body) == {"runs", "mismatches", "server_time"}
    boot = body["runs"][-1]
    assert (boot["venue"], boot["trigger"], boot["ok"]) == ("lighter", "boot", True)
    started = client.post("/api/reconciliation/run", headers=GOOD)
    assert started.status_code == 202
    assert started.json() == {"started": True}
    wait_for(
        lambda: any(
            r["trigger"] == "manual" for r in client.get("/api/reconciliation").json()["runs"]
        )
    )
    assert client.get("/api/reconciliation", params={"limit": 0}).status_code == 422


def test_reconciliation_run_without_trading_adapters(client: Any) -> None:
    login(client)
    response = client.post("/api/reconciliation/run", headers=GOOD)
    assert (response.status_code, response.json()) == (202, {"started": False})


# --------------------------------------------------------------------------- paper reset


def test_reset_needs_RESET(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    response = client.post("/api/paper/reset", json={"confirm": "reset"}, headers=GOOD)
    assert response.status_code == 422
    assert error(response) == {
        "code": "reset_confirm_mismatch",
        "message": "Type RESET (in capitals) to reset the paper accounts.",
    }


def test_reset_is_refused_while_armed_or_a_grid_is_on(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    created = client.post("/api/grids", json={"config": grid_config_json()}, headers=GOOD)
    grid_id = created.json()["id"]
    assert client.post(f"/api/grids/{grid_id}/enable", headers=GOOD).status_code == 200
    response = client.post("/api/paper/reset", json={"confirm": "RESET"}, headers=GOOD)
    assert response.status_code == 409
    body = error(response)
    assert body["code"] == "paper_reset_refused"
    assert "The engine must be DISARMED." in body["reasons"]
    assert "Switch every grid off first." in body["reasons"]


def test_reset(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    response = client.post(
        "/api/paper/reset", json={"confirm": "RESET", "venue": "lighter"}, headers=GOOD
    )
    assert response.status_code == 200
    (account,) = response.json()["accounts"]
    assert account["reset_at"] is not None
    events = client.app.state.engine_runs  # type: ignore[attr-defined]
    assert events is not None
    assert engine(client)["arm_state"] == "disarmed"


def test_reset_is_refused_in_live_mode(make_client: AppFactory) -> None:
    client = paper_client(make_client, trading_mode="live", reconciled=False)
    response = client.post("/api/paper/reset", json={"confirm": "RESET"}, headers=GOOD)
    assert (response.status_code, error(response)["code"]) == (409, "not_paper_mode")


def test_reset_is_refused_without_the_lease(make_client: AppFactory) -> None:
    first = paper_client(make_client)
    settings = first.app.state.settings  # type: ignore[attr-defined]
    second = paper_client(make_client, settings=settings, reconciled=False)
    response = second.post("/api/paper/reset", json={"confirm": "RESET"}, headers=GOOD)
    assert (response.status_code, error(response)["code"]) == (409, "no_trading_lease")


# --------------------------------------------------------------- a reset that fails half-way


class TwoVenueBroker:
    """The real (Lighter) paper venue plus a pretend Binance one that can be halted, before or
    during the reset."""

    def __init__(self, real: Any, *, halted_before: bool = False) -> None:
        self.real = real
        self.halted_before = halted_before
        self.resets: list[VenueId] = []

    @property
    def venues(self) -> list[VenueId]:
        return [VenueId.LIGHTER, VenueId.BINANCE]

    def halted(self) -> dict[VenueId, str]:
        if self.halted_before:
            return {VenueId.BINANCE: "its store failed (StoreFailure)"}
        return {}

    async def reset(self, venue: VenueId | None = None) -> Any:
        assert venue is not None, "the API resets one venue at a time"
        self.resets.append(venue)
        if venue == VenueId.BINANCE:  # it halts during the reset
            raise VenueUnavailable(
                "Paper venue Binance is halted: its store failed (StoreFailure).",
                venue=VenueId.BINANCE,
            )
        return await self.real.reset(venue)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


def spy_reset_inventory(client: Any) -> list[Any]:
    supervisor = client.app.state.supervisor
    calls: list[Any] = []
    original = supervisor.reset_inventory

    async def spy(venue: Any) -> None:
        calls.append(venue)
        await original(venue)

    supervisor.reset_inventory = spy
    return calls


def test_reset_is_refused_while_a_paper_venue_is_halted(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    broker = TwoVenueBroker(client.app.state.paper, halted_before=True)  # type: ignore[attr-defined]
    client.app.state.paper = broker  # type: ignore[attr-defined]
    calls = spy_reset_inventory(client)
    before = client.get("/api/positions").json()["accounts"][0]["reset_at"]
    response = client.post("/api/paper/reset", json={"confirm": "RESET"}, headers=GOOD)
    assert response.status_code == 409
    assert error(response) == {
        "code": "paper_reset_refused",
        "message": "The paper accounts cannot be reset now.",
        "reasons": ["Paper venue Binance is halted: its store failed (StoreFailure)."],
    }
    # Nothing was reset: not Lighter's accounts, not the grids.
    assert broker.resets == []
    assert calls == []
    assert client.get("/api/positions").json()["accounts"][0]["reset_at"] == before


def test_a_reset_that_fails_half_way_keeps_each_venue_whole(make_client: AppFactory) -> None:
    client = paper_client(make_client)
    broker = TwoVenueBroker(client.app.state.paper)  # type: ignore[attr-defined]
    client.app.state.paper = broker  # type: ignore[attr-defined]
    calls = spy_reset_inventory(client)
    response = client.post("/api/paper/reset", json={"confirm": "RESET"}, headers=GOOD)
    assert response.status_code == 409
    assert error(response) == {
        "code": "paper_reset_refused",
        "message": "The paper reset did not finish: some venues were reset, others were not.",
        "reasons": [
            "Paper venue Binance is halted: its store failed (StoreFailure).",
            "Reset: Lighter. Not reset: Binance.",
        ],
    }
    # Lighter: its paper accounts AND its grids were reset; Binance: neither.
    assert broker.resets == [VenueId.LIGHTER, VenueId.BINANCE]
    assert calls == [VenueId.LIGHTER]
    assert client.get("/api/positions").json()["accounts"][0]["reset_at"] is not None
    db = client.db_path  # type: ignore[attr-defined]
    logged = [r[0] for r in query_db(db, "SELECT message FROM event_log")]
    assert any(m.startswith("Paper accounts reset (Lighter): equity before $") for m in logged)


def test_the_reset_message_says_realised_before_fees(make_client: AppFactory) -> None:
    # The paper ledger's realised PnL excludes fees; the grids' realised is net of them. The
    # message must not use the grids' word for the gross figure.
    client = paper_client(make_client)
    response = client.post("/api/paper/reset", json={"confirm": "RESET"}, headers=GOOD)
    assert response.status_code == 200
    db = client.db_path  # type: ignore[attr-defined]
    logged = [r[0] for r in query_db(db, "SELECT message FROM event_log")]
    assert (
        "Paper accounts reset (Lighter): equity before $20000.00, realised before fees $0.00"
        in logged
    )
