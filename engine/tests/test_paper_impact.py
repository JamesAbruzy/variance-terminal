"""Taker walks and remembered market impact, pure (Phase 4 contract §8.7, D-137)."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.enums import Side, VenueId
from app.domain.models import BookLevel, OrderBook, Trade
from app.paper.impact import ImpactMemory, levels_after_prints, walk_book, walk_book_levels
from app.paper.matching import best_opposite_estimate
from app.paper.state import NO_PRINTS, PrintsSince

T0 = datetime(2026, 10, 11, 12, 0, 0, tzinfo=UTC)
D = Decimal
LOT = D("0.01")


def book(bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> OrderBook:
    return OrderBook(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        bids=tuple(BookLevel(price=D(p), size=D(s)) for p, s in bids),
        asks=tuple(BookLevel(price=D(p), size=D(s)) for p, s in asks),
        ts=T0,
        received_at=T0,
    )


def trade(price: str, side: Side = Side.SELL, size: str = "1") -> Trade:
    return Trade(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        trade_id="x",
        price=D(price),
        size=D(size),
        side=side,
        ts=T0,
    )


BOOK = book([("100.00", "1"), ("99.90", "2"), ("99.50", "5")], [("100.10", "1"), ("100.20", "3")])


def test_a_sell_walks_the_bids_down_to_the_limit() -> None:
    fills = walk_book(Side.SELL, D("99.90"), D("10"), BOOK, [], ImpactMemory(), LOT, T0)
    assert fills == [(D("100.00"), D("1")), (D("99.90"), D("2"))]  # 99.50 is below the limit


def test_a_buy_walks_the_asks_and_stops_when_filled() -> None:
    fills = walk_book(Side.BUY, D("100.20"), D("2.5"), BOOK, [], ImpactMemory(), LOT, T0)
    assert fills == [(D("100.10"), D("1")), (D("100.20"), D("1.50"))]


def test_prints_since_the_book_remove_the_levels_they_prove_gone() -> None:
    # A taker SELL at 99.95 since the book: no bid above 99.95 was left when it traded (it
    # would have filled first), so the 100.00 level is gone, not repriced.
    fills = walk_book(
        Side.SELL, D("99.00"), D("2"), BOOK, [trade("99.95")], ImpactMemory(), LOT, T0
    )
    assert fills == [(D("99.90"), D("2"))]
    buys = walk_book(
        Side.BUY, D("101"), D("2"), BOOK, [trade("100.15", Side.BUY)], ImpactMemory(), LOT, T0
    )
    assert buys == [(D("100.20"), D("2"))]


def test_prints_since_the_book_still_make_the_prices_worse() -> None:
    # A taker BUY at 99.92 (the asks came down there) says the bids are below 99.92 now: the
    # remaining levels are priced no better than that print (the clamp, kept for slow books).
    fills = walk_book(
        Side.SELL, D("99.00"), D("2"), BOOK, [trade("99.92", Side.BUY)], ImpactMemory(), LOT, T0
    )
    assert fills == [(D("99.92"), D("1")), (D("99.90"), D("1"))]


def test_a_sweep_after_the_book_is_not_sold_again() -> None:
    # Bids 100.00/99.99/99.98/99.97 x5; before the next book another seller sweeps 100.00 x5
    # and 99.99 x5. Our IOC sell of 10 meets only what is left: 99.98 x5 and 99.97 x5.
    swept = book(
        [("100.00", "5"), ("99.99", "5"), ("99.98", "5"), ("99.97", "5")], [("100.01", "5")]
    )
    prints = [trade("100.00", size="5"), trade("99.99", size="5")]
    fills = walk_book(Side.SELL, D("99.90"), D("10"), swept, prints, ImpactMemory(), LOT, T0)
    assert fills == [(D("99.98"), D("5")), (D("99.97"), D("5"))]
    # A partial print at the lowest swept price leaves the rest of that level.
    partial = [trade("100.00"), trade("99.99")]  # 1 each
    fills = walk_book(Side.SELL, D("99.90"), D("10"), swept, partial, ImpactMemory(), LOT, T0)
    assert fills == [(D("99.99"), D("4")), (D("99.98"), D("5")), (D("99.97"), D("1"))]


def test_levels_after_prints_ignores_the_other_side() -> None:
    # Taker BUY prints hit the asks: a SELL walk's bids keep their sizes.
    left = levels_after_prints(Side.SELL, BOOK.bids, [trade("100.10", Side.BUY)])
    assert [(level.price, size) for level, size in left] == [
        (D("100.00"), D("1")),
        (D("99.90"), D("2")),
        (D("99.50"), D("5")),
    ]


def test_sizes_are_whole_lots() -> None:
    fills = walk_book(Side.SELL, D("90"), D("1.005"), BOOK, [], ImpactMemory(), LOT, T0)
    assert fills == [(D("100.00"), D("1"))]  # 0.005 rounds down to nothing at the next level


def test_impact_is_remembered_across_identical_books() -> None:
    impact = ImpactMemory(memory_s=10.0)
    for fill in walk_book_levels(Side.SELL, D("99.90"), D("2"), BOOK, [], impact, LOT, T0):
        impact.record("bids", fill.level_price, fill.qty, fill.level_size, T0)
    assert impact.consumed("bids", D("100.00"), T0) == D("1")
    assert impact.consumed("bids", D("99.90"), T0) == D("1")
    impact.on_book(BOOK, T0 + timedelta(seconds=1))  # the same snapshot again
    again = walk_book(
        Side.SELL, D("99.90"), D("5"), BOOK, [], impact, LOT, T0 + timedelta(seconds=1)
    )
    assert again == [(D("99.90"), D("1"))]  # only what our first walk left
    # Time alone gives nothing back while the books keep showing the level unchanged.
    for second in range(2, 60):
        impact.on_book(BOOK, T0 + timedelta(seconds=second))
    later = T0 + timedelta(seconds=60)
    assert impact.consumed("bids", D("100.00"), later) == D("1")
    assert walk_book(Side.SELL, D("99.90"), D("5"), BOOK, [], impact, LOT, later) == [
        (D("99.90"), D("1"))
    ]


def available(impact: ImpactMemory, size: str, price: str = "100.00") -> Decimal:
    """What a walk could take at ``price`` when the book shows it at ``size``."""
    return max(D(0), D(size) - impact.consumed("bids", D(price), T0))


def test_growth_is_new_size_and_a_shrink_caps_what_we_took() -> None:
    impact = ImpactMemory()
    impact.record("bids", D("100.00"), D("1"), D("1"), T0)  # took all of a level of 1
    impact.on_book(book([("100.00", "0.5")], []), T0)  # shrank: at most 0.5 can be ours
    assert impact.consumed("bids", D("100.00"), T0) == D("0.5")
    assert available(impact, "0.5") == D("0")
    impact.on_book(book([("100.00", "1.2")], []), T0)  # grew by 0.7: only that is new
    assert impact.consumed("bids", D("100.00"), T0) == D("0.5")
    assert available(impact, "1.2") == D("0.7")
    impact.on_book(book([("100.00", "5")], []), T0)
    assert impact.consumed("bids", D("100.00"), T0) == D("0.5")
    assert available(impact, "5") == D("4.5")


def test_a_level_that_grows_by_one_gives_exactly_one() -> None:
    impact = ImpactMemory()
    impact.record("bids", D("100.00"), D("5"), D("5"), T0)  # took 5 of 5
    impact.on_book(book([("100.00", "6")], []), T0)
    assert available(impact, "6") == D("1")


def test_a_flickering_level_never_gives_back_more_than_it_grew() -> None:
    impact = ImpactMemory()
    impact.record("bids", D("100.00"), D("5"), D("5"), T0)  # took 5 of 5
    for second, size in enumerate(["3", "5", "3", "5", "3", "5"], start=1):
        impact.on_book(book([("100.00", size)], []), T0 + timedelta(seconds=second))
        assert available(impact, size) in (D("0"), D("2"))


def test_a_level_that_empties_is_forgotten() -> None:
    impact = ImpactMemory()
    impact.record("bids", D("100.00"), D("1"), D("1"), T0)
    # The book covers 100.00 (its lowest bid is 99.00) and no longer shows it: every order
    # there, ours included, has left. A new level there later is all new size.
    impact.on_book(book([("100.10", "1"), ("99.00", "1")], []), T0)
    assert impact.consumed("bids", D("100.00"), T0) == D("0")
    assert len(impact) == 0


def test_a_level_beyond_the_books_depth_is_kept_then_forgotten(
    caplog: pytest.LogCaptureFixture,
) -> None:
    impact = ImpactMemory(memory_s=10.0)
    impact.record("bids", D("99.00"), D("1"), D("1"), T0)
    # The price moved up: the books now stop above 99.00, so they say nothing about it.
    higher = book([("101.00", "1"), ("100.00", "1")], [])
    impact.on_book(higher, T0 + timedelta(seconds=9))
    assert impact.consumed("bids", D("99.00"), T0) == D("1")  # kept: out of view, not gone
    with caplog.at_level("INFO", logger="app.paper.impact"):
        impact.on_book(higher, T0 + timedelta(seconds=10))
    assert impact.consumed("bids", D("99.00"), T0) == D("0")  # forgotten, and logged
    assert any("given back" in record.getMessage() for record in caplog.records)


def test_copy_is_independent() -> None:
    impact = ImpactMemory()
    impact.record("asks", D("100.10"), D("1"), D("1"), T0)
    clone = impact.copy()
    clone.record("asks", D("100.10"), D("1"), D("1"), T0)
    assert impact.consumed("asks", D("100.10"), T0) == D("1")
    assert clone.consumed("asks", D("100.10"), T0) == D("2")
    with pytest.raises(ValueError):
        ImpactMemory(0)


def test_three_stop_exit_attempts_on_identical_snapshots_never_oversell_a_level() -> None:
    impact = ImpactMemory()
    sold: dict[Decimal, Decimal] = {}
    for attempt in range(3):
        now = T0 + timedelta(seconds=attempt)
        impact.on_book(BOOK, now)
        for fill in walk_book_levels(Side.SELL, D("99.50"), D("3"), BOOK, [], impact, LOT, now):
            impact.record("bids", fill.level_price, fill.qty, fill.level_size, now)
            sold[fill.level_price] = sold.get(fill.level_price, D(0)) + fill.qty
    levels = {level.price: level.size for level in BOOK.bids}
    assert sold == {D("100.00"): D("1"), D("99.90"): D("2"), D("99.50"): D("5")}
    assert all(sold[price] <= levels[price] for price in sold)


def test_identical_snapshots_for_a_minute_never_oversell_a_level() -> None:
    # The same thin bids every second for 60 s, and an exit IOC for 10 every second: the
    # memory never times out while the books keep showing those levels.
    thin = book([("100.00", "2"), ("99.95", "1")], [("100.05", "1")])
    impact = ImpactMemory()
    sold: dict[Decimal, Decimal] = {}
    for second in range(60):
        now = T0 + timedelta(seconds=second)
        impact.on_book(thin, now)
        for fill in walk_book_levels(Side.SELL, D("99.70"), D("10"), thin, [], impact, LOT, now):
            impact.record("bids", fill.level_price, fill.qty, fill.level_size, now)
            sold[fill.level_price] = sold.get(fill.level_price, D(0)) + fill.qty
    assert sold == {D("100.00"): D("2"), D("99.95"): D("1")}


# --------------------------------------------------------------------------- print evidence
# Phase 4 review, round 2: the prints since a book are kept as their extremes, exactly, so a
# long burst can never push the print that prices a walk out of the bounded list.


def test_print_evidence_keeps_each_sides_extremes_and_the_size_at_the_edge() -> None:
    since = NO_PRINTS
    for price, side, size in [
        ("99.00", Side.SELL, "1"),
        ("98.00", Side.SELL, "2"),
        ("98.00", Side.SELL, "0.5"),
        ("99.50", Side.SELL, "1"),
        ("100.10", Side.BUY, "1"),
        ("100.30", Side.BUY, "3"),
    ]:
        since = since.add(trade(price, side, size), T0, keep=2)
    assert [t.price for t, _received in since.recent] == [D("100.10"), D("100.30")]
    assert [(t.price, t.side, t.size) for t in since.evidence()] == [
        (D("98.00"), Side.SELL, D("2.5")),  # the lowest SELL, with all that printed there
        (D("99.50"), Side.SELL, D("1")),  # the highest SELL (only its price is read)
        (D("100.30"), Side.BUY, D("3")),  # the highest BUY, with all that printed there
        (D("100.10"), Side.BUY, D("1")),  # the lowest BUY
    ]
    assert not NO_PRINTS and since
    assert NO_PRINTS.evidence() == []


def test_print_evidence_answers_like_every_print_since_the_book() -> None:
    # Whatever the prints, the crossing estimate and every walk read from the at most four
    # evidence trades exactly what they read from all of them (here with only 3 kept).
    rng = random.Random(20261017)
    the_book = book(
        [("100.00", "1"), ("99.50", "2"), ("99.00", "3"), ("98.00", "5")],
        [("100.50", "1"), ("101.00", "2"), ("101.50", "3"), ("102.50", "5")],
    )
    prices = [D("97.50") + D("0.25") * n for n in range(22)]
    for _case in range(400):
        prints = [
            trade(
                str(rng.choice(prices)),
                rng.choice((Side.BUY, Side.SELL)),
                str(D(rng.randint(1, 30)) / 10),
            )
            for _ in range(rng.randint(0, 12))
        ]
        since: PrintsSince = NO_PRINTS
        for one in prints:
            since = since.add(one, T0, keep=3)
        evidence = since.evidence()
        assert len(evidence) <= 4
        for side in (Side.BUY, Side.SELL):
            assert best_opposite_estimate(side, the_book, evidence) == best_opposite_estimate(
                side, the_book, prints
            )
            for limit in (D("97.00"), D("99.00"), D("100.00"), D("101.00"), D("103.00")):
                walk = walk_book_levels(
                    side, limit, D("6"), the_book, evidence, ImpactMemory(), LOT, T0
                )
                assert walk == walk_book_levels(
                    side, limit, D("6"), the_book, prints, ImpactMemory(), LOT, T0
                )
