"""Candle rules shared by the adapters (D-062, Phase 2 contract §7.7).

- ``VenueClock``: the VENUE's notion of now, from the newest venue timestamp seen, moved
  forward with the monotonic clock. A REST candle is closed when
  ``open_time + timeframe <= venue now`` (``is_closed``); our own clock would be skewed.
- ``bar_open`` / ``Alignment``: where a bar starts. ``EPOCH`` = multiples of the timeframe
  since 1970-01-01 00:00 UTC (Hyperliquid's 3d); ``ISO_WEEK`` = Monday 00:00 UTC (1w only).
- ``resample``: Lighter has no native 3d / 1w bars, so they are built from 1d bars.

    clock = VenueClock()
    clock.observe(ms_to_dt(msg["timestamp"]))          # every venue time the adapter sees
    closed = is_closed(open_time, Timeframe.M1, clock.now())
    weekly = resample(daily, Timeframe.W1, alignment=Alignment.ISO_WEEK, venue_now=clock.now())

Bars of different venues do not line up for 3d and 1w (observed 2026-10-10: Hyperliquid's 1w
starts on Thursday, Binance's 3d is one day off Hyperliquid's): never compare them bar by bar.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from enum import StrEnum

from app.domain.enums import TIMEFRAME_SECONDS, Timeframe
from app.domain.models import Candle
from app.domain.types import MAX_DIGITS

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
FIRST_MONDAY = datetime(1970, 1, 5, tzinfo=UTC)  # 1970-01-01 was a Thursday
DAY_S = 86_400


class VenueClock:
    """The venue's "now": the newest venue timestamp seen, extrapolated with the monotonic
    clock. ``now()`` is None until something was observed, and never goes backwards."""

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        self._anchor: tuple[datetime, float] | None = None  # (venue time, monotonic then)

    def observe(self, venue_ts: datetime) -> None:
        if venue_ts.tzinfo is None:
            raise ValueError("venue timestamps must be timezone-aware")
        current = self.now()
        if current is None or venue_ts > current:
            self._anchor = (venue_ts.astimezone(UTC), self._monotonic())

    def now(self) -> datetime | None:
        if self._anchor is None:
            return None
        seen, at = self._anchor
        return seen + timedelta(seconds=max(0.0, self._monotonic() - at))


class Alignment(StrEnum):
    EPOCH = "epoch"  # multiples of the timeframe since 1970-01-01 00:00 UTC
    ISO_WEEK = "iso_week"  # 1w bars starting Monday 00:00 UTC


def _whole_seconds(delta: timedelta) -> int:
    return delta.days * DAY_S + delta.seconds  # floor to the second, exact (no float)


def bar_open(ts: datetime, timeframe: Timeframe, alignment: Alignment) -> datetime:
    """The open time of the bar of ``timeframe`` that contains ``ts``."""
    seconds = TIMEFRAME_SECONDS[Timeframe(timeframe)]
    if Alignment(alignment) == Alignment.ISO_WEEK:
        if Timeframe(timeframe) != Timeframe.W1:
            raise ValueError("ISO_WEEK alignment is only defined for 1w bars")
        origin = FIRST_MONDAY
    else:
        origin = EPOCH
    offset = _whole_seconds(ts.astimezone(UTC) - origin)
    return origin + timedelta(seconds=(offset // seconds) * seconds)  # // floors negatives too


def is_closed(open_time: datetime, timeframe: Timeframe, venue_now: datetime) -> bool:
    """True when the bar's whole period has passed in venue time."""
    return open_time + timedelta(seconds=TIMEFRAME_SECONDS[Timeframe(timeframe)]) <= venue_now


def closed_flags(
    open_times: Sequence[datetime], timeframe: Timeframe, venue_now: datetime | None
) -> list[bool]:
    """The ``closed`` flag for each candle of one REST response (ascending open times).

    With a venue clock: ``is_closed``. Without one yet: only the newest candle is open (D-062)."""
    if venue_now is None:
        return [index < len(open_times) - 1 for index in range(len(open_times))]
    return [is_closed(open_time, timeframe, venue_now) for open_time in open_times]


def resample(
    daily: Sequence[Candle],
    timeframe: Timeframe,
    *,
    alignment: Alignment,
    venue_now: datetime | None,
) -> list[Candle]:
    """Build ``timeframe`` bars (3d, 1w) from 1d bars of ONE market.

    open = the first day's open, close = the last day's close, high/low = max/min, volume =
    the sum. A bucket is closed only when its whole period has passed in venue time (without
    a venue clock: all but the newest). A LEADING bucket that is missing its first day(s) is
    dropped, never published as if it were complete."""
    target = Timeframe(timeframe)
    seconds = TIMEFRAME_SECONDS[target]
    if seconds % DAY_S != 0 or seconds < DAY_S:
        raise ValueError(f"{target} cannot be built from 1d bars")
    days = sorted({c.open_time: c for c in daily}.values(), key=lambda c: c.open_time)
    if not days:
        return []
    for candle in days:
        if candle.timeframe != Timeframe.D1:
            raise ValueError("resample needs 1d candles")
        if (candle.venue, candle.symbol) != (days[0].venue, days[0].symbol):
            raise ValueError("resample needs the candles of one market")
    buckets: dict[datetime, list[Candle]] = {}
    for candle in days:
        buckets.setdefault(bar_open(candle.open_time, target, alignment), []).append(candle)
    opens = sorted(buckets)
    if buckets[opens[0]][0].open_time != opens[0]:
        opens = opens[1:]  # the leading bucket starts mid-period: incomplete, dropped
    flags = closed_flags(opens, target, venue_now)
    result: list[Candle] = []
    with localcontext() as ctx:
        ctx.prec = MAX_DIGITS
        for bucket_open, closed in zip(opens, flags, strict=True):
            members = buckets[bucket_open]
            result.append(
                Candle(
                    venue=members[0].venue,
                    symbol=members[0].symbol,
                    timeframe=target,
                    open_time=bucket_open,
                    open=members[0].open,
                    high=max(c.high for c in members),
                    low=min(c.low for c in members),
                    close=members[-1].close,
                    volume=sum((c.volume for c in members), Decimal(0)),
                    closed=closed,
                )
            )
    return result
