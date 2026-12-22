"""Candle rules: the venue clock, bar alignment, the closed flag and 1d resampling (D-062)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.enums import Timeframe, VenueId
from app.domain.models import Candle
from app.venues.common.candles import (
    Alignment,
    VenueClock,
    bar_open,
    closed_flags,
    is_closed,
    resample,
)

D = Decimal


class Mono:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _day(day: datetime, o: str, h: str, low: str, c: str, v: str = "1") -> Candle:
    return Candle(
        venue=VenueId.LIGHTER,
        symbol="SOL-PERP",
        timeframe=Timeframe.D1,
        open_time=day,
        open=D(o),
        high=D(h),
        low=D(low),
        close=D(c),
        volume=D(v),
        closed=True,
    )


def _days(start: datetime, count: int) -> list[Candle]:
    out = []
    for i in range(count):
        price = D(100 + i)
        out.append(
            _day(
                start + timedelta(days=i),
                str(price),
                str(price + 5),
                str(price - 5),
                str(price + 1),
                v=f"1.{i}",
            )
        )
    return out


# --------------------------------------------------------------------------- VenueClock


def test_venue_clock_extrapolates_and_never_goes_backwards() -> None:
    mono = Mono()
    clock = VenueClock(monotonic=mono)
    assert clock.now() is None
    t0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
    clock.observe(t0)
    assert clock.now() == t0
    mono.t = 2.5
    assert clock.now() == t0 + timedelta(seconds=2.5)
    clock.observe(t0 + timedelta(seconds=1))  # older than our estimate: ignored
    assert clock.now() == t0 + timedelta(seconds=2.5)
    clock.observe(t0 + timedelta(seconds=10))  # newer: re-anchors
    assert clock.now() == t0 + timedelta(seconds=10)
    with pytest.raises(ValueError):
        clock.observe(datetime(2026, 1, 1))  # naive


# --------------------------------------------------------------------------- alignment


def test_bar_open_epoch_alignment() -> None:
    ts = datetime(2026, 10, 10, 12, 38, 17, 500000, tzinfo=UTC)
    assert bar_open(ts, Timeframe.M1, Alignment.EPOCH) == datetime(2026, 10, 10, 12, 38, tzinfo=UTC)
    assert bar_open(ts, Timeframe.M15, Alignment.EPOCH) == datetime(
        2026, 10, 10, 12, 30, tzinfo=UTC
    )
    assert bar_open(ts, Timeframe.H4, Alignment.EPOCH) == datetime(2026, 10, 10, 12, tzinfo=UTC)
    assert bar_open(ts, Timeframe.D1, Alignment.EPOCH) == datetime(2026, 10, 10, tzinfo=UTC)
    three_day = bar_open(ts, Timeframe.D3, Alignment.EPOCH)
    days_since_epoch = (three_day - datetime(1970, 1, 1, tzinfo=UTC)).days
    assert days_since_epoch % 3 == 0
    assert three_day <= ts < three_day + timedelta(days=3)


def test_bar_open_iso_week_starts_monday() -> None:
    saturday = datetime(2026, 10, 10, 12, tzinfo=UTC)
    monday = bar_open(saturday, Timeframe.W1, Alignment.ISO_WEEK)
    assert monday == datetime(2026, 10, 5, tzinfo=UTC)
    assert monday.weekday() == 0
    assert bar_open(monday, Timeframe.W1, Alignment.ISO_WEEK) == monday
    # EPOCH weeks start on Thursday (1970-01-01), like Hyperliquid's 1w bars.
    assert bar_open(saturday, Timeframe.W1, Alignment.EPOCH).weekday() == 3
    with pytest.raises(ValueError):
        bar_open(saturday, Timeframe.D3, Alignment.ISO_WEEK)


def test_is_closed_at_the_boundary() -> None:
    opened = datetime(2026, 10, 10, 12, 37, tzinfo=UTC)
    assert not is_closed(opened, Timeframe.M1, opened + timedelta(seconds=59, microseconds=999999))
    assert is_closed(opened, Timeframe.M1, opened + timedelta(seconds=60))
    assert is_closed(opened, Timeframe.M1, opened + timedelta(hours=1))


def test_closed_flags_with_and_without_a_venue_clock() -> None:
    opens = [datetime(2026, 10, 10, 12, m, tzinfo=UTC) for m in (35, 36, 37)]
    assert closed_flags(opens, Timeframe.M1, None) == [True, True, False]
    now = datetime(2026, 10, 10, 12, 37, 30, tzinfo=UTC)
    assert closed_flags(opens, Timeframe.M1, now) == [True, True, False]
    assert closed_flags(opens, Timeframe.M1, now + timedelta(minutes=1)) == [True, True, True]
    assert closed_flags([], Timeframe.M1, None) == []


# --------------------------------------------------------------------------- resample


def test_resample_3d_epoch() -> None:
    # The 3-day bucket (counted from 1970-01-01) that contains 2026-10-04.
    start = bar_open(datetime(2026, 10, 4, tzinfo=UTC), Timeframe.D3, Alignment.EPOCH)
    daily = _days(start, 6)
    bars = resample(daily, Timeframe.D3, alignment=Alignment.EPOCH, venue_now=None)
    assert [bar.open_time for bar in bars] == [start, start + timedelta(days=3)]
    bar = bars[0]
    assert (bar.open, bar.close) == (D("100"), D("103"))  # first open, last close
    assert (bar.high, bar.low) == (D("107"), D("95"))  # max high, min low
    assert bar.volume == D("1.0") + D("1.1") + D("1.2")
    assert bar.timeframe == Timeframe.D3
    assert [bar.closed for bar in bars] == [True, False]  # no venue clock: newest open


def test_resample_drops_a_partial_leading_bucket() -> None:
    start = bar_open(datetime(2026, 10, 4, tzinfo=UTC), Timeframe.D3, Alignment.EPOCH)
    daily = _days(start + timedelta(days=1), 5)  # starts on the bucket's 2nd day
    bars = resample(daily, Timeframe.D3, alignment=Alignment.EPOCH, venue_now=None)
    assert [bar.open_time for bar in bars] == [start + timedelta(days=3)]


def test_resample_1w_iso_week_and_closed_flags() -> None:
    monday = datetime(2026, 9, 28, tzinfo=UTC)
    daily = _days(monday - timedelta(days=2), 2 + 7 + 3)  # Sat, Sun, a full week, Mon-Wed
    venue_now = datetime(2026, 10, 7, 12, tzinfo=UTC)  # Wednesday of the second week
    bars = resample(daily, Timeframe.W1, alignment=Alignment.ISO_WEEK, venue_now=venue_now)
    assert [bar.open_time for bar in bars] == [monday, monday + timedelta(days=7)]
    assert [bar.closed for bar in bars] == [True, False]
    assert bars[0].open == daily[2].open and bars[0].close == daily[8].close
    exactly = resample(
        daily, Timeframe.W1, alignment=Alignment.ISO_WEEK, venue_now=monday + timedelta(days=7)
    )
    assert exactly[0].closed is True


def test_resample_input_rules() -> None:
    day = datetime(2026, 10, 5, tzinfo=UTC)
    assert resample([], Timeframe.W1, alignment=Alignment.ISO_WEEK, venue_now=None) == []
    hourly = _day(day, "1", "1", "1", "1").evolve(timeframe=Timeframe.H1)
    with pytest.raises(ValueError, match="1d candles"):
        resample([hourly], Timeframe.W1, alignment=Alignment.ISO_WEEK, venue_now=None)
    with pytest.raises(ValueError, match="cannot be built"):
        resample([], Timeframe.H4, alignment=Alignment.EPOCH, venue_now=None)
    other = _day(day + timedelta(days=1), "1", "1", "1", "1").evolve(symbol="BTC-PERP")
    with pytest.raises(ValueError, match="one market"):
        resample(
            [_day(day, "1", "1", "1", "1"), other],
            Timeframe.W1,
            alignment=Alignment.ISO_WEEK,
            venue_now=None,
        )


def test_resample_deduplicates_and_sorts() -> None:
    monday = datetime(2026, 10, 5, tzinfo=UTC)
    daily = _days(monday, 3)
    bars = resample(
        [daily[2], daily[0], daily[1], daily[0]],
        Timeframe.W1,
        alignment=Alignment.ISO_WEEK,
        venue_now=None,
    )
    assert len(bars) == 1
    assert bars[0].open == daily[0].open and bars[0].close == daily[2].close
