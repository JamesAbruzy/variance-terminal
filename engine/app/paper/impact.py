"""Taker walks through the book, and the market impact they leave (Phase 4 §8.7, D-137).

Our paper sells never remove real liquidity: the venue keeps showing the same bids in every new
book. Without a memory, a stop exit's repeated IOCs would sell into the same 5 SOL at the best
bid again and again. ``ImpactMemory`` remembers, per price level, how much of the size the
books show our walks already took there (``consumed``). A walk may take ``s − consumed`` of a
level the book shows at ``s``. When a later book shows that level at ``s'``:

- **Smaller** (``s' < consumed``): ``consumed = min(consumed, s')``. Our walk took the oldest
  orders at that level (the front of its queue); if only ``s'`` of the shown size is left, at
  most ``s'`` of it can still be orders we took.
- **Larger**: nothing is given back. The new size is already part of ``s'``, so it is available
  as ``s' − consumed``. Giving the growth back as well would count it twice: a level flickering
  5 -> 3 -> 5 -> 3 would be whole again within a few books, though it never held more than 5.
- **Unchanged, however long**: nothing is given back by time while books keep showing the level.
  In a thin market that does not move, a stop exit's IOCs must not sell the same bids again
  every few seconds (the paper result would look better than live exactly there).
- **Gone** (missing from a book that covers its price): what we took there is forgotten (every
  order at that level, ours included, has left it).
- **Out of view** (beyond the depth the book shows): kept as it is. It is forgotten only
  ``memory_s`` after a book (or walk) last showed it, and that is logged: by then the price has
  moved more than the whole visible book away and back.

``walk_book`` is the walk itself: best level first, after the taker prints since the book (a
taker SELL print at ``p`` proves no bid above ``p`` was left and took its size at ``p``; a taker
BUY mirrors it on the asks), each level's price made worse by any print since the book (on a
slow book the prints show where the market really is), minus what our earlier walks already
took, stopping at the limit. Sizes are whole lots.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from app.core.money import round_computed_size_to_lot
from app.domain.enums import Side
from app.domain.models import BookLevel, OrderBook, Trade

logger = logging.getLogger(__name__)

__all__ = [
    "BookSide",
    "ImpactMemory",
    "WalkFill",
    "levels_after_prints",
    "walk_book",
    "walk_book_levels",
]

BookSide = Literal["bids", "asks"]
ZERO = Decimal("0")


@dataclass
class _Taken:
    consumed: Decimal  # what our walks took at this level, still subtracted from what books show
    size_seen: Decimal  # the level's size in the last book that showed it (or at the walk)
    last_seen: datetime  # the last walk here, or the last book whose range covered this price


class ImpactMemory:
    """What our taker walks took from one market's book (in memory only; it starts empty
    after a restart). ``copy()`` gives an independent copy: the paper venue changes a copy and
    keeps it only when its step committed.

    ``memory_s``: how long a remembered level that the books no longer reach (beyond their
    depth) is kept. A level the books keep showing is never given back by time."""

    def __init__(self, memory_s: float = 10.0) -> None:
        if not memory_s > 0:
            raise ValueError("memory_s must be positive")
        self.memory_s = memory_s
        self._levels: dict[tuple[BookSide, Decimal], _Taken] = {}

    def copy(self) -> ImpactMemory:
        clone = ImpactMemory(self.memory_s)
        clone._levels = {
            key: _Taken(t.consumed, t.size_seen, t.last_seen) for key, t in self._levels.items()
        }
        return clone

    def __len__(self) -> int:
        return len(self._levels)

    def consumed(self, book_side: BookSide, price: Decimal, now: datetime) -> Decimal:
        """How much of the level at ``price`` our walks still count as taken. (``now`` is part
        of the contract's signature; nothing expires here: see ``on_book``.)"""
        taken = self._levels.get((book_side, price))
        return taken.consumed if taken is not None else ZERO

    def record(
        self,
        book_side: BookSide,
        price: Decimal,
        qty: Decimal,
        level_size: Decimal,
        now: datetime,
    ) -> None:
        """A walk just took ``qty`` at the level ``price`` (which the book showed at
        ``level_size``)."""
        key = (book_side, price)
        taken = self._levels.get(key)
        if taken is None:
            self._levels[key] = _Taken(consumed=qty, size_seen=level_size, last_seen=now)
        else:
            taken.consumed += qty
            taken.size_seen = level_size
            taken.last_seen = now

    def on_book(self, book: OrderBook, now: datetime) -> None:
        """A new book. For every remembered level whose price this book's side covers (bids:
        at or above its lowest bid; asks: at or below its highest ask), with ``s'`` its size
        here (0 when missing): ``consumed = min(consumed, s')``; nothing remembered is left at
        0. A level beyond the book's depth (or on an empty side) is left as it is, and
        forgotten ``memory_s`` after a book last covered it."""
        sizes: dict[tuple[BookSide, Decimal], Decimal] = {}
        for level in book.bids:
            sizes[("bids", level.price)] = level.size
        for level in book.asks:
            sizes[("asks", level.price)] = level.size
        lowest_bid = book.bids[-1].price if book.bids else None
        highest_ask = book.asks[-1].price if book.asks else None
        out_of_view = timedelta(seconds=self.memory_s)
        for key in list(self._levels):
            side, price = key
            taken = self._levels[key]
            if side == "bids":
                covered = lowest_bid is not None and price >= lowest_bid
            else:
                covered = highest_ask is not None and price <= highest_ask
            if not covered:
                if now - taken.last_seen >= out_of_view:
                    del self._levels[key]
                    logger.info(
                        "paper impact: %s %s at %s given back (%s): beyond the book's depth "
                        "for %g s",
                        book.symbol,
                        side,
                        price,
                        taken.consumed,
                        self.memory_s,
                    )
                continue
            seen = sizes.get(key, ZERO)
            taken.consumed = min(taken.consumed, seen)
            taken.size_seen = seen
            taken.last_seen = now
            if taken.consumed <= 0:
                del self._levels[key]  # the level emptied: nothing we took is left in it


@dataclass(frozen=True)
class WalkFill:
    """One level a taker walk took from: the fill (``price``, ``qty``) and the level it came
    from as the book showed it (for ``ImpactMemory.record``)."""

    price: Decimal  # the fill price: the level's price made worse by the prints since the book
    qty: Decimal
    level_price: Decimal
    level_size: Decimal  # the level's size as the BOOK showed it (before prints and impact)


def levels_after_prints(
    side: Side, levels: Sequence[BookLevel], prints_since: Sequence[Trade]
) -> list[tuple[BookLevel, Decimal]]:
    """The levels a taker walk on ``side`` can still meet, each with the size left after the
    taker prints since the book (another taker may have swept them after the book was sent).

    A SELL walks the bids, which taker SELL prints hit: with ``p`` the lowest such print, every
    bid above ``p`` was gone when it traded (it would have filled first), and the level at ``p``
    lost the size printed there. A BUY mirrors it on the asks with taker BUY prints (the
    highest). Prints on the other side change nothing here. When the book already showed a
    sweep, subtracting it again only makes the walk more pessimistic, never less."""
    selling = Side(side) == Side.SELL
    taker = Side.SELL if selling else Side.BUY
    hits = [t for t in prints_since if Side(t.side) == taker]
    if not hits:
        return [(level, level.size) for level in levels]
    edge = min(t.price for t in hits) if selling else max(t.price for t in hits)
    printed_at_edge = sum((t.size for t in hits if t.price == edge), ZERO)
    left: list[tuple[BookLevel, Decimal]] = []
    for level in levels:
        if (selling and level.price > edge) or (not selling and level.price < edge):
            continue  # swept away before the print at ``edge``
        size = level.size - printed_at_edge if level.price == edge else level.size
        if size > 0:
            left.append((level, size))
    return left


def walk_book(
    side: Side,
    limit: Decimal,
    size: Decimal,
    book: OrderBook,
    prints_since: Sequence[Trade],
    impact: ImpactMemory,
    lot: Decimal,
    now: datetime,
) -> list[tuple[Decimal, Decimal]]:
    """The fills a taker order of ``size`` on ``side`` gets, as (price, qty) per level, best
    first.

    A SELL walks the bids left after the taker SELL prints since the book
    (``levels_after_prints``); each level's price becomes min(level price, the lowest print
    price since the book) when there are prints; its size is what is left of it minus what our
    walks took there (``impact``). It stops at the first level whose price is below ``limit``,
    or when ``size`` is filled. Each qty is rounded DOWN to the lot; a level giving 0 is
    skipped. A BUY mirrors it on the asks (the highest print price, stopping above the
    limit)."""
    walked = walk_book_levels(side, limit, size, book, prints_since, impact, lot, now)
    return [(fill.price, fill.qty) for fill in walked]


def walk_book_levels(
    side: Side,
    limit: Decimal,
    size: Decimal,
    book: OrderBook,
    prints_since: Sequence[Trade],
    impact: ImpactMemory,
    lot: Decimal,
    now: datetime,
) -> list[WalkFill]:
    """``walk_book`` with the level each fill came from, so the caller can record the impact
    (``impact.record(side, fill.level_price, fill.qty, fill.level_size, now)``)."""
    selling = Side(side) == Side.SELL
    book_side: BookSide = "bids" if selling else "asks"
    levels = levels_after_prints(side, book.bids if selling else book.asks, prints_since)
    prices = [t.price for t in prints_since]
    worst_print = (min(prices) if selling else max(prices)) if prices else None
    left = size
    fills: list[WalkFill] = []
    for level, size_left in levels:
        if left <= 0:
            break
        price = level.price
        if worst_print is not None:
            price = min(price, worst_print) if selling else max(price, worst_print)
        if (selling and price < limit) or (not selling and price > limit):
            break
        available = max(ZERO, size_left - impact.consumed(book_side, level.price, now))
        qty = min(left, available)
        if qty <= 0:
            continue
        qty = round_computed_size_to_lot(qty, lot)
        if qty <= 0:
            continue
        fills.append(WalkFill(price, qty, level.price, level.size))
        left -= qty
    return fills
