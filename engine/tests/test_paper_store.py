"""The paper store and restarts (Phase 4 contract §8.14, §8.15): the ``paper_*`` tables on a
temporary SQLite file, commit before emit, what a restart brings back (orders waiting for
their market's first book, overdue cancels, the high-water mark that keeps replayed prints
from filling twice), and reset."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from helpers import create_schema, query_db, sqlite_url
from paper_fakes import LIGHTER_SOL, T0, PaperHarness, ms

from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import OrderState, Side, VenueId
from app.paper.broker import PaperResetRefused
from app.paper.store import MemoryPaperStore, SqlPaperStore

LI = VenueId.LIGHTER
D = Decimal


@pytest.fixture
async def sql_store(tmp_path: Path) -> AsyncIterator[SqlPaperStore]:
    db_path = tmp_path / "paper.db"
    create_schema(db_path)
    engine = make_engine(sqlite_url(db_path))
    store = SqlPaperStore(make_sessionmaker(engine))
    store.db_path = db_path  # type: ignore[attr-defined]
    yield store
    await engine.dispose()


@pytest.fixture
async def harnesses() -> AsyncIterator[list[PaperHarness]]:
    built: list[PaperHarness] = []
    yield built
    for h in built:
        await h.close()


async def _start(built: list[PaperHarness], store: Any, start: Any = T0) -> PaperHarness:
    h = await PaperHarness.create(LIGHTER_SOL, store=store, start=start)
    built.append(h)
    return h


async def test_a_new_account_starts_with_its_balances(
    sql_store: SqlPaperStore, harnesses: list[PaperHarness]
) -> None:
    await _start(harnesses, sql_store)
    rows = query_db(
        sql_store.db_path,  # type: ignore[attr-defined]
        "select venue, account, asset, total, locked from paper_balances order by venue, asset",
    )
    assert ("lighter", "main", "USDC", "10000", "0") in rows
    assert ("lighter", "main", "USDT", "10000", "0") in rows
    accounts = query_db(
        sql_store.db_path,  # type: ignore[attr-defined]
        "select venue, account, starting_balance, next_order_seq, next_fill_seq "
        "from paper_accounts",
    )
    assert ("lighter", "main", "10000", 1, 1) in accounts


async def test_every_change_is_stored_and_a_restart_brings_it_back(
    sql_store: SqlPaperStore, harnesses: list[PaperHarness]
) -> None:
    h = await _start(harnesses, sql_store)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    order = await h.place(side=Side.BUY, price="99.990", size="1.000")
    await h.feed(h.trade("t1", price="99.980", size="0.4", side=Side.SELL, at=h.now + ms(200)))
    await h.close()
    db = sql_store.db_path  # type: ignore[attr-defined]
    assert query_db(db, "select state, filled_size, avg_fill_price from paper_orders") == [
        ("partially_filled", "0.400", "99.99")
    ]
    assert query_db(
        db, "select fill_id, price, size, fee, liquidity, trade_id from paper_fills"
    ) == [("paperfill-lighter-1", "99.990", "0.400", "0.000000000000", "maker", "t1")]
    assert query_db(db, "select symbol, size, entry_price from paper_positions") == [
        ("SOL-PERP", "0.400", "99.990")
    ]
    hwm = query_db(db, "select symbol, hwm_trade_ids from paper_markets")
    assert hwm == [("SOL-PERP", '["t1"]')]
    # A restart: the order rests again, the position and the fill are there.
    later = T0 + timedelta(minutes=5)
    again = await _start(harnesses, sql_store, start=later)
    open_orders = await again.adapter().get_open_orders()
    assert [(o.client_id, o.state, o.filled_size) for o in open_orders] == [
        (order.client_id, OrderState.PARTIALLY_FILLED, D("0.400"))
    ]
    assert open_orders[0].avg_fill_price == D("99.99")
    positions = await again.adapter().get_positions()
    assert positions[0].size == D("0.400")
    fills = await again.adapter().get_fills()
    assert [f.fill_id for f in fills] == ["paperfill-lighter-1"]
    # Ids continue, never reused.
    await again.feed(again.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    second = await again.place(side=Side.BUY, price="99.980", size="1.000", client_id="77")
    assert second.venue_order_id == "paper-lighter-2"


async def test_replayed_prints_after_a_restart_never_fill(
    sql_store: SqlPaperStore, harnesses: list[PaperHarness]
) -> None:
    h = await _start(harnesses, sql_store)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    await h.place(side=Side.BUY, price="99.990", size="2.000")
    t1 = h.now + ms(200)
    await h.feed(h.trade("t1", price="99.980", size="0.4", side=Side.SELL, at=t1))
    await h.close()
    later = t1 + timedelta(seconds=30)
    again = await _start(harnesses, sql_store, start=later)
    await again.feed(again.book(bids=[("100.000", "5")], asks=[("100.010", "4")], at=later))
    # The venue replays its last trades on subscribe: the matched one, and an older one.
    await again.feed(
        again.trade("t1", price="99.980", size="0.4", side=Side.SELL, at=later + ms(10), ts=t1),
        again.trade(
            "t0", price="99.000", size="5", side=Side.SELL, at=later + ms(11), ts=t1 - ms(5)
        ),
    )
    assert again.fills() == []
    await again.feed(
        again.trade("t2", price="99.980", size="0.1", side=Side.SELL, at=later + ms(300))
    )
    assert [f.size for f in again.fills()] == [D("0.100")]


async def test_an_order_accepted_before_a_crash_activates_on_the_first_book(
    sql_store: SqlPaperStore, harnesses: list[PaperHarness]
) -> None:
    h = await _start(harnesses, sql_store)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    task = h.start_place(h.request(side=Side.BUY, price="99.990", size="1.000"))
    await h.settle()
    assert h.orders()[-1].state == OrderState.PENDING
    await h.close()  # a crash inside the latency: the order was accepted, not active
    task.cancel()
    later = T0 + timedelta(minutes=1)
    again = await _start(harnesses, sql_store, start=later)
    await again.advance(1)
    pending = await again.adapter().get_open_orders()
    assert [o.state for o in pending] == [OrderState.PENDING]  # no book yet: it waits
    await again.feed(again.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    resting = await again.adapter().get_open_orders()
    assert [o.state for o in resting] == [OrderState.RESTING]
    assert [o.state for o in again.orders()][-1] == OrderState.RESTING


async def test_an_overdue_cancel_applies_at_once_after_a_restart(
    sql_store: SqlPaperStore, harnesses: list[PaperHarness]
) -> None:
    h = await _start(harnesses, sql_store)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    order = await h.place(side=Side.BUY, price="99.990", size="1.000")
    cancel = h.adapter().cancel_order("SOL-PERP", client_id=order.client_id)
    task = asyncio.get_running_loop().create_task(cancel)
    await h.finish(task)  # acknowledged; the effect is 300 ms later
    await h.close()
    again = await _start(harnesses, sql_store, start=T0 + timedelta(minutes=1))
    await again.advance(0)  # timers already due run at once
    assert await again.adapter().get_open_orders() == []
    assert [o.state for o in again.orders()] == [OrderState.CANCELLED]


async def test_reset_is_refused_with_open_orders_and_keeps_the_sequences(
    sql_store: SqlPaperStore, harnesses: list[PaperHarness]
) -> None:
    h = await _start(harnesses, sql_store)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    order = await h.place(side=Side.BUY, price="99.990", size="1.000")
    await h.feed(h.trade("t1", price="99.980", size="1", side=Side.SELL, at=h.now + ms(200)))
    second = await h.place(side=Side.BUY, price="99.980", size="1.000")
    with pytest.raises(PaperResetRefused) as refused:
        await h.broker.reset(LI)
    assert refused.value.reasons == ("1 orders are still open or accepted on paper Lighter.",)
    cancel = asyncio.get_running_loop().create_task(
        h.adapter().cancel_order("SOL-PERP", client_id=second.client_id)
    )
    await h.finish(cancel)
    await h.advance(1)
    report = await h.broker.reset(LI)
    assert report.venues == (LI,)
    assert report.realized_before_usd == D("0")
    assert report.equity_before_usd > D("19999")  # two collateral balances, roughly 10000 each
    view = h.broker.account_view(LI, "main")
    assert [(b.asset, b.total) for b in view.balances] == [
        ("USDC", D("10000")),
        ("USDT", D("10000")),
    ]
    assert view.positions == ()
    assert view.reset_at is not None
    db = sql_store.db_path  # type: ignore[attr-defined]
    assert query_db(db, "select count(*) from paper_orders") == [(0,)]
    assert query_db(db, "select count(*) from paper_fills") == [(0,)]
    assert query_db(db, "select count(*) from paper_markets") == [(1,)]  # kept
    third = await h.place(side=Side.BUY, price="99.980", size="1.000")
    assert third.venue_order_id == "paper-lighter-3"  # never reused
    assert order.venue_order_id == "paper-lighter-1"


async def test_the_memory_store_behaves_like_the_sql_store(harnesses: list[PaperHarness]) -> None:
    store = MemoryPaperStore()
    h = await _start(harnesses, store)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    await h.place(side=Side.BUY, price="99.990", size="1.000")
    await h.feed(h.trade("t1", price="99.980", size="1", side=Side.SELL, at=h.now + ms(200)))
    await h.close()
    again = await _start(harnesses, store, start=T0 + timedelta(minutes=1))
    assert [f.fill_id for f in await again.adapter().get_fills()] == ["paperfill-lighter-1"]
    closed = await again.adapter().get_order("SOL-PERP", client_id="1")
    assert closed is not None and closed.state == OrderState.FILLED
    assert await again.adapter().get_order("SOL-PERP", client_id="999") is None
