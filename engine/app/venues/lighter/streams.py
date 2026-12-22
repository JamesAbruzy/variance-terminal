"""Per-stream state of the Lighter adapter: books, trades, live candles (no I/O here).

Each class holds the state of ONE subscription and decides what to publish; the adapter owns
the socket and calls them with parsed data. Keeping the rules here (and not in the message
loop) lets the tests drive them directly.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from app.domain.enums import Timeframe
from app.domain.models import Candle, Trade
from app.venues.base import BookHandler, CandleHandler, TradeHandler
from app.venues.common.book import L2Book
from app.venues.common.candles import Alignment, bar_open, resample
from app.venues.lighter.constants import NATIVE_RESOLUTIONS, RESAMPLED, TRADE_DEDUPE
from app.venues.lighter.parse import LighterMarket

# --------------------------------------------------------------------------- books


@dataclass
class BookSync:
    """One order book: the local copy and where its sync stands.

    ``nonce`` is the venue nonce of the last applied message; None means "syncing": waiting
    for a snapshot, during which NOTHING is published (contract §7.6)."""

    market: LighterMarket
    depth: int
    handler: BookHandler
    book: L2Book = field(default_factory=L2Book)
    nonce: int | None = None
    waiting_since: float | None = None  # monotonic time the (re)subscribe went out
    resync_at: float | None = None  # a resync is due then (the ResyncGuard asked us to wait)

    @property
    def channel(self) -> str:
        return f"order_book/{self.market.market_id}"

    def restart(self, now: float | None) -> None:
        """Forget the book: the next snapshot starts it again."""
        self.book.clear()
        self.nonce = None
        self.waiting_since = now


# --------------------------------------------------------------------------- trades


@dataclass
class TradeStream:
    market: LighterMarket
    handler: TradeHandler
    _order: deque[str] = field(default_factory=deque)
    _seen: set[str] = field(default_factory=set)

    @property
    def channel(self) -> str:
        return f"trade/{self.market.market_id}"

    def is_new(self, trade: Trade) -> bool:
        """True the first time a trade id is seen (the last 2000 ids are remembered): the
        subscribe answer replays about 50 trades, again after every reconnect."""
        if trade.trade_id is None:
            return True
        if trade.trade_id in self._seen:
            return False
        self._seen.add(trade.trade_id)
        self._order.append(trade.trade_id)
        if len(self._order) > TRADE_DEDUPE:
            self._seen.discard(self._order.popleft())
        return True


# --------------------------------------------------------------------------- candles


@dataclass
class NativeCandles:
    """A live candle stream on one of Lighter's own resolutions (1m ... 1d).

    The forming bar is published with ``closed=False`` on every venue update, and published
    exactly once with ``closed=True`` when the venue's first update for a LATER bar arrives
    (Lighter may put both bars in one message: the older one just closed). No timers: our
    clock never declares a bar closed (D-062).

    After a reconnect (``restart``) the bar we last saw is ``stale``: updates may have been
    missed while we were away, and the subscribe answer carries only the venue's CURRENT bar.
    A stale bar is therefore never published as closed; when the venue has moved on to a later
    bar, the old one is simply not finalised here (the chart's REST history has the venue's
    final version). If the venue sends the same bar again, it is fresh again."""

    market: LighterMarket
    timeframe: Timeframe
    handler: CandleHandler
    current: Candle | None = None
    final_sent: bool = False  # the closed version of ``current`` was published
    stale: bool = False  # ``current`` is from before a reconnect: never close it

    @property
    def source(self) -> Timeframe:
        return self.timeframe

    @property
    def channel(self) -> str:
        return f"candle/{self.market.market_id}/{NATIVE_RESOLUTIONS[self.timeframe]}"

    def restart(self) -> None:
        """A new connection: the last bar we saw may have missed updates meanwhile."""
        self.stale = self.current is not None

    async def on_rows(self, rows: list[Candle]) -> bool:
        """``rows``: this message's bars, ascending, parsed with ``closed=False``."""
        for index, row in enumerate(rows):
            current = self.current
            if current is not None and row.open_time < current.open_time:
                continue  # older than what we have: stale
            if current is not None and row.open_time == current.open_time and self.final_sent:
                continue  # already published as closed; never re-open it
            if current is not None and row.open_time > current.open_time:
                if not self.final_sent and not self.stale:
                    # The venue moved on: our last view of the old bar is its final state.
                    await self.handler(current.evolve(closed=True))
                self.final_sent = False
            self.stale = False  # this row is the venue's own, current view
            self.current = row
            if index < len(rows) - 1:
                # A later bar follows in the same message: this one has just closed.
                await self.handler(row.evolve(closed=True))
                self.final_sent = True
            else:
                await self.handler(row)
        return False  # never needs a REST seed


@dataclass
class ResampledCandles:
    """A live 3d or 1w stream built from Lighter's 1d bars (contract §7.7).

    It keeps the 1d bars of the current bucket. The bucket's earlier days come from REST (the
    "seed"), because the 1d channel only sends today's bar. The aggregate is re-published on
    every 1d update once seeded, and published once with ``closed=True`` when the first 1d bar
    of the next bucket arrives. A bucket missing its first day is never published (as in
    ``resample``).

    After a reconnect (``restart``) the days seen live may have missed updates, so they are
    forgotten and the bucket waits for a new REST seed (the adapter starts one on every
    reconnect): nothing built from pre-gap values is ever published, as forming or closed."""

    market: LighterMarket
    timeframe: Timeframe
    handler: CandleHandler
    bucket: datetime | None = None  # open time of the current bucket
    days: dict[datetime, Candle] = field(default_factory=dict)  # the current bucket's 1d bars
    seeded: bool = False  # the current bucket's earlier days are loaded
    final_sent: bool = False

    @property
    def source(self) -> Timeframe:
        return Timeframe.D1

    @property
    def channel(self) -> str:
        return f"candle/{self.market.market_id}/{NATIVE_RESOLUTIONS[Timeframe.D1]}"

    @property
    def days_per_bar(self) -> int:
        return RESAMPLED[self.timeframe][0]

    @property
    def alignment(self) -> Alignment:
        return RESAMPLED[self.timeframe][1]

    def _bucket_of(self, day: Candle) -> datetime:
        return bar_open(day.open_time, self.timeframe, self.alignment)

    def restart(self) -> None:
        """A new connection: forget the live days (they may have missed updates) and wait for
        the REST seed before publishing the bucket again."""
        self.days = {}
        self.seeded = False

    def aggregate(self) -> Candle | None:
        """The current bucket as one bar (``closed=False``), or None while it is incomplete."""
        if not self.days:
            return None
        bars = resample(
            list(self.days.values()), self.timeframe, alignment=self.alignment, venue_now=None
        )
        return bars[-1] if bars else None  # [] = the bucket's first day is missing

    async def on_rows(self, rows: list[Candle]) -> bool:
        """Live 1d bars (ascending). Returns True when the bucket needs a REST seed."""
        needs_seed = False
        for row in rows:
            bucket = self._bucket_of(row)
            if self.bucket is not None and bucket < self.bucket:
                continue  # stale
            if self.bucket is not None and bucket > self.bucket:
                await self._publish_final()
                self.days = {}
                self.final_sent = False
                self.seeded = False
            if bucket != self.bucket:
                self.bucket = bucket
                # Starting on the bucket's first day, there is nothing earlier to load.
                self.seeded = row.open_time == bucket
                needs_seed = not self.seeded
            self.days[row.open_time] = row
        await self._publish_forming()
        return needs_seed

    async def seed(self, daily: list[Candle]) -> None:
        """Merge REST 1d bars into the current bucket, then publish.

        For the newest live day (still forming) the live bar wins; for earlier days the REST
        bar wins (it is final, while a live copy may have missed updates during a disconnect)."""
        if not daily:
            return
        if self.bucket is None:
            self.bucket = self._bucket_of(daily[-1])
        newest_live = max(self.days) if self.days else None
        for day in daily:
            if self._bucket_of(day) != self.bucket:
                continue
            if (
                newest_live is not None
                and day.open_time >= newest_live
                and day.open_time in self.days
            ):
                continue
            self.days[day.open_time] = day
        self.seeded = True
        await self._publish_forming()

    async def _publish_forming(self) -> None:
        if self.seeded and not self.final_sent:
            bar = self.aggregate()
            if bar is not None:
                await self.handler(bar)

    async def _publish_final(self) -> None:
        if self.seeded and not self.final_sent:
            bar = self.aggregate()
            if bar is not None:
                await self.handler(bar.evolve(closed=True))
        self.final_sent = True


CandleStream = NativeCandles | ResampledCandles
