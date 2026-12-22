"""L2Book (a local order book) and ResyncGuard (resync pacing)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import Side, VenueId
from app.venues.common.book import L2Book, ResyncGuard
from app.venues.errors import BookOutOfSync, VenueDataError

TS = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
D = Decimal


def _build(book: L2Book, depth: int = 50, seq: int | None = 7):
    return book.build(
        venue=VenueId.LIGHTER, symbol="SOL-PERP", depth=depth, ts=TS, received_at=TS, seq=seq
    )


def test_set_delete_and_top() -> None:
    book = L2Book()
    book.replace(
        bids=[(D("109.65"), D("12.4")), (D("109.64"), D("3.02")), (D("109.60"), D("1"))],
        asks=[(D("109.66"), D("8.1")), (D("109.70"), D("2"))],
    )
    assert book.top(Side.BUY, 2) == [(D("109.65"), D("12.4")), (D("109.64"), D("3.02"))]
    assert book.top(Side.SELL, 5) == [(D("109.66"), D("8.1")), (D("109.70"), D("2"))]
    book.set_level(Side.BUY, D("109.65"), D("0"))  # size 0 deletes
    book.set_level(Side.BUY, D("100"), D("0"))  # deleting a level we do not have is normal
    book.set_level(Side.SELL, D("109.67"), D("1"))
    assert book.top(Side.BUY, 1) == [(D("109.64"), D("3.02"))]
    assert book.top(Side.SELL, 2) == [(D("109.66"), D("8.1")), (D("109.67"), D("1"))]
    assert book.top(Side.SELL, 0) == []
    assert len(book) == 5


def test_prices_are_keys_by_value() -> None:
    book = L2Book()
    book.set_level(Side.BUY, D("109.66"), D("1"))
    book.set_level(Side.BUY, D("109.660"), D("2"))  # the same level, a new size
    assert book.top(Side.BUY, 5) == [(D("109.66"), D("2"))]
    book.set_level(Side.BUY, D("109.6600"), D("0"))
    assert book.top(Side.BUY, 5) == []


def test_replace_skips_zero_sizes_and_clears_the_rest() -> None:
    book = L2Book()
    book.set_level(Side.SELL, D("200"), D("1"))
    book.replace(bids=[(D("1"), D("0")), (D("2"), D("1"))], asks=[])
    assert book.top(Side.BUY, 5) == [(D("2"), D("1"))]
    assert book.top(Side.SELL, 5) == []


@pytest.mark.parametrize(("price", "size"), [("1", "-1"), ("0", "1"), ("-1", "1")])
def test_bad_levels_are_data_errors(price: str, size: str) -> None:
    with pytest.raises(VenueDataError):
        L2Book().set_level(Side.BUY, D(price), D(size))


def test_build_publishes_the_top_levels() -> None:
    book = L2Book()
    book.replace(
        bids=[(D(str(100 - i)), D("1")) for i in range(80)],
        asks=[(D(str(101 + i)), D("1")) for i in range(80)],
    )
    snapshot = _build(book, depth=50)
    assert len(snapshot.bids) == 50 and len(snapshot.asks) == 50
    assert snapshot.bids[0].price == D("100") and snapshot.asks[0].price == D("101")
    assert snapshot.seq == 7
    assert isinstance(snapshot.bids, tuple)


def test_a_large_book_stays_fast_enough() -> None:
    # heapq, not a full sort: top() of a 5000-level side is still one pass.
    book = L2Book()
    for i in range(5000):
        book.set_level(Side.BUY, D(i + 1) / 100, D("1"))
    assert book.top(Side.BUY, 3)[0][0] == D("50")


@pytest.mark.parametrize("ask", ["100", "99"])
def test_a_crossed_or_locked_build_is_out_of_sync(ask: str) -> None:
    book = L2Book()
    book.replace(bids=[(D("100"), D("1"))], asks=[(D(ask), D("1"))])
    with pytest.raises(BookOutOfSync) as exc:
        _build(book)
    assert exc.value.symbol == "SOL-PERP"
    assert exc.value.venue == VenueId.LIGHTER
    assert "crossed or locked" in str(exc.value)


def test_one_sided_and_empty_books_build() -> None:
    book = L2Book()
    assert _build(book).bids == ()
    book.set_level(Side.SELL, D("5"), D("1"))
    assert _build(book).asks[0].price == D("5")


# --------------------------------------------------------------------------- ResyncGuard


class Mono:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_resync_guard_paces_and_cools_down(caplog: pytest.LogCaptureFixture) -> None:
    mono = Mono()
    guard = ResyncGuard(monotonic=mono, label="lighter")
    assert guard.may_resync("SOL-PERP") == 0
    guard.note_resync("SOL-PERP")
    assert guard.may_resync("SOL-PERP") == pytest.approx(2.0)  # min interval
    assert guard.may_resync("BTC-PERP") == 0  # per symbol
    for _ in range(4):
        mono.t += 2.0
        assert guard.may_resync("SOL-PERP") == 0
        guard.note_resync("SOL-PERP")
    mono.t += 2.0
    with caplog.at_level(logging.WARNING):
        assert guard.may_resync("SOL-PERP") == pytest.approx(30.0)  # 5 in 60 s: rest 30 s
    assert caplog.text.count("not published for 30 s") == 1
    mono.t += 10
    assert guard.may_resync("SOL-PERP") == pytest.approx(20.0)
    mono.t += 20
    assert guard.may_resync("SOL-PERP") == 0  # a fresh allowance after the rest
    guard.note_resync("SOL-PERP")
    mono.t += 2.0
    assert guard.may_resync("SOL-PERP") == 0


def test_old_resyncs_leave_the_window() -> None:
    mono = Mono()
    guard = ResyncGuard(monotonic=mono)
    for _ in range(4):
        guard.note_resync("X")
        mono.t += 20
    # 4 resyncs, but the oldest are more than 60 s old now
    assert guard.may_resync("X") == 0
