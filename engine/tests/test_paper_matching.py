"""The paper venue's queue model and print matching, pure (Phase 4 contract §8.6, D-106).

Every rule of ``app.paper.matching``, with hand-computed Decimal expectations: the opposite-side
estimate, visible size, starting and updating the queue, print eligibility, through and
at-price prints, a print already reflected in a book, one print shared across orders, the
high-water mark, and the touch comparison.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.enums import Side, VenueId
from app.domain.models import BookLevel, OrderBook, Trade
from app.paper.matching import (
    MatchResult,
    RestingOrder,
    best_opposite_estimate,
    match_trade,
    print_is_new,
    start_queue,
    update_queue,
    visible_size,
)

T0 = datetime(2026, 10, 11, 12, 0, 0, tzinfo=UTC)
LOT = Decimal("0.001")
MARGIN = timedelta(milliseconds=100)
D = Decimal


def ms(value: int) -> timedelta:
    return timedelta(milliseconds=value)


def book(
    bids: list[tuple[str, str]],
    asks: list[tuple[str, str]],
    *,
    received_at: datetime = T0,
    ts: datetime | None = None,
) -> OrderBook:
    return OrderBook(
        venue=VenueId.LIGHTER,
        symbol="SOL-PERP",
        bids=tuple(BookLevel(price=D(p), size=D(s)) for p, s in bids),
        asks=tuple(BookLevel(price=D(p), size=D(s)) for p, s in asks),
        ts=ts or received_at,
        received_at=received_at,
    )


def trade(price: str, size: str, side: Side, ts: datetime, trade_id: str | None = "1") -> Trade:
    return Trade(
        venue=VenueId.LIGHTER,
        symbol="SOL-PERP",
        trade_id=trade_id,
        price=D(price),
        size=D(size),
        side=side,
        ts=ts,
    )


def resting(
    key: str,
    side: Side,
    price: str,
    remaining: str = "1",
    *,
    queue: str | None = "0",
    book_ts: datetime | None = None,
    live_at: datetime = T0,
    wait_fresh: bool = False,
) -> RestingOrder:
    return RestingOrder(
        key=key,
        side=side,
        price=D(price),
        remaining=D(remaining),
        queue_ahead=D(queue) if queue is not None else None,
        queue_book_ts=book_ts,
        queue_wait_fresh=wait_fresh,
        live_at=live_at,
    )


BOOK = book(
    [("100.000", "5"), ("99.990", "2"), ("99.950", "1")], [("100.010", "4"), ("100.050", "3")]
)


# --------------------------------------------------------------------------- estimates


def test_best_opposite_estimate_uses_the_book_and_the_prints_since() -> None:
    assert best_opposite_estimate(Side.BUY, BOOK, []) == D("100.010")
    assert best_opposite_estimate(Side.SELL, BOOK, []) == D("100.000")
    buys = [trade("100.005", "1", Side.BUY, T0), trade("100.020", "1", Side.BUY, T0)]
    sells = [trade("100.002", "1", Side.SELL, T0)]
    # A taker buy at 100.005 proves an ask there; sells say nothing about the asks.
    assert best_opposite_estimate(Side.BUY, BOOK, buys + sells) == D("100.005")
    # A taker sell at 100.002 proves a bid there, above the book's best bid.
    assert best_opposite_estimate(Side.SELL, BOOK, buys + sells) == D("100.002")
    empty = book([], [])
    assert best_opposite_estimate(Side.BUY, empty, []) is None
    assert best_opposite_estimate(Side.BUY, empty, buys) == D("100.005")
    assert best_opposite_estimate(Side.SELL, empty, sells) == D("100.002")


# --------------------------------------------------------------------------- visible size


@pytest.mark.parametrize(
    ("side", "price", "depth_cap", "expected"),
    [
        (Side.BUY, "99.990", 50, "2"),  # a level at exactly our price
        (Side.BUY, "100.005", 50, "0"),  # inside the spread
        (Side.BUY, "99.970", 50, "0"),  # no level, within the visible range
        (Side.BUY, "99.000", 3, None),  # beyond a side that holds depth_cap levels: unknown
        (Side.BUY, "99.000", 50, "0"),  # beyond a complete (short) side
        (Side.SELL, "100.050", 50, "3"),
        (Side.SELL, "100.005", 50, "0"),  # inside the spread
        (Side.SELL, "100.030", 50, "0"),
        (Side.SELL, "101.000", 2, None),
        (Side.SELL, "101.000", 50, "0"),
    ],
)
def test_visible_size(side: Side, price: str, depth_cap: int, expected: str | None) -> None:
    result = visible_size(side, D(price), BOOK, depth_cap)
    assert result == (D(expected) if expected is not None else None)


def test_visible_size_on_an_empty_side_is_zero() -> None:
    assert visible_size(Side.BUY, D("99"), book([], [("100", "1")]), 50) == D("0")
    assert visible_size(Side.SELL, D("101"), book([("99", "1")], []), 50) == D("0")


# --------------------------------------------------------------------------- queue


def test_the_queue_starts_from_a_fresh_book_only() -> None:
    order = resting("a", Side.BUY, "99.990", queue=None, live_at=T0 + ms(500))
    fresh = start_queue(order, book([("99.990", "2")], [], received_at=T0), 50, fresh_book_s=1.0)
    assert (fresh.queue_ahead, fresh.queue_book_ts, fresh.queue_wait_fresh) == (D("2"), T0, False)
    stale = book([("99.990", "2")], [], received_at=T0 - ms(600))
    waiting = start_queue(order, stale, 50, fresh_book_s=1.0)
    assert (waiting.queue_ahead, waiting.queue_book_ts, waiting.queue_wait_fresh) == (
        None,
        None,
        True,
    )
    none = start_queue(order, None, 50, fresh_book_s=1.0)
    assert none.queue_wait_fresh and none.queue_ahead is None


def test_the_first_fresh_book_assigns_then_later_books_lower() -> None:
    order = resting("a", Side.BUY, "99.990", queue=None, live_at=T0, wait_fresh=True)
    older = update_queue(order, book([("99.990", "1")], [], received_at=T0 - ms(1)), 50)
    assert older == order  # still waiting for a book received after live_at
    first = update_queue(order, book([("99.990", "7")], [], received_at=T0 + ms(10)), 50)
    # ASSIGNED (7), not a minimum with anything older.
    assert (first.queue_ahead, first.queue_wait_fresh) == (D("7"), False)
    grew = update_queue(first, book([("99.990", "9")], [], received_at=T0 + ms(20)), 50)
    assert grew.queue_ahead == D("7")  # size joining behind us does not count
    shrank = update_queue(grew, book([("99.990", "3")], [], received_at=T0 + ms(30)), 50)
    assert shrank.queue_ahead == D("3")  # we assume the size left from in front of us
    gone = update_queue(shrank, book([("100.000", "1")], [], received_at=T0 + ms(40)), 50)
    assert gone.queue_ahead == D("0")  # inside the visible range with no level: 0
    assert gone.queue_book_ts == T0 + ms(40)


def test_an_unknown_queue_becomes_known_from_a_later_book() -> None:
    order = resting("a", Side.BUY, "99.000", queue=None, live_at=T0)
    truncated = book([("100", "1"), ("99.5", "1")], [], received_at=T0 + ms(5))
    assert update_queue(order, truncated, 2).queue_ahead is None  # still unknown
    deeper = book([("100", "1"), ("99.5", "1"), ("99", "4")], [], received_at=T0 + ms(6))
    assert update_queue(order, deeper, 3).queue_ahead == D("4")


# --------------------------------------------------------------------------- matching


def test_a_print_through_our_price_fills_first_whatever_the_queue() -> None:
    order = resting("a", Side.BUY, "99.990", "1", queue="50", book_ts=T0)
    result = match_trade(
        trade("99.980", "0.4", Side.SELL, T0 + ms(200)),
        T0 + ms(200),
        [order],
        LOT,
        print_margin=MARGIN,
    )
    assert result == [MatchResult("a", D("0.400"), D("0"))]


def test_a_print_at_our_price_consumes_the_queue_first() -> None:
    order = resting("a", Side.BUY, "99.990", "1", queue="2", book_ts=T0)
    t = T0 + ms(200)
    first = match_trade(trade("99.990", "1.5", Side.SELL, t), t, [order], LOT, print_margin=MARGIN)
    assert first == [MatchResult("a", D("0"), D("0.5"))]
    after = resting("a", Side.BUY, "99.990", "1", queue="0.5", book_ts=T0)
    second = match_trade(
        trade("99.990", "1", Side.SELL, t + ms(1)), t, [after], LOT, print_margin=MARGIN
    )
    assert second == [MatchResult("a", D("0.500"), D("0"))]


def test_an_unknown_queue_never_fills_at_our_price() -> None:
    order = resting("a", Side.BUY, "99.990", "1", queue=None)
    t = T0 + ms(200)
    assert match_trade(
        trade("99.990", "100", Side.SELL, t), t, [order], LOT, print_margin=MARGIN
    ) == [MatchResult("a", D("0"), None)]
    # ...but a print THROUGH our price still fills.
    assert match_trade(
        trade("99.980", "1", Side.SELL, t), t, [order], LOT, print_margin=MARGIN
    ) == [MatchResult("a", D("1.000"), D("0"))]


def test_a_print_already_in_the_book_neither_reduces_the_queue_nor_fills() -> None:
    order = resting("a", Side.BUY, "99.990", "1", queue="0", book_ts=T0 + ms(300))
    t = T0 + ms(300)
    result = match_trade(
        trade("99.990", "5", Side.SELL, t), t + ms(5), [order], LOT, print_margin=MARGIN
    )
    assert result == [MatchResult("a", D("0"), D("0"))]


def test_print_eligibility_received_after_live_and_the_margin() -> None:
    live = T0 + ms(1000)
    order = resting("a", Side.BUY, "99.990", "1", queue="0", live_at=live)
    through = "99.000"
    # Received at live_at exactly: not after it.
    assert (
        match_trade(
            trade(through, "1", Side.SELL, live + ms(500)), live, [order], LOT, print_margin=MARGIN
        )
        == []
    )
    # Venue time inside the 100 ms margin.
    assert (
        match_trade(
            trade(through, "1", Side.SELL, live + ms(99)),
            live + ms(200),
            [order],
            LOT,
            print_margin=MARGIN,
        )
        == []
    )
    # Both rules met.
    assert match_trade(
        trade(through, "1", Side.SELL, live + ms(100)),
        live + ms(200),
        [order],
        LOT,
        print_margin=MARGIN,
    ) == [MatchResult("a", D("1.000"), D("0"))]


def test_only_the_side_the_taker_hit_takes_part() -> None:
    bid = resting("bid", Side.BUY, "99.990", "1")
    ask = resting("ask", Side.SELL, "100.020", "1")
    t = T0 + ms(200)
    sold = match_trade(trade("99.000", "5", Side.SELL, t), t, [bid, ask], LOT, print_margin=MARGIN)
    assert [r.key for r in sold] == ["bid"]
    bought = match_trade(
        trade("101.000", "5", Side.BUY, t), t, [bid, ask], LOT, print_margin=MARGIN
    )
    assert [r.key for r in bought] == ["ask"]
    # A taker buy below our ask does not reach it.
    assert match_trade(trade("100.010", "5", Side.BUY, t), t, [ask], LOT, print_margin=MARGIN) == []


def test_one_print_is_shared_best_price_then_time_then_key() -> None:
    t = T0 + ms(500)
    orders = [
        resting("c", Side.BUY, "99.980", "1", live_at=T0),
        resting("b", Side.BUY, "99.990", "1", live_at=T0 + ms(10)),
        resting("a", Side.BUY, "99.990", "1", live_at=T0 + ms(10)),
        resting("z", Side.BUY, "99.990", "1", live_at=T0),
    ]
    result = match_trade(trade("99.970", "2.5", Side.SELL, t), t, orders, LOT, print_margin=MARGIN)
    assert [(r.key, r.fill_qty) for r in result] == [
        ("z", D("1.000")),  # best price, earliest live
        ("a", D("1.000")),  # same price and time: by key
        ("b", D("0.500")),
    ]
    assert sum(r.fill_qty for r in result) == D("2.5")  # never more than the print traded


def test_fills_are_rounded_down_to_the_lot() -> None:
    order = resting("a", Side.BUY, "99.990", "1")
    t = T0 + ms(200)
    result = match_trade(
        trade("99.000", "0.0019", Side.SELL, t), t, [order], LOT, print_margin=MARGIN
    )
    assert result == [MatchResult("a", D("0.001"), D("0"))]


def test_touch_mode_fills_at_our_price_regardless_of_the_queue() -> None:
    order = resting("a", Side.BUY, "99.990", "1", queue="50", book_ts=T0)
    t = T0 + ms(200)
    queue = match_trade(trade("99.990", "1", Side.SELL, t), t, [order], LOT, print_margin=MARGIN)
    touch = match_trade(
        trade("99.990", "1", Side.SELL, t), t, [order], LOT, print_margin=MARGIN, mode="touch"
    )
    assert queue[0].fill_qty == D("0")
    assert touch[0].fill_qty == D("1.000")


# --------------------------------------------------------------------------- the per-print rules


def test_print_is_new_started_at_and_the_high_water_mark() -> None:
    started = T0
    hwm = T0 + ms(500)
    assert not print_is_new(
        trade("1", "1", Side.BUY, T0 - ms(1)), started_at=started, hwm_ts=None, hwm_trade_ids=()
    )
    assert print_is_new(
        trade("1", "1", Side.BUY, T0), started_at=started, hwm_ts=None, hwm_trade_ids=()
    )
    assert not print_is_new(
        trade("1", "1", Side.BUY, hwm - ms(1)), started_at=started, hwm_ts=hwm, hwm_trade_ids=("9",)
    )
    assert print_is_new(
        trade("1", "1", Side.BUY, hwm + ms(1)), started_at=started, hwm_ts=hwm, hwm_trade_ids=("9",)
    )
    # At exactly the mark: only a trade id not matched there yet.
    assert not print_is_new(
        trade("1", "1", Side.BUY, hwm, "9"), started_at=started, hwm_ts=hwm, hwm_trade_ids=("9",)
    )
    assert print_is_new(
        trade("1", "1", Side.BUY, hwm, "10"), started_at=started, hwm_ts=hwm, hwm_trade_ids=("9",)
    )
    assert not print_is_new(
        trade("1", "1", Side.BUY, hwm, None), started_at=started, hwm_ts=hwm, hwm_trade_ids=()
    )
