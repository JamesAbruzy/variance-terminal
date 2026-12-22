"""The MarketTicker row: book vs ticker prices, exact mid, spread rounding, funding per hour."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from market_fakes import make_book

from app.domain.enums import MarketType, VenueId
from app.domain.funding import funding_unit_confirmed
from app.domain.models import FundingRate, Ticker
from app.engine.market_data.tickers import (
    book_is_fresh,
    build_market_ticker,
    funding_out,
    rate_per_hour,
    same_row,
    spread_bps,
)

NOW = datetime(2026, 10, 10, 12, 38, 18, tzinfo=UTC)
D = Decimal


def _ticker(**kw: object) -> Ticker:
    values: dict[str, object] = {
        "venue": VenueId.HYPERLIQUID,
        "symbol": "SOL-PERP",
        "mid": D("109.675"),
        "mark": D("109.67"),
        "volume_24h_quote": D("112193451.5923001319"),
        "funding": FundingRate(
            venue=VenueId.HYPERLIQUID,
            symbol="SOL-PERP",
            rate=D("0.000009941"),
            interval_hours=1,
            next_funding_time=datetime(2026, 10, 10, 13, tzinfo=UTC),
            ts=NOW,
            unit_confirmed=False,
        ),
        "ts": NOW - timedelta(seconds=1),
    }
    values.update(kw)
    return Ticker(**values)  # type: ignore[arg-type]


def _row(ticker: Ticker | None, book=None, fresh: bool = False):  # type: ignore[no-untyped-def]
    return build_market_ticker(
        venue=VenueId.HYPERLIQUID,
        symbol="SOL-PERP",
        market_type=MarketType.PERP,
        ticker=ticker,
        book=book,
        book_fresh=fresh,
        updated_at=NOW,
    )


def test_a_fresh_book_wins() -> None:
    book = make_book(
        VenueId.HYPERLIQUID,
        "SOL-PERP",
        bids=[("109.67", "1")],
        asks=[("109.68", "2")],
        ts=NOW - timedelta(milliseconds=103),
    )
    row = _row(_ticker(bid=D("1"), ask=D("2")), book, fresh=True)
    assert row is not None
    payload = row.model_dump(mode="json")
    assert payload["bid"] == "109.67" and payload["ask"] == "109.68"
    assert payload["mid"] == "109.675"
    assert payload["spread_bps"] == "0.91"
    assert payload["price_source"] == "book"
    assert payload["ts"] == "2026-10-10T12:38:17.897Z"  # the book's venue time
    assert payload["mark"] == "109.67"
    assert payload["volume_24h_quote"] == "112193451.5923001319"
    assert payload["funding"] == {
        "rate": "0.000009941",
        "interval_hours": 1,
        "rate_1h": "0.000009941",
        "next_funding_time": "2026-10-10T13:00:00.000Z",
        "unit_confirmed": False,
    }
    assert payload["updated_at"] == "2026-10-10T12:38:18.000Z"


def test_ticker_prices_when_the_book_is_not_fresh() -> None:
    book = make_book(VenueId.HYPERLIQUID, "SOL-PERP")
    row = _row(_ticker(bid=D("109.66"), ask=D("109.70")), book, fresh=False)
    assert row is not None
    assert (row.bid, row.ask, row.price_source) == (D("109.66"), D("109.70"), "ticker")
    assert row.mid == D("109.68")  # computed from bid/ask, not the venue's mid
    assert row.ts == NOW - timedelta(seconds=1)


def test_no_prices_falls_back_to_the_venue_mid() -> None:
    row = _row(_ticker())
    assert row is not None
    assert (row.bid, row.ask, row.price_source, row.spread_bps) == (None, None, None, None)
    assert row.mid == D("109.675")
    assert row.ts == NOW - timedelta(seconds=1)
    one_sided = _row(_ticker(bid=D("109.66")))
    assert one_sided is not None and one_sided.bid is None  # both or neither


def test_nothing_at_all_is_no_row() -> None:
    assert _row(None) is None
    book = make_book(VenueId.HYPERLIQUID, "SOL-PERP")
    assert _row(None, book, fresh=False) is None
    only_book = _row(None, book, fresh=True)
    assert only_book is not None and only_book.price_source == "book" and only_book.mark is None


@pytest.mark.parametrize(
    ("bid", "ask", "expected"),
    [
        ("109.67", "109.68", "0.91"),
        ("100", "100.01", "1.00"),  # 0.99995 rounds half-up... to 1.00
        ("1", "1.0001", "1.00"),
        ("0.00001", "0.00003", "10000.00"),
        ("82794", "82795", "0.12"),
    ],
)
def test_spread_bps(bid: str, ask: str, expected: str) -> None:
    mid = (D(bid) + D(ask)) / 2
    assert str(spread_bps(D(bid), D(ask), mid)) == expected


def test_spread_rounds_half_up() -> None:
    # (ask - bid) / mid * 10000 == 0.125 exactly -> 0.13 (half-up), not 0.12 (half-even)
    assert str(spread_bps(D("0"), D("0.0000125"), D("1"))) == "0.13"


@pytest.mark.parametrize(
    ("rate", "hours", "expected"),
    [
        ("0.000009941", 1, "0.000009941"),
        ("0.00010000", 8, "0.0000125"),
        ("0.0001", 4, "0.000025"),
        ("-0.0000041462", 1, "-0.0000041462"),
        ("0", 8, "0"),
        ("0.0001", 3, "0.000033333333"),  # half-even to 1E-12
        ("0.00000000000025", 2, "0"),  # 1.25E-13 rounds to 0 at 1E-12
    ],
)
def test_rate_per_hour(rate: str, hours: int, expected: str) -> None:
    funding = FundingRate(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        rate=D(rate),
        interval_hours=hours,
        ts=NOW,
        unit_confirmed=funding_unit_confirmed(VenueId.BINANCE),
    )
    assert funding_out(funding).model_dump(mode="json")["rate_1h"] == expected
    assert rate_per_hour(funding).is_finite()


def test_book_is_fresh() -> None:
    book = make_book(VenueId.HYPERLIQUID, "SOL-PERP", received_at=NOW - timedelta(seconds=4))
    assert book_is_fresh(book, connected=True, now=NOW, fresh_s=5)
    assert not book_is_fresh(book, connected=False, now=NOW, fresh_s=5)
    assert not book_is_fresh(book, connected=True, now=NOW + timedelta(seconds=1), fresh_s=5)
    assert not book_is_fresh(None, connected=True, now=NOW, fresh_s=5)
    one_sided = make_book(VenueId.HYPERLIQUID, "SOL-PERP", asks=(), received_at=NOW)
    assert not book_is_fresh(one_sided, connected=True, now=NOW, fresh_s=5)


def test_same_row_ignores_updated_at_but_not_text() -> None:
    a = _row(_ticker())
    b = build_market_ticker(
        venue=VenueId.HYPERLIQUID,
        symbol="SOL-PERP",
        market_type=MarketType.PERP,
        ticker=_ticker(),
        book=None,
        book_fresh=False,
        updated_at=NOW + timedelta(seconds=5),
    )
    assert a is not None and b is not None
    assert same_row(a, b)
    c = _row(_ticker(mark=D("109.670")))  # equal number, different text on screen
    assert c is not None and not same_row(a, c)
