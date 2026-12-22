"""Boot of the order manager (Part 5 §6.2, §6.12, §10.12): a stored order row that cannot be
read back FAILS the start after a few attempts instead of hanging it, so the engine still
finishes starting (UI and kill switch reachable) and refuses to arm (review finding)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from grid_helpers import SOL_META
from helpers import ALLOWED_ORIGIN, AppFactory, login, make_settings
from market_fakes import FakeMarketAdapter
from orders_fakes import OrderEnv, build_order_manager, intent
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.domain.enums import OrderState, VenueId
from app.engine.market_data.config import HubConfig
from app.orders.store import UnreadableOrderRow
from app.orders.worker import BOOT_LOAD_ATTEMPTS
from app.venues.base import MAIN_ACCOUNT
from app.venues.stubs import STUB_CLASSES

LIGHTER = VenueId.LIGHTER
CORRUPT_PRICE = "1e5"  # not the plain notation DecimalText writes: refused, never guessed at


async def _db_with_one_order(db: Path) -> OrderEnv:
    """A database holding one resting paper order of Lighter ``main`` (row 1)."""
    env = await build_order_manager(db)
    await env.om.place(intent())
    await env.close()
    return env


def _corrupt_the_price(db: Path) -> None:
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE orders SET price = ? WHERE id = 1", (CORRUPT_PRICE,))
        con.commit()
    finally:
        con.close()


async def _start_in_background(env: OrderEnv, seconds: int = 30) -> asyncio.Task[None]:
    """Run ``om.start()`` while virtual time moves (its retries wait on the scheduler)."""
    start = asyncio.create_task(env.om.start())
    for _ in range(seconds):
        await env.settle()
        if start.done():
            break
        await env.advance(1)
    return start


async def test_an_unreadable_order_row_fails_the_start_and_names_the_row(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "corrupt.db"
    first = await _db_with_one_order(db)
    _corrupt_the_price(db)
    env = await build_order_manager(
        db, adapters={LIGHTER: first.adapter}, create=False, start_manager=False
    )
    try:
        with caplog.at_level(logging.ERROR):
            start = await _start_in_background(env)
        assert start.done(), "om.start() must fail, not retry for ever"
        with pytest.raises(UnreadableOrderRow) as raised:
            await start
        assert raised.value.row_id == 1
        # A few attempts first (a database briefly busy at start must not fail it)...
        assert caplog.text.count("Order job BootLoad for lighter main failed") == (
            BOOT_LOAD_ATTEMPTS
        )
        assert "giving up" in caplog.text
        # ...then the row is named, never its stored value.
        assert "order row 1 could not be read" in caplog.text
        assert CORRUPT_PRICE not in caplog.text
        alerts = [a for a in env.alerts.alerts if a.kind == "order_store_failed"]
        assert len(alerts) == 1
        assert "cannot be loaded" in alerts[0].title
        assert "order row 1" in alerts[0].detail and CORRUPT_PRICE not in alerts[0].detail
        # Nothing of the failed start is left running, and nothing can trade.
        assert all(worker.idle() for worker in env.om.workers().values())
        assert not env.om.boot_reconciled
        with pytest.raises(Exception, match="not running"):
            await env.om.place(intent(rung=1))
    finally:
        await env.om.stop()
        await env.engine.dispose()


async def test_a_database_briefly_busy_at_boot_does_not_fail_the_start(tmp_path: Path) -> None:
    db = tmp_path / "busy.db"
    first = await _db_with_one_order(db)
    env = await build_order_manager(
        db, adapters={LIGHTER: first.adapter}, create=False, start_manager=False
    )
    store = env.om.store((LIGHTER, MAIN_ACCOUNT))
    original = store.load_orders
    failures = {"left": BOOT_LOAD_ATTEMPTS - 1}

    async def busy(session: Any, *, closed_limit: int) -> Any:
        if failures["left"]:
            failures["left"] -= 1
            raise OperationalError("SELECT orders", {}, Exception("database is locked"))
        return await original(session, closed_limit=closed_limit)

    store.load_orders = busy  # type: ignore[method-assign]
    try:
        start = await _start_in_background(env)
        await start  # started after two failed attempts
        record = env.om.order(LIGHTER, MAIN_ACCOUNT, "1")
        assert record is not None and record.state == OrderState.RESTING
        assert "order_store_failed" not in env.alerts.kinds()
    finally:
        await env.close()


# --------------------------------------------------------------------------- the whole engine


FAST = HubConfig(connect_retry_initial_s=0.02, health_check_s=0.02, ticker_push_s=0.05)
GOOD = {"Origin": ALLOWED_ORIGIN}


def _adapters(settings: Settings) -> dict[Any, Any]:
    built: dict[Any, Any] = {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}
    built[(LIGHTER, MAIN_ACCOUNT)] = FakeMarketAdapter.for_venue(LIGHTER)(
        settings, markets=[SOL_META]
    )
    return built


def _wait_for(condition: Callable[[], bool], timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("condition never became true")
        time.sleep(0.02)


def test_the_engine_finishes_starting_and_refuses_to_arm(
    tmp_path: Path, make_client: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "engine-corrupt.db"
    asyncio.run(_db_with_one_order(db))
    _corrupt_the_price(db)
    settings = make_settings(db, market_data_enabled=True, market_data_venues="lighter")
    with caplog.at_level(logging.ERROR):
        client = make_client(
            settings=settings, app_kwargs={"adapter_factory": _adapters, "hub_config": FAST}
        )
    # The lifespan finished: the API answers.
    login(client)
    status = client.get("/api/engine")
    assert status.status_code == 200
    assert status.json()["arm_state"] == "disarmed"
    response = client.post("/api/engine/arm", json={"confirm": "ARM"}, headers=GOOD)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "engine_busy"
    assert "the trading engine did not start (UnreadableOrderRow)" in error["message"]
    assert "order row 1 could not be read" in caplog.text
    assert CORRUPT_PRICE not in caplog.text
    # The kill switch is reachable and finishes (it cancels venue-wide).
    assert client.post("/api/engine/kill", headers=GOOD).status_code == 202
    _wait_for(lambda: client.get("/api/engine").json()["kill"]["state"] == "done")
