"""LIVE: Hyperliquid's public MAINNET market data, for about 30 seconds.

Skipped unless pytest runs with ``--live`` (D-066); scripts/check.* never run it:

    .venv/Scripts/python -m pytest -q --live -m live -k hyperliquid -s     (Git Bash)

Public, unauthenticated endpoints only: no keys, no account data, no orders. It uses about 140
REST weight of the 600-a-minute market-data budget. ``-s`` shows the printed observations
(latency, message rates, a book's best bid / ask, funding).
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.config import Settings
from app.domain.enums import MarketType, Timeframe
from app.domain.models import Candle, OrderBook, Trade
from app.domain.types import decimal_to_plain_str
from app.venues.hyperliquid import HyperliquidAdapter

pytestmark = pytest.mark.live

RUN_S = 30.0
BOOK_WITHIN_S = 15.0
WATCHLIST_PERPS = ("BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "LIT-PERP")  # §2, observed


async def test_hyperliquid_public_market_data_live() -> None:
    # model_construct: defaults only, nothing read from the environment or a .env (no keys).
    adapter = HyperliquidAdapter(Settings.model_construct())
    books: list[OrderBook] = []
    trades: list[Trade] = []
    candles: list[Candle] = []
    latencies: list[int] = []
    max_silence_s = 0.0

    first_book = asyncio.Event()

    async def on_book(book: OrderBook) -> None:
        books.append(book)
        first_book.set()

    async def on_trade(trade: Trade) -> None:
        trades.append(trade)

    async def on_candle(candle: Candle) -> None:
        candles.append(candle)

    started = time.monotonic()
    try:
        await adapter.connect()
        markets = {meta.symbol: meta for meta in await adapter.get_markets()}
        assert set(WATCHLIST_PERPS) <= set(markets)
        assert not any(symbol.endswith("-USDC-PERP") for symbol in markets)  # never an alias
        assert "HYPE/USDC" in markets and adapter.to_venue_symbol("HYPE/USDC") == "@107"

        await adapter.subscribe_book("BTC-PERP", 50, on_book)
        await adapter.subscribe_trades("BTC-PERP", on_trade)
        await adapter.subscribe_candles("BTC-PERP", Timeframe.M1, on_candle)
        await asyncio.wait_for(first_book.wait(), BOOK_WITHIN_S)  # one valid book within 15 s
        first_book_s = time.monotonic() - started
        book = books[0]
        assert 0 < len(book.bids) <= 20 and 0 < len(book.asks) <= 20
        spread_bps = (book.asks[0].price - book.bids[0].price) / book.bids[0].price * 10_000
        assert Decimal(0) < spread_bps < Decimal(50)

        bars = await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=100)
        assert len(bars) == 100
        assert [b.open_time for b in bars] == sorted({b.open_time for b in bars})
        assert [b.closed for b in bars] == [True] * 99 + [False]

        tickers = await adapter.get_tickers()
        assert tickers
        perps = [t for t in tickers if t.funding is not None]
        assert perps and all(abs(t.funding.rate) <= Decimal("0.05") for t in perps)  # type: ignore[union-attr]
        assert {t.funding.interval_hours for t in perps} == {1}  # type: ignore[union-attr]
        assert {t.funding.unit_confirmed for t in perps} == {False}  # type: ignore[union-attr]
        funding = await adapter.get_funding("BTC-PERP")

        # Watch the link for the rest of the run: it must stay connected and never be silent
        # for 5 s (pings every 2.5 s keep even a quiet market "heard").
        while time.monotonic() - started < RUN_S:
            health = adapter.health()
            assert health.connected, "the link dropped during the run"
            assert health.last_heard_at is not None
            silence = (datetime.now(UTC) - health.last_heard_at).total_seconds()
            max_silence_s = max(max_silence_s, silence)
            if health.latency_ms is not None:
                latencies.append(health.latency_ms)
            await asyncio.sleep(0.5)
        assert max_silence_s < 5.0
        assert trades, "no BTC trade in 30 s"
        assert all(t.symbol == "BTC-PERP" and t.price > 0 for t in trades)
        assert sum(1 for c in candles if c.closed) <= 1  # at most one rollover in 30 s
        elapsed = time.monotonic() - started
        budget = await adapter.get_rate_limit_budget()
        best = books[-1]
        bid, ask = (
            decimal_to_plain_str(best.bids[0].price),
            decimal_to_plain_str(best.asks[0].price),
        )
        age_ms = (best.received_at - best.ts) / timedelta(milliseconds=1)
        perp_count = sum(1 for m in markets.values() if m.market_type == MarketType.PERP)
        sorted_latency = sorted(latencies)
        print(
            "\nHYPERLIQUID LIVE "
            f"({elapsed:.0f} s): markets {len(markets)} ({perp_count} perps), "
            f"tickers {len(tickers)}\n"
            f"  first BTC book after {first_book_s:.1f} s; books {len(books)} "
            f"({len(books) / elapsed:.2f}/s), trades {len(trades)} "
            f"({len(trades) / elapsed:.1f}/s), candle updates {len(candles)}\n"
            f"  BTC best bid {bid} / ask {ask}, levels {len(best.bids)}/{len(best.asks)}, "
            f"book age at receipt {age_ms:.0f} ms\n"
            f"  ping latency ms: min {sorted_latency[0]} median "
            f"{sorted_latency[len(sorted_latency) // 2]} max {sorted_latency[-1]}; "
            f"max silence {max_silence_s:.2f} s\n"
            f"  funding BTC {decimal_to_plain_str(funding.rate)} per {funding.interval_hours}h "
            f"(unit_confirmed={funding.unit_confirmed}); 1m candles {len(bars)}, newest open "
            f"{bars[-1].open_time:%H:%M}\n"
            f"  REST budget left {budget.remaining}/{budget.limit} per {budget.window_seconds} s; "
            f"parse errors {adapter.stats.parse_errors}; resyncs {dict(adapter.stats.resyncs)}"
        )
        assert adapter.stats.parse_errors == 0
    finally:
        await adapter.close()
    assert adapter.health().connected is False
    await asyncio.sleep(0)
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("link")]
