"""The paper venue's book view, queue model and print matching (Phase 4 contract §8.6, D-106).

Pure functions, no I/O. The rules, resolved against the operator wherever they are unsure:

**Fills only come from prints (public trades), never from the book.** A resting paper order
fills when a print trades THROUGH its price (we would have been hit first, at our price) or AT
its price once the queue ahead of it is used up. One print's size is shared across all of our
orders, so one print never fills more than it traded. Fills are at our limit price, as maker.

**The queue ahead of us** at our price:

- *Visible size* (``visible_size``): the size the book shows at exactly our price; 0 inside the
  spread or at an empty price inside the visible book; UNKNOWN (None) beyond the last level of a
  side that may be truncated (it holds ``depth_cap`` levels). The real book never contains our
  paper order, so the visible size is everything ahead of us at worst.
- *Start* (``start_queue``, at activation): the visible size, but only when the latest book is
  at most ``fresh_book_s`` older than the moment the order went live. Otherwise (typical on
  Hyperliquid, whose book arrives every 5 s) the queue is unknown and waits for the first book
  received after that moment.
- *Update* (``update_queue``, on every book): the first fresh book ASSIGNS the visible size;
  later books lower it to the visible size (a minimum: a level that shrank lost size in front
  of us or behind us, and we assume in front).

**A print already reflected in a book is never counted twice.** Venues send book updates and
trades on separate channels; when the book update arrives first, the level already shrank by
the traded size. So a print with ``trade.ts <= queue_book_ts`` neither reduces the queue nor
fills at our price. (A print THROUGH our price still fills.)

**Print eligibility** (per order): received after the order went live, and its venue time at
least ``print_margin`` (100 ms) after that moment, against clock skew, in the pessimistic
direction. The per-print rules (newer than the broker's start and the market's high-water mark
of matched prints) are checked by the caller (``print_is_new``).

``match_mode="touch"`` (fill on any touch of our price) exists only for the honesty test that
proves the queue rules are active (§13 item 8); the venue always runs "queue".
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from app.core.money import round_computed_size_to_lot
from app.domain.enums import Side
from app.domain.models import BookLevel, OrderBook, Trade

__all__ = [
    "MatchResult",
    "RestingOrder",
    "best_opposite_estimate",
    "match_trade",
    "print_is_new",
    "start_queue",
    "update_queue",
    "visible_size",
]

ZERO = Decimal("0")


def best_opposite_estimate(
    side: Side, book: OrderBook, prints_since: Sequence[Trade]
) -> Decimal | None:
    """Our best estimate of the opposite side's best price for an order on ``side``.

    For a BUY: the lower of the book's best ask and every taker-BUY print since the book (a
    taker buy at x proves an ask existed at x). For a SELL: the higher of the best bid and every
    taker-SELL print since the book. None when the book has no such side and there is no such
    print. On a slow book (Hyperliquid, about every 5 s) the prints keep a stale book from
    approving a post-only order that would cross."""
    if Side(side) == Side.BUY:
        candidates = [t.price for t in prints_since if t.side == Side.BUY]
        if book.asks:
            candidates.append(book.asks[0].price)
        return min(candidates) if candidates else None
    candidates = [t.price for t in prints_since if t.side == Side.SELL]
    if book.bids:
        candidates.append(book.bids[0].price)
    return max(candidates) if candidates else None


@dataclass(frozen=True)
class RestingOrder:
    """A live (resting) paper order as the matcher sees it."""

    key: str  # unique across the venue's accounts (deterministic tiebreak)
    side: Side
    price: Decimal
    remaining: Decimal
    queue_ahead: Decimal | None  # None = unknown (beyond the visible book, or no fresh book yet)
    queue_book_ts: datetime | None  # venue ts of the last book applied to the queue
    queue_wait_fresh: bool  # waiting for the first book received after live_at
    live_at: datetime


@dataclass(frozen=True)
class MatchResult:
    key: str
    fill_qty: Decimal  # rounded down to the lot; 0 = no fill
    queue_ahead: Decimal | None  # the order's queue after this print


def visible_size(side: Side, price: Decimal, book: OrderBook, depth_cap: int) -> Decimal | None:
    """The size shown at exactly ``price`` on our side of the book (BUY: bids; SELL: asks).

    - a level at exactly ``price``: its size;
    - inside the spread (better than our side's best) or our side empty: 0;
    - no level at ``price`` but within the visible range: 0;
    - beyond the last visible level of a side holding ``depth_cap`` levels (it may be
      truncated): None, unknown;
    - beyond the last level of a shorter (complete) side: 0.
    """
    levels: tuple[BookLevel, ...] = book.bids if Side(side) == Side.BUY else book.asks
    if not levels:
        return ZERO
    for level in levels:
        if level.price == price:
            return level.size
    if Side(side) == Side.BUY:
        better_than_best = price > levels[0].price
        beyond_last = price < levels[-1].price
    else:
        better_than_best = price < levels[0].price
        beyond_last = price > levels[-1].price
    if better_than_best or not beyond_last:
        return ZERO
    return None if len(levels) >= depth_cap else ZERO


def start_queue(
    order: RestingOrder, book: OrderBook | None, depth_cap: int, *, fresh_book_s: float
) -> RestingOrder:
    """The queue when the order goes live: the visible size from a book at most
    ``fresh_book_s`` older than ``live_at``; otherwise unknown until the first book received
    after ``live_at`` (``queue_wait_fresh``)."""
    fresh_after = order.live_at - timedelta(seconds=fresh_book_s)
    if book is not None and book.received_at >= fresh_after:
        return _with_queue(
            order,
            queue=visible_size(order.side, order.price, book, depth_cap),
            book_ts=book.ts,
            wait_fresh=False,
        )
    return _with_queue(order, queue=None, book_ts=None, wait_fresh=True)


def update_queue(order: RestingOrder, book: OrderBook, depth_cap: int) -> RestingOrder:
    """Apply one new book to a resting order's queue (see the module docstring)."""
    if order.queue_wait_fresh:
        if book.received_at < order.live_at:
            return order  # still an older book: keep waiting
        # The first book after we went live: ASSIGN its visible size (never a minimum of an
        # older, possibly smaller, number).
        return _with_queue(
            order,
            queue=visible_size(order.side, order.price, book, depth_cap),
            book_ts=book.ts,
            wait_fresh=False,
        )
    visible = visible_size(order.side, order.price, book, depth_cap)
    queue = order.queue_ahead
    if visible is not None:
        queue = visible if queue is None else min(queue, visible)
    return _with_queue(order, queue=queue, book_ts=book.ts, wait_fresh=False)


def _with_queue(
    order: RestingOrder, *, queue: Decimal | None, book_ts: datetime | None, wait_fresh: bool
) -> RestingOrder:
    return RestingOrder(
        key=order.key,
        side=order.side,
        price=order.price,
        remaining=order.remaining,
        queue_ahead=queue,
        queue_book_ts=book_ts,
        queue_wait_fresh=wait_fresh,
        live_at=order.live_at,
    )


def print_is_new(
    trade: Trade,
    *,
    started_at: datetime,
    hwm_ts: datetime | None,
    hwm_trade_ids: Iterable[str],
) -> bool:
    """The per-print rules: the print happened at or after the broker's start, and is newer
    than the market's high-water mark of matched prints. A print at exactly ``hwm_ts`` counts
    only with a trade id not already matched there; without a trade id it never does. Together
    these keep the trades venues replay on every subscribe from filling twice."""
    if trade.ts < started_at:
        return False
    if hwm_ts is None or trade.ts > hwm_ts:
        return True
    if trade.ts < hwm_ts:
        return False
    return trade.trade_id is not None and trade.trade_id not in set(hwm_trade_ids)


def _eligible(order: RestingOrder, trade: Trade, received_at: datetime, margin: timedelta) -> bool:
    return received_at > order.live_at and trade.ts >= order.live_at + margin


def match_trade(
    trade: Trade,
    received_at: datetime,
    resting: Sequence[RestingOrder],
    lot: Decimal,
    *,
    print_margin: timedelta,
    mode: Literal["queue", "touch"] = "queue",
) -> list[MatchResult]:
    """Match one print against our resting orders (of every account of the venue).

    Only the side the print's taker hit takes part (a taker SELL hits our BUYs, a taker BUY our
    SELLs). Eligible orders are visited best price first, then ``live_at``, then ``key``; one
    print's size is shared among them. Returns one result per order visited (a queue update
    with or without a fill), in that order."""
    hit = Side.BUY if trade.side == Side.SELL else Side.SELL
    candidates = [
        o for o in resting if o.side == hit and _eligible(o, trade, received_at, print_margin)
    ]
    if hit == Side.BUY:
        candidates.sort(key=lambda o: (-o.price, o.live_at, o.key))
    else:
        candidates.sort(key=lambda o: (o.price, o.live_at, o.key))
    avail = trade.size
    results: list[MatchResult] = []
    for o in candidates:
        if avail <= 0:
            break
        # The print happened at trade.price: orders worse than that were not reached.
        if (hit == Side.BUY and o.price < trade.price) or (
            hit == Side.SELL and o.price > trade.price
        ):
            break
        through = trade.price < o.price if hit == Side.BUY else trade.price > o.price
        new_queue: Decimal | None
        if through:
            # The print traded beyond our price: we would have been hit first, at our price.
            q = min(o.remaining, avail)
            new_queue = ZERO
        elif mode == "touch":  # test-only comparison
            q = min(o.remaining, avail)
            new_queue = ZERO
        elif o.queue_ahead is None or (o.queue_book_ts is not None and trade.ts <= o.queue_book_ts):
            # Unknown queue, or this print is already reflected in the book the queue saw.
            q = ZERO
            new_queue = o.queue_ahead
        else:
            ahead = min(o.queue_ahead, avail)
            avail -= ahead
            new_queue = o.queue_ahead - ahead
            q = min(o.remaining, avail)
        q = round_computed_size_to_lot(q, lot) if q > 0 else ZERO
        if q > 0:
            avail -= q
        results.append(MatchResult(key=o.key, fill_qty=q, queue_ahead=new_queue))
    return results
