"""Paper honesty (Phase 4 contract §13 item 8): on every RECORDED tape, the same orders fill
strictly less under the queue model than under "touch" (fill on any print at our price).

If the two were equal, the queue rules (queue ahead at our price, prints already in the book,
the print margin) would not be doing anything on real data, and paper would be as optimistic
as filling on touch. The counts are printed (run with ``-s``) for the phase report.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Literal

import pytest
from paper_fakes import FIXTURES_REPLAY, MarketSpec, PaperHarness

from app.core.money import round_computed_size_to_lot
from app.domain.enums import Side
from app.paper.config import PaperConfig
from app.paper.replay import load_replay

RECORDED = sorted(FIXTURES_REPLAY.glob("recorded_*.jsonl"))
PLACE_EVERY = timedelta(seconds=10)
CANCEL_AFTER = timedelta(seconds=5)


def _size_for(
    meta_min_notional: Decimal, price: Decimal, lot: Decimal, min_size: Decimal
) -> Decimal:
    """A size worth at least twice the minimum order value, in whole lots."""
    wanted = (meta_min_notional * 2 / price).quantize(lot, rounding=ROUND_CEILING)
    return max(round_computed_size_to_lot(wanted + lot, lot), min_size)


async def run_tape(path: Path, mode: Literal["queue", "touch"]) -> tuple[Decimal, int, int]:
    """Play a recorded tape, resting a bid at the best bid and an ask at the best ask every
    10 s of the tape, each cancelled 5 s later; returns (filled quantity, fills, orders).

    Why cancel: left to rest, every order is eventually filled by a print THROUGH its price
    in both models, and the totals would hide the difference. A short life measures what the
    queue model is about: fills at our price before the market moves on."""
    header, events = load_replay(path)
    harness = await PaperHarness.create(
        MarketSpec.from_meta(header.meta),
        config=PaperConfig(match_mode=mode),
        start=events[0].t,
    )
    meta = header.meta
    adapter = harness.adapter()
    placed: list[tuple[datetime, str]] = []  # (time, client id) still to cancel
    count = 0
    try:
        last_placed = None
        for event in events:
            await harness.feed(event)
            while placed and event.t - placed[0][0] >= CANCEL_AFTER:
                _when, client_id = placed.pop(0)
                cancel = adapter.cancel_order(header.symbol, client_id=client_id)
                task = asyncio.get_running_loop().create_task(cancel)
                task.add_done_callback(lambda done: done.exception())  # closed already: fine
            book = event.book
            if event.kind != "book" or book is None or not book.bids or not book.asks:
                continue
            if last_placed is not None and event.t - last_placed < PLACE_EVERY:
                continue
            last_placed = event.t
            for side, price in ((Side.BUY, book.bids[0].price), (Side.SELL, book.asks[0].price)):
                size = _size_for(meta.min_notional, price, meta.lot_size, meta.min_size)
                request = harness.request(side=side, price=str(price), size=str(size))
                harness.start_place(request)
                placed.append((event.t, request.client_id))
                count += 1
            await harness.settle()
        await harness.advance(2)
        fills = harness.fills()
        return sum((f.size for f in fills), Decimal(0)), len(fills), count
    finally:
        await harness.close()


@pytest.mark.parametrize("path", RECORDED, ids=[p.stem for p in RECORDED])
async def test_the_queue_model_fills_strictly_less_than_touch(path: Path) -> None:
    queue_qty, queue_fills, placed = await run_tape(path, "queue")
    touch_qty, touch_fills, _placed = await run_tape(path, "touch")
    print(
        f"\nHONESTY {path.stem}: {placed} orders; queue {queue_fills} fills / {queue_qty} filled; "
        f"touch {touch_fills} fills / {touch_qty} filled"
    )
    assert touch_qty > 0, "the tape never touched our prices: the comparison says nothing"
    assert queue_qty < touch_qty


def test_there_are_three_recorded_tapes() -> None:
    names = {p.name for p in RECORDED}
    assert names == {
        "recorded_binance_sol_perp.jsonl",
        "recorded_hyperliquid_btc_perp.jsonl",
        "recorded_lighter_sol_perp.jsonl",
    }
