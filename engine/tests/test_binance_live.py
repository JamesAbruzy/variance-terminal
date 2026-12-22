"""LIVE checks against Binance's public mainnet market data (no keys, no orders).

Skipped unless pytest runs with ``--live`` (DECISIONS D-066); scripts/check.* never run them:

    .venv/Scripts/python -m pytest -q -s --live -m live -k binance

``-s`` shows the printed summary (counts, best bid / ask, funding, latency per link).
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from decimal import Decimal
from typing import Any

import pytest

from app.core.config import Settings
from app.domain.enums import MarketType, Timeframe
from app.domain.models import MAX_FUNDING_RATE, Candle, OrderBook, Trade
from app.venues.binance import BinanceAdapter

pytestmark = pytest.mark.live

# What Binance listed on 2026-10-10 (Phase 2 contract §2). The adapter builds its map from
# live metadata; this only checks that the owner's watchlist is still there.
EXPECTED_PERPS = {"BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "LIT-PERP", "PRL-PERP"}
EXPECTED_USDC_PERPS = {"BTC-USDC-PERP", "ETH-USDC-PERP", "SOL-USDC-PERP"}


def _adapter() -> BinanceAdapter:
    return BinanceAdapter(Settings.model_construct())  # reads no keys, no .env


def _leftover_tasks() -> list[asyncio.Task[Any]]:
    return [
        t
        for t in asyncio.all_tasks()
        if not t.done() and t.get_name().startswith(("binance-", "link"))
    ]


async def test_binance_live_market_data_contract() -> None:
    adapter = _adapter()
    try:
        await asyncio.wait_for(adapter.connect(), 30)
        markets = {m.symbol: m for m in await adapter.get_markets()}
        perps = {s for s, m in markets.items() if m.market_type == MarketType.PERP}
        assert perps >= EXPECTED_PERPS | EXPECTED_USDC_PERPS
        assert {"HYPE-USDC-PERP", "LIT-USDC-PERP", "PRL-USDC-PERP"}.isdisjoint(perps)
        assert "SOL/USDC" in markets

        books: list[OrderBook] = []
        first_book = asyncio.Event()

        async def on_book(book: OrderBook) -> None:
            books.append(book)
            first_book.set()

        await adapter.subscribe_book("BTC-PERP", 50, on_book)
        try:
            await asyncio.wait_for(first_book.wait(), 15)
        except TimeoutError:
            pytest.fail("no valid BTC-PERP book within 15 s")
        book = books[-1]
        assert book.bids[0].price < book.asks[0].price

        candles = await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=100)
        assert len(candles) == 100
        assert all(c.closed for c in candles[:-1]) and candles[-1].closed is False

        tickers = await adapter.get_tickers()
        assert tickers
        funding = [t.funding for t in tickers if t.funding is not None]
        assert funding
        for rate in funding:
            assert abs(rate.rate) <= MAX_FUNDING_RATE
            assert rate.interval_hours in (1, 2, 4, 8) and rate.unit_confirmed is True
        sol = await adapter.get_funding("SOL-USDC-PERP")
        print(
            f"\nBinance contract check: {len(markets)} markets, {len(tickers)} tickers; "
            f"BTC-PERP bid {book.bids[0].price} ask {book.asks[0].price} seq {book.seq}; "
            f"SOL-USDC-PERP funding {sol.rate} per {sol.interval_hours} h "
            f"(confirmed={sol.unit_confirmed}); budget {await adapter.get_rate_limit_budget()}"
        )
    finally:
        await adapter.close()
    await asyncio.sleep(0)
    assert _leftover_tasks() == []


async def test_binance_live_smoke_30_seconds() -> None:
    """~30 s on the three real links: heartbeats, sane books, live trades, clean close."""
    adapter = _adapter()
    counts: Counter[str] = Counter()
    last_books: dict[str, OrderBook] = {}
    trades: list[Trade] = []
    candles: list[Candle] = []
    problems: list[str] = []

    def on_book(symbol: str) -> Any:
        async def handler(book: OrderBook) -> None:
            counts[f"book {symbol}"] += 1
            previous = last_books.get(symbol)
            if (
                previous is not None
                and book.seq is not None
                and previous.seq is not None
                and book.seq <= previous.seq
            ):
                problems.append(f"{symbol} seq went from {previous.seq} to {book.seq}")
            if book.bids and book.asks and book.bids[0].price >= book.asks[0].price:
                problems.append(f"{symbol} crossed book published")
            last_books[symbol] = book

        return handler

    async def on_trade(trade: Trade) -> None:
        counts[f"trades {trade.symbol}"] += 1
        trades.append(trade)

    async def on_candle(candle: Candle) -> None:
        counts[f"candle {candle.symbol}"] += 1
        candles.append(candle)

    latencies: dict[str, list[int]] = {}
    started = time.monotonic()
    try:
        await asyncio.wait_for(adapter.connect(), 30)
        for symbol in ("BTC-PERP", "SOL-USDC-PERP", "SOL/USDC", "ETH-PERP"):
            await adapter.subscribe_book(symbol, 50, on_book(symbol))
        await adapter.subscribe_trades("BTC-PERP", on_trade)
        await adapter.subscribe_trades("SOL/USDT", on_trade)
        await adapter.subscribe_candles("BTC-PERP", Timeframe.M1, on_candle)
        while time.monotonic() - started < 30:
            await asyncio.sleep(1.0)
            for link in adapter.link_health():
                if link.latency_ms is not None:
                    latencies.setdefault(link.name, []).append(link.latency_ms)
        health = adapter.health()
        links = adapter.link_health()
        now = adapter.transport.clock()
        assert health.connected, f"not connected: {links}"
        for link in links:
            assert link.last_heard_at is not None
            assert (now - link.last_heard_at).total_seconds() < 5, f"{link.name} is stale"
            assert link.latency_ms is not None
        assert set(last_books) == {"BTC-PERP", "SOL-USDC-PERP", "SOL/USDC", "ETH-PERP"}
        btc = last_books["BTC-PERP"]
        spread = (btc.asks[0].price - btc.bids[0].price) / btc.bids[0].price
        assert spread < Decimal("0.001"), f"BTC-PERP spread {spread} looks wrong"
        assert trades, "no live trade in 30 s"
        assert candles, "no live candle in 30 s"
        assert problems == []
        elapsed = time.monotonic() - started
        print(f"\nBinance live smoke, {elapsed:.0f} s:")
        for name, count in sorted(counts.items()):
            print(f"  {name:<26} {count:>5} messages ({count / elapsed:.1f}/s)")
        for symbol, book in sorted(last_books.items()):
            print(
                f"  {symbol:<14} bid {book.bids[0].price} ask {book.asks[0].price} "
                f"seq {book.seq} levels {len(book.bids)}/{len(book.asks)}"
            )
        for link in links:
            samples = latencies.get(link.name, [])
            print(
                f"  link {link.name:<15} latency now {link.latency_ms} ms, "
                f"min {min(samples)} / max {max(samples)} ms over {len(samples)} samples, "
                f"reconnects {link.reconnects}, last_error {link.last_error}"
            )
        print(
            f"  resyncs {adapter.stats.resyncs}, parse_errors {adapter.stats.parse_errors}, "
            f"last_error {adapter.stats.last_error}"
        )
        print(f"  REST budget {await adapter.get_rate_limit_budget()}")
    finally:
        await adapter.close()
    await asyncio.sleep(0)
    assert _leftover_tasks() == []
    assert not adapter.health().connected
