"""Live checks against Lighter's PUBLIC mainnet endpoints (no keys; read-only).

Skipped unless pytest runs with ``--live`` (tests/conftest.py)::

    .venv/Scripts/python -m pytest -q --live -m live -k lighter -s

Each test makes 4 REST requests (Lighter's market-data budget is 30 a minute) and closes
every connection in a ``finally``.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from decimal import Decimal

import pytest

from app.core.config import Settings
from app.domain.enums import Timeframe
from app.domain.models import MAX_FUNDING_RATE, Candle, OrderBook, Trade
from app.venues.lighter import LighterAdapter

pytestmark = pytest.mark.live

WATCHLIST = ("BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "LIT-PERP", "PRL-PERP")


async def _wait_for(condition, timeout_s: float) -> bool:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.05)
    return bool(condition())


async def test_lighter_live_contract() -> None:
    adapter = LighterAdapter(Settings(_env_file=None))
    books: list[OrderBook] = []

    async def on_book(book: OrderBook) -> None:
        books.append(book)

    try:
        await adapter.connect()
        symbols = {meta.symbol for meta in await adapter.get_markets()}
        assert set(WATCHLIST) <= symbols  # as observed 2026-10-10 (contract §2)
        assert not any(symbol.endswith("-USDC-PERP") for symbol in symbols)  # aliases (D-055)

        await adapter.subscribe_book("BTC-PERP", 50, on_book)
        assert await _wait_for(lambda: bool(books), 15.0), "no BTC book within 15 s"
        book = books[0]
        assert book.bids and book.asks and book.bids[0].price < book.asks[0].price

        candles = await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=100)
        assert len(candles) == 100
        assert all(c.closed for c in candles[:-1]) and candles[-1].closed is False

        assert await _wait_for(lambda: bool(adapter._tickers), 10.0), "no market_stats yet"
        tickers = await adapter.get_tickers()
        assert tickers
        funding = await adapter.get_funding("BTC-PERP")
        assert abs(funding.rate) <= MAX_FUNDING_RATE
        assert funding.interval_hours == 1 and funding.unit_confirmed is False
    finally:
        await adapter.close()
    assert adapter.health().connected is False


async def test_lighter_live_30_second_feed() -> None:
    """Connect for ~30 s and report what the feed looked like (run with -s to see it)."""
    adapter = LighterAdapter(Settings(_env_file=None))
    books: Counter[str] = Counter()
    last_book: dict[str, OrderBook] = {}
    trades: list[Trade] = []
    candles: list[Candle] = []
    latencies: list[int] = []
    max_silence_s = 0.0

    async def on_book(book: OrderBook) -> None:
        books[book.symbol] += 1
        last_book[book.symbol] = book

    async def on_trade(trade: Trade) -> None:
        trades.append(trade)

    async def on_candle(candle: Candle) -> None:
        candles.append(candle)

    started = time.monotonic()
    try:
        await adapter.connect()
        connected_after = time.monotonic() - started
        for symbol in WATCHLIST:
            await adapter.subscribe_book(symbol, 50, on_book)
        await adapter.subscribe_trades("BTC-PERP", on_trade)
        await adapter.subscribe_candles("BTC-PERP", Timeframe.M1, on_candle)
        replay = 0
        await asyncio.sleep(2.0)
        replay = len(trades)  # the subscribe answer replays recent trades
        window_start = time.monotonic()
        while time.monotonic() - window_start < 28.0:
            await asyncio.sleep(0.5)
            health = adapter.health()
            assert health.connected, f"link dropped: {adapter.link_health()}"
            if health.latency_ms is not None:
                latencies.append(health.latency_ms)
            assert health.last_heard_at is not None
            silence = (adapter.transport.clock() - health.last_heard_at).total_seconds()
            max_silence_s = max(max_silence_s, silence)
        elapsed = time.monotonic() - window_start
        link = adapter.link_health()[0]
        tickers = await adapter.get_tickers()
        budget = await adapter.get_rate_limit_budget()
    finally:
        await adapter.close()

    lines = [
        f"connect (REST + socket): {connected_after:.2f} s",
        f"latency ms: min {min(latencies)} / median {sorted(latencies)[len(latencies) // 2]}"
        f" / max {max(latencies)}  (ping round trip)",
        f"max silence seen: {max_silence_s:.2f} s (stale threshold 5 s)",
        f"books published: {sum(books.values())} ({sum(books.values()) / 30:.1f}/s) "
        + ", ".join(f"{s} {n}" for s, n in sorted(books.items())),
        f"trades: replayed {replay}, live {len(trades) - replay} "
        f"({(len(trades) - replay) / elapsed:.2f}/s)",
        f"candle updates: {len(candles)}, closed bars: {sum(1 for c in candles if c.closed)}",
        f"tickers: {len(tickers)}, resyncs: {dict(adapter.stats.resyncs)}, "
        f"parse errors: {adapter.stats.parse_errors}, reconnects: {link.reconnects}, "
        f"bad frames: {adapter._link.bad_frames if adapter._link else '-'}",
        f"REST budget left: {budget.remaining}/{budget.limit} per {budget.window_seconds} s",
    ]
    spreads: dict[str, Decimal] = {}
    for symbol, book in sorted(last_book.items()):
        bid, ask = book.bids[0].price, book.asks[0].price
        spreads[symbol] = (ask - bid) / ((ask + bid) / 2) * 10000
        lines.append(
            f"  {symbol:<10} bid {bid} ask {ask} spread {spreads[symbol]:.2f} bps seq {book.seq}"
        )
    print("\nLighter live feed, 30 s:\n" + "\n".join(lines))

    # Sane books: never crossed, and a spread under 5 % (PRL is thin: ~115 bps observed).
    assert all(Decimal(0) < spread < Decimal(500) for spread in spreads.values()), spreads
    assert set(books) == set(WATCHLIST)
    assert latencies and max_silence_s < 5.0
    assert len(trades) > replay, "no live BTC trade in 30 s"
    assert adapter.stats.parse_errors == 0
    assert adapter.health().connected is False
