"""Record a venue's public books and trades into a replay tape (Phase 4 contract §8.17).

    .venv\\Scripts\\python -m app.cli paper-record --venue lighter --symbol SOL-PERP \\
        --seconds 120 --out tests\\fixtures\\replay\\recorded_lighter_sol_perp.jsonl

Public endpoints only: no keys, no database. It builds the venue's read-only adapter through
the factory, connects, subscribes the book (depth 50) and the trades of one market, polls the
venue's tickers now and then (for marks and funding), and writes the header and every event
with its LOCAL receive time (``t``). It closes everything before returning, and counts as a
success only when at least one book and one trade were written.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.core.clock import Clock, utc_now
from app.domain.enums import VenueId
from app.domain.models import OrderBook, Trade
from app.domain.symbols import normalize_symbol
from app.paper.replay import FORMAT, ReplayEvent, ReplayHeader, dump_event, dump_header
from app.venues.base import VenueAdapter
from app.venues.errors import UnknownSymbolError
from app.venues.registry import get_venue

__all__ = ["RecordSummary", "record_tape"]

BOOK_DEPTH = 50
TICKER_EVERY_S = 15.0


@dataclass(frozen=True)
class RecordSummary:
    venue: VenueId
    symbol: str
    books: int
    trades: int
    tickers: int
    seconds: float
    path: Path
    first_t: datetime | None
    last_t: datetime | None

    @property
    def ok(self) -> bool:
        return self.books > 0 and self.trades > 0

    def line(self) -> str:
        name = get_venue(self.venue).name
        return (
            f"{name} {self.symbol}: {self.books} books, {self.trades} trades, "
            f"{self.tickers} tickers in {self.seconds:g} s -> {self.path}"
        )


async def record_tape(
    adapter: VenueAdapter,
    symbol: str,
    *,
    seconds: float,
    out: Path,
    clock: Clock = utc_now,
    ticker_every_s: float = TICKER_EVERY_S,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> RecordSummary:
    """Record ``seconds`` of ``symbol`` from ``adapter`` into ``out`` (see the module
    docstring). Raises UnknownSymbolError when the venue does not list the market; the adapter
    is closed in every case."""
    canonical = normalize_symbol(symbol)
    events: list[ReplayEvent] = []
    counts = {"book": 0, "trade": 0, "ticker": 0}
    started = clock()
    venue = adapter.venue_id
    try:
        await adapter.connect()
        markets = await adapter.get_markets()
        meta = next((m for m in markets if m.symbol == canonical), None)
        if meta is None:
            raise UnknownSymbolError(venue, canonical)

        async def on_book(book: OrderBook) -> None:
            t = clock()
            events.append(
                ReplayEvent(
                    t=t,
                    kind="book",
                    book=book.evolve(received_at=t),
                    venue=venue,
                    symbol=canonical,
                )
            )
            counts["book"] += 1

        async def on_trade(trade: Trade) -> None:
            events.append(
                ReplayEvent(t=clock(), kind="trade", trade=trade, venue=venue, symbol=canonical)
            )
            counts["trade"] += 1

        await adapter.subscribe_book(canonical, BOOK_DEPTH, on_book)
        await adapter.subscribe_trades(canonical, on_trade)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        next_ticker = loop.time()
        while loop.time() < deadline:
            if loop.time() >= next_ticker:
                next_ticker = loop.time() + ticker_every_s
                with contextlib.suppress(Exception):  # a missed ticker is not fatal
                    tickers = await adapter.get_tickers()
                    for ticker in tickers:
                        if ticker.symbol == canonical:
                            events.append(
                                ReplayEvent(
                                    t=clock(),
                                    kind="ticker",
                                    ticker=ticker,
                                    venue=venue,
                                    symbol=canonical,
                                )
                            )
                            counts["ticker"] += 1
            await sleep(min(0.5, max(0.0, deadline - loop.time())))
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(adapter.close(), 5.0)
    header = ReplayHeader(
        format=FORMAT,
        venue=venue,
        symbol=canonical,
        meta=meta,
        source="recorded",
        description=(
            f"{get_venue(venue).name} {canonical}: {seconds:g} s of public books "
            f"(depth {BOOK_DEPTH}) and trades, recorded by paper-record"
        ),
        recorded_at=started,
    )
    # Receive times come from one clock in arrival order; sort stably anyway, so a tape is
    # always valid (t never goes backwards).
    events.sort(key=lambda event: event.t)
    lines = [dump_header(header), *(dump_event(event) for event in events)]
    await asyncio.to_thread(_write, out, ("\n".join(lines) + "\n").encode("utf-8"))
    return RecordSummary(
        venue=venue,
        symbol=canonical,
        books=counts["book"],
        trades=counts["trade"],
        tickers=counts["ticker"],
        seconds=seconds,
        path=out,
        first_t=events[0].t if events else None,
        last_t=events[-1].t if events else None,
    )


def _write(path: Path, data: bytes) -> None:
    """Write the tape (in a thread: file I/O never blocks the event loop)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
