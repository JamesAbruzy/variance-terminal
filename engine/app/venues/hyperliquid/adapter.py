"""Hyperliquid read-only market data adapter (Phase 2 contract §8.1, docs/venues/hyperliquid.md).

What it does:
- ``get_markets``: perps of the first perp dex (not delisted) and USDC spot pairs, from
  ``metaAndAssetCtxs`` + ``spotMetaAndAssetCtxs`` (weight 20 each), into one ``SymbolMap``.
- ``get_tickers``: the same two calls; mid, mark, 24 h value and hourly funding per market.
- One WebSocket link (``ws``) carries every stream: ``l2Book`` (a full 20-level snapshot per
  push), ``trades`` and ``candle``. The link pings with ``{"method":"ping"}`` every 2.5 s and
  reconnects on its own; after every (re)connect ``_on_open`` re-sends every subscription.
- ``get_candles``: ``candleSnapshot``, paged forward when a response looks capped.
- ``get_funding``: the latest perp context if under 30 s old, else one ``metaAndAssetCtxs``.

It never trades: the trading and account methods come from ``ReadOnlyTradingMixin``, and the
base class's ``place_order`` refuses every order (no trading permit before Phase 4). No keys,
no private endpoints, no account streams.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

from app.core.config import Settings
from app.domain.enums import TIMEFRAME_SECONDS, AdapterStatus, MarketType, Timeframe, VenueId
from app.domain.models import Candle, FundingRate, MarketMeta, RateLimitBudget, Ticker
from app.domain.symbols import normalize_symbol
from app.domain.types import require_aware_to_utc
from app.venues.base import (
    MAIN_ACCOUNT,
    BookHandler,
    CandleHandler,
    StreamChannel,
    TradeHandler,
    TradingPermit,
    VenueAdapter,
    check_stream_args,
)
from app.venues.common.book import L2Book, ResyncGuard
from app.venues.common.budget import WeightBudget
from app.venues.common.candles import VenueClock, closed_flags
from app.venues.common.jsonparse import EPOCH, ms_to_dt
from app.venues.common.link import WsLink, describe_error
from app.venues.common.logthrottle import ThrottledLog
from app.venues.common.readonly import ReadOnlyTradingMixin
from app.venues.common.rest import RestClient
from app.venues.common.symbol_map import MarketRef, SymbolMap
from app.venues.common.transport import Transport
from app.venues.errors import (
    BookOutOfSync,
    UnknownSymbolError,
    VenueDataError,
    VenueUnavailable,
    short_text,
)
from app.venues.hyperliquid import parse
from app.venues.hyperliquid.constants import (
    APP_PING,
    BOOK_FRESH_S,
    CANDLE_PAGE_HINT,
    CANDLES_PER_EXTRA_WEIGHT,
    CONTROL_MESSAGES_PER_MIN,
    FUNDING_CACHE_S,
    GREETING,
    INFO_PATH,
    INFO_WEIGHT,
    INTERVALS,
    LINK_NAME,
    MARKET_DATA_WEIGHT_PER_MIN,
    MAX_CANDLE_PAGES,
    PONG_CHANNEL,
    REST_URL,
    TRADE_DEDUPE,
    VENUE,
    WS_URL,
)

logger = logging.getLogger(__name__)

META_AND_CTXS: dict[str, str] = {"type": "metaAndAssetCtxs"}  # first perp dex: no "dex" field
SPOT_META_AND_CTXS: dict[str, str] = {"type": "spotMetaAndAssetCtxs"}

# A stream is identified the way Hyperliquid identifies it: (type, coin, interval or None).
StreamId = tuple[str, str, str | None]


def _is_pong(message: Any) -> bool:
    return isinstance(message, dict) and message.get("channel") == PONG_CHANNEL


def _to_ms(when: datetime) -> int:
    """Aware datetime -> whole milliseconds since 1970 (exact, no float)."""
    return (require_aware_to_utc(when) - EPOCH) // timedelta(milliseconds=1)


# --------------------------------------------------------------------------- stream state


@dataclass
class _BookStream:
    symbol: str
    subscription: dict[str, Any]
    handler: BookHandler
    depth: int
    book: L2Book = field(default_factory=L2Book)
    # After a snapshot that could not be published, the ResyncGuard may ask us to wait: no
    # snapshot is published before this monotonic time (None = publish the next one).
    hold_until: float | None = None

    def restart(self) -> None:
        """A new connection: forget the old state; the next snapshot starts it again."""
        self.book.clear()
        self.hold_until = None


@dataclass
class _TradeStream:
    symbol: str
    subscription: dict[str, Any]
    handler: TradeHandler
    # The (time, tid) of the last TRADE_DEDUPE trades published: the first message after
    # every (re)subscribe replays recent trades, which must not be published twice.
    seen: set[tuple[int, int]] = field(default_factory=set)
    order: deque[tuple[int, int]] = field(default_factory=deque)

    def restart(self) -> None:
        """Keep the de-duplication memory: it is exactly what the replay is checked against."""

    def remember(self, key: tuple[int, int]) -> None:
        self.seen.add(key)
        self.order.append(key)
        while len(self.order) > TRADE_DEDUPE:
            self.seen.discard(self.order.popleft())


@dataclass
class _CandleStream:
    symbol: str
    timeframe: Timeframe
    subscription: dict[str, Any]
    handler: CandleHandler
    last: Candle | None = None  # the forming bar as last published (closed=False)
    # True after a reconnect until the venue sends the remembered bar again: updates may have
    # been missed meanwhile, so that bar is never published as closed with values we did not
    # see last (D-062 closes a bar on the venue's rollover, never on our clock).
    stale: bool = False

    def restart(self) -> None:
        self.stale = self.last is not None


_Stream = _BookStream | _TradeStream | _CandleStream


@dataclass
class _FundingCache:
    rates: dict[str, Any]  # coin -> the raw "funding" value of its perp context
    received_at: datetime
    monotonic: float


class HyperliquidAdapter(ReadOnlyTradingMixin, VenueAdapter):
    venue_id: ClassVar[VenueId] = VENUE
    status: ClassVar[AdapterStatus] = AdapterStatus.READ_ONLY
    ticker_poll_interval_s: ClassVar[float] = 15.0
    book_fresh_s: ClassVar[float | None] = BOOK_FRESH_S  # slow 20-level snapshots (D-067)
    control_messages_per_min: ClassVar[int | None] = CONTROL_MESSAGES_PER_MIN

    def __init__(
        self,
        settings: Settings,
        account: str = MAIN_ACCOUNT,
        *,
        trading_permit: TradingPermit | None = None,
        transport: Transport | None = None,
    ) -> None:
        # No I/O here: the REST client opens its connection on first use, the link in connect().
        super().__init__(settings, account, trading_permit=trading_permit, transport=transport)
        self._budget = WeightBudget(
            MARKET_DATA_WEIGHT_PER_MIN, monotonic=self.transport.monotonic, venue=VENUE
        )
        self._rest = RestClient(
            venue_id=VENUE, base_url=REST_URL, budget=self._budget, transport=self.transport
        )
        self._venue_clock = VenueClock(self.transport.monotonic)
        self._resync_guard = ResyncGuard(monotonic=self.transport.monotonic, label=VENUE.value)
        self._log = ThrottledLog(logger, monotonic=self.transport.monotonic)
        self._symbols = SymbolMap.build(VENUE, [])
        self._markets: dict[str, MarketMeta] = {}
        self._funding: _FundingCache | None = None
        self._link: WsLink | None = None
        # Every stream the hub asked for, kept across reconnects (and across close/connect):
        # _on_open re-sends all of them. One handler per stream; subscribing again replaces it.
        self._streams: dict[StreamId, _Stream] = {}
        # The streams subscribed on the CURRENT socket, so none is sent twice on one socket.
        self._sent: set[StreamId] = set()
        self._generation = 0  # +1 per socket: a failed send must not touch a newer socket's set

    # ================================================================== lifecycle

    async def connect(self) -> None:
        """Load the markets (raises on failure), then start the link in the background."""
        await self.get_markets()
        if self._link is not None:
            await self._link.stop()
        self._sent.clear()
        self._link = WsLink(
            name=LINK_NAME,
            url=WS_URL,
            venue_id=VENUE,
            transport=self.transport,
            on_message=self._on_message,
            on_open=self._on_open,
            app_ping=APP_PING,
            is_pong=_is_pong,
            on_text=self._on_text,
        )
        self.register_link(self._link.health)
        await self._link.start()

    async def close(self) -> None:
        """Stop the link and the HTTP client (bounded by the link's 2 s close). Idempotent.
        The stream registry is kept, so a later ``connect()`` resumes every stream."""
        link, self._link = self._link, None
        try:
            if link is not None:
                await link.stop()
        finally:
            self._sent.clear()
            self._restart_streams()
            await self._rest.aclose()

    # ================================================================== markets

    async def get_markets(self) -> list[MarketMeta]:
        (perp, perp_at), (spot, _spot_at) = await asyncio.gather(
            self._info(META_AND_CTXS, INFO_WEIGHT), self._info(SPOT_META_AND_CTXS, INFO_WEIGHT)
        )
        report = parse.parse_markets(perp, spot)
        symbols = SymbolMap.build(
            VENUE,
            [listing.ref for listing in report.listings],
            bases=self._settings.market_data_bases,
        )
        markets = {
            listing.meta.symbol: listing.meta
            for listing in report.listings
            if listing.meta.symbol in symbols
        }
        self._symbols = symbols
        self._markets = markets
        self._remember_funding(perp, perp_at)
        if report.bad_rows:
            self._note_parse_errors(report.bad_rows, "market rows did not parse")
        if report.skipped_names:
            self._log.warning(
                "skipped-names",
                "hyperliquid: %d markets skipped: their names are not valid asset codes (%s)",
                len(report.skipped_names),
                ", ".join(short_text(name, 30) for name in report.skipped_names[:10]),
            )
        return list(markets.values())

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        return self._markets[self._ref(symbol).symbol]

    def to_venue_symbol(self, symbol: str) -> str:
        return self._ref(symbol).venue_symbol

    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        return self._symbols.from_venue(venue_symbol, market_type)

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        return self._budget.snapshot(VENUE, self.transport.clock())

    def _ref(self, symbol: str) -> MarketRef:
        return self._symbols.ref(symbol)  # UnknownSymbolError when absent

    def _lot_size(self, symbol: str) -> Decimal | None:
        """The market's size step (candle volumes are rounded to it), None if not listed."""
        meta = self._markets.get(symbol)
        return meta.lot_size if meta is not None else None

    # ================================================================== tickers & funding

    async def get_tickers(self) -> list[Ticker]:
        (perp, perp_at), (spot, spot_at) = await asyncio.gather(
            self._info(META_AND_CTXS, INFO_WEIGHT), self._info(SPOT_META_AND_CTXS, INFO_WEIGHT)
        )
        perp_ctxs = parse.perp_contexts(perp)
        self._store_funding(perp_ctxs, perp_at)
        perps, bad_perps = parse.tickers_from_contexts(
            perp_ctxs, self._symbols, MarketType.PERP, perp_at
        )
        spot_ctxs, bad_ctxs = parse.spot_contexts(spot)
        spots, bad_spots = parse.tickers_from_contexts(
            spot_ctxs, self._symbols, MarketType.SPOT, spot_at
        )
        bad = bad_perps + bad_ctxs + bad_spots
        if bad:
            self._note_parse_errors(bad, "ticker rows did not parse")
        return perps + spots

    async def get_funding(self, symbol: str) -> FundingRate:
        ref = self._ref(symbol)
        if ref.market_type != MarketType.PERP:
            raise ValueError(f"{ref.symbol} is a spot market: only perps have funding")
        cache = self._funding
        if cache is None or self.transport.monotonic() - cache.monotonic >= FUNDING_CACHE_S:
            perp, perp_at = await self._info(META_AND_CTXS, INFO_WEIGHT)
            self._remember_funding(perp, perp_at)
            cache = self._funding
        coin = str(ref.venue_key)
        if cache is None or coin not in cache.rates:
            raise VenueDataError(f"no funding for {ref.symbol}", field="funding", venue=VENUE)
        return parse.funding_rate(ref.symbol, cache.rates[coin], cache.received_at)

    def _remember_funding(self, perp_payload: object, received_at: datetime) -> None:
        try:
            ctxs = parse.perp_contexts(perp_payload)
        except VenueDataError as exc:
            self._note_parse_errors(1, describe_error(exc))
            return
        self._store_funding(ctxs, received_at)

    def _store_funding(self, ctxs: Mapping[str, Mapping[str, Any]], received_at: datetime) -> None:
        # Raw values: get_funding parses (and validates) only the one it is asked for.
        rates = {coin: ctx.get("funding") for coin, ctx in ctxs.items()}
        self._funding = _FundingCache(rates, received_at, self.transport.monotonic())

    async def _info(self, body: Mapping[str, Any], weight: int) -> tuple[Any, datetime]:
        """One ``POST /info``: the parsed body and the time it arrived."""
        data, _headers = await self._rest.post(INFO_PATH, json_body=dict(body), weight=weight)
        return data, self.transport.clock()

    # ================================================================== candles (REST)

    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be a whole number from 1 to 1000")
        tf = Timeframe(timeframe)
        ref = self._ref(symbol)
        tf_ms = TIMEFRAME_SECONDS[tf] * 1000
        # candleSnapshot returns every bar that OVERLAPS [startTime, endTime] (endTime
        # inclusive, observed 2026-10-10), so the bounds are adjusted to "open_time < end".
        end_ms = _to_ms(end) - 1 if end is not None else _to_ms(self.transport.clock()) + tf_ms
        start_ms = end_ms - (limit + 1) * tf_ms
        if start is not None:
            start_ms = max(start_ms, _to_ms(start))
        rows = await self._fetch_candle_rows(ref, tf, start_ms, end_ms, limit)
        low = _to_ms(start) if start is not None else None
        kept = sorted(
            t for t in rows if (low is None or t >= low) and (end is None or t <= end_ms)
        )[-limit:]
        if end is None and kept:
            # Without an end, the newest bar is the venue's current one: it proves the venue
            # clock is at least its open time (a bar the venue has not started is never sent).
            self._venue_clock.observe(ms_to_dt(kept[-1]))
        flags = closed_flags([ms_to_dt(t) for t in kept], tf, self._venue_clock.now())
        lot = self._lot_size(ref.symbol)
        candles: list[Candle] = []
        bad = 0
        for open_ms, closed in zip(kept, flags, strict=True):
            try:
                candles.append(
                    parse.parse_candle(rows[open_ms], ref.symbol, tf, closed=closed, lot_size=lot)
                )
            except ValueError:
                bad += 1
        if bad:
            self._note_parse_errors(bad, "candles did not parse")
        return candles

    async def _fetch_candle_rows(
        self, ref: MarketRef, tf: Timeframe, start_ms: int, end_ms: int, limit: int
    ) -> dict[int, dict[str, Any]]:
        """Raw candle rows by open time (ms). One request normally; more only if a response
        looks capped at the documented 500 (then page forward from its newest bar)."""
        tf_ms = TIMEFRAME_SECONDS[tf] * 1000
        rows: dict[int, dict[str, Any]] = {}
        cursor = start_ms
        bad = 0
        for _page in range(MAX_CANDLE_PAGES):
            if cursor > end_ms:
                break
            expected = min(limit + 2, (end_ms - cursor) // tf_ms + 2)
            body = {
                "type": "candleSnapshot",
                "req": {
                    "coin": ref.venue_key,
                    "interval": INTERVALS[tf],
                    "startTime": cursor,
                    "endTime": end_ms,
                },
            }
            try:
                data, _received_at = await self._info(
                    body, INFO_WEIGHT + expected // CANDLES_PER_EXTRA_WEIGHT
                )
            except VenueDataError:
                data = None  # a body that is not JSON: handled like any other unusable answer
            if not isinstance(data, list):
                # The chart API answers 503 for VenueUnavailable (contract §9.5, §10.3); a
                # response it cannot use is "not available right now", never a 500.
                raise VenueUnavailable("unexpected candleSnapshot response", venue=VENUE)
            newest = None
            for raw in data:
                try:
                    open_ms = parse.candle_open_ms(raw)
                except (VenueDataError, AttributeError):
                    bad += 1
                    continue
                rows[open_ms] = raw
                newest = open_ms if newest is None else max(newest, open_ms)
            if len(data) < CANDLE_PAGE_HINT or newest is None or newest + tf_ms <= cursor:
                break
            cursor = newest + tf_ms
        if bad:
            self._note_parse_errors(bad, "candles did not parse")
        return rows

    # ================================================================== streams

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
            raise ValueError("depth must be a whole number of at least 1")
        ref = self._ref(symbol)
        coin = str(ref.venue_key)
        sid: StreamId = ("l2Book", coin, None)
        stream = self._streams.get(sid)
        if isinstance(stream, _BookStream):
            stream.handler, stream.depth = on_book, depth  # one handler per stream
        else:
            # No nSigFigs: full precision, at most 20 levels a side (contract §8.1).
            sub = {"type": "l2Book", "coin": coin}
            self._streams[sid] = _BookStream(ref.symbol, sub, on_book, depth)
        await self._send_subscribe(sid)

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        ref = self._ref(symbol)
        coin = str(ref.venue_key)
        sid: StreamId = ("trades", coin, None)
        stream = self._streams.get(sid)
        if isinstance(stream, _TradeStream):
            stream.handler = on_trade
        else:
            sub = {"type": "trades", "coin": coin}
            self._streams[sid] = _TradeStream(ref.symbol, sub, on_trade)
        await self._send_subscribe(sid)

    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        tf = Timeframe(timeframe)
        ref = self._ref(symbol)
        coin, interval = str(ref.venue_key), INTERVALS[tf]
        sid: StreamId = ("candle", coin, interval)
        stream = self._streams.get(sid)
        if isinstance(stream, _CandleStream):
            stream.handler = on_candle
        else:
            sub = {"type": "candle", "coin": coin, "interval": interval}
            self._streams[sid] = _CandleStream(ref.symbol, tf, sub, on_candle)
        await self._send_subscribe(sid)

    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        check_stream_args(channel, timeframe)
        try:
            canonical = normalize_symbol(symbol)
        except ValueError:
            raise UnknownSymbolError(VENUE, symbol) from None
        kind = {"book": _BookStream, "trades": _TradeStream, "candles": _CandleStream}[channel]
        tf = Timeframe(timeframe) if timeframe is not None else None
        for sid, stream in list(self._streams.items()):
            if not isinstance(stream, kind) or stream.symbol != canonical:
                continue
            if isinstance(stream, _CandleStream) and stream.timeframe != tf:
                continue
            # The stored subscription object, not the symbol map: the venue needs the exact
            # object it was subscribed with, even if the market vanished from a later refresh.
            del self._streams[sid]
            if sid in self._sent:
                self._sent.discard(sid)
                await self._send({"method": "unsubscribe", "subscription": stream.subscription})

    async def _send_subscribe(self, sid: StreamId) -> None:
        """Subscribe now if a socket is open; otherwise ``_on_open`` will (rule 3: subscriptions
        are accepted while disconnected)."""
        if self._link is None or sid in self._sent:
            return
        self._sent.add(sid)  # before the await: _on_open must not send it a second time
        generation = self._generation
        sent = await self._send(
            {"method": "subscribe", "subscription": self._streams[sid].subscription}
        )
        if not sent and generation == self._generation:
            self._sent.discard(sid)

    async def _send(self, message: dict[str, Any]) -> bool:
        if self._link is None:
            return False
        try:
            await self._link.send_json(message)
        except VenueUnavailable:
            return False  # no socket right now: the next _on_open re-sends the registry
        return True

    async def _on_open(self) -> None:
        """After every (re)connect: every book restarts its sync, then every stream is
        subscribed again. Raising here (the socket died) makes the link reconnect."""
        self._generation += 1
        self._sent.clear()
        self._restart_streams()
        for sid, stream in list(self._streams.items()):
            # Re-checked on every turn: the hub may unsubscribe while this loop awaits a send.
            if self._streams.get(sid) is not stream or sid in self._sent or self._link is None:
                continue
            if not self._still_listed(sid, stream):
                # Hyperliquid drops the WHOLE socket, without a word, when a subscription
                # names a coin it does not know (observed 2026-10-10). Re-sending a vanished
                # market after every reconnect would take every other stream down with it,
                # in a loop. It stays registered and resumes if the market comes back.
                self._log.warning(
                    f"unlisted:{sid}",
                    "hyperliquid: %s is no longer listed; its %s stream is not re-subscribed",
                    stream.symbol,
                    sid[0],
                )
                continue
            self._sent.add(sid)
            await self._link.send_json({"method": "subscribe", "subscription": stream.subscription})

    def _restart_streams(self) -> None:
        """A new (or no) connection: every stream starts over, and the hub drops the books
        published on the old one (they are not live any more)."""
        for stream in self._streams.values():
            stream.restart()
            if isinstance(stream, _BookStream):
                self.book_reset(stream.symbol)

    def _still_listed(self, sid: StreamId, stream: _Stream) -> bool:
        """The stream's market is in the current symbol map, under the same coin."""
        try:
            return self._symbols.ref(stream.symbol).venue_key == sid[1]
        except UnknownSymbolError:
            return False

    async def _on_text(self, text: str) -> None:
        if text.strip() != GREETING:  # the greeting is expected: heard (by the link), ignored
            self._log.warning("text-frame", "hyperliquid: unexpected text frame %r", text[:80])

    async def _on_message(self, message: Any, received_at: datetime) -> None:
        if not isinstance(message, dict):
            self._note_parse_errors(1, "a frame that is not an object")
            return
        channel = message.get("channel")
        data = message.get("data")
        if channel == "l2Book":
            await self._on_book(data, received_at)
        elif channel == "trades":
            await self._on_trades(data)
        elif channel == "candle":
            for raw in data if isinstance(data, list) else [data]:
                await self._on_candle(raw)
        elif channel == "error":
            text = short_text(data, 200)
            self.stats.last_error = f"venue error: {text}"
            self.stats.last_error_at = self.transport.clock()
            self._log.warning("venue-error", "hyperliquid: venue error %s", text)
        # subscriptionResponse (the ack) and anything else: nothing to do.

    async def _on_book(self, data: Any, received_at: datetime) -> None:
        try:
            coin = data["coin"]
            stream = self._streams.get(("l2Book", coin, None))
            if not isinstance(stream, _BookStream):
                return  # unsubscribed meanwhile: a late frame
            ts = ms_to_dt(data["time"])
            bids, asks = parse.book_levels(data["levels"])
            # Every push is a FULL snapshot: replace, never merge.
            stream.book.replace(bids, asks)
        except (KeyError, TypeError, ValueError) as exc:  # VenueDataError is a ValueError
            self._note_parse_errors(1, f"l2Book: {describe_error(exc)}")
            return
        self._venue_clock.observe(ts)
        if stream.hold_until is not None:
            if self.transport.monotonic() < stream.hold_until:
                return  # resting after repeated bad snapshots (ResyncGuard)
            stream.hold_until = None
        try:
            book = stream.book.build(
                venue=VENUE,
                symbol=stream.symbol,
                depth=stream.depth,
                ts=ts,
                received_at=received_at,
                seq=None,  # Hyperliquid has no sequence numbers
            )
        except BookOutOfSync as exc:
            self._bad_snapshot(stream, exc)
            return
        await stream.handler(book)

    def _bad_snapshot(self, stream: _BookStream, exc: BookOutOfSync) -> None:
        """A snapshot that is not a possible book (crossed, locked): dropped, never published.
        The next snapshot replaces it; the ResyncGuard decides whether to wait first."""
        symbol = stream.symbol
        self.stats.resyncs[symbol] = self.stats.resyncs.get(symbol, 0) + 1
        self.stats.last_error = short_text(str(exc))
        self.stats.last_error_at = self.transport.clock()
        self._log.warning(f"bad-book:{symbol}", "hyperliquid: %s; snapshot dropped", exc)
        stream.book.clear()
        self.book_reset(symbol)  # the last good snapshot is no longer the venue's state
        wait = self._resync_guard.may_resync(symbol)
        if wait <= 0:
            self._resync_guard.note_resync(symbol)
        else:
            stream.hold_until = self.transport.monotonic() + wait

    async def _on_trades(self, data: Any) -> None:
        if not isinstance(data, list):
            self._note_parse_errors(1, "trades: expected a list")
            return
        # Oldest first. A message is already in time order (observed); the stable sort only
        # guards against a future change, and keeps the venue's order within one time.
        rows: list[tuple[tuple[int, int], dict[str, Any]]] = []
        for raw in data:
            try:
                rows.append((parse.trade_key(raw), raw))
            except (AttributeError, ValueError):
                self._note_parse_errors(1, "trades: a trade without time/tid")
        rows.sort(key=lambda row: row[0][0])
        for key, raw in rows:
            coin = raw.get("coin")
            stream = self._streams.get(("trades", coin, None)) if isinstance(coin, str) else None
            if not isinstance(stream, _TradeStream) or key in stream.seen:
                continue  # unsubscribed, or already published (the subscribe replay)
            try:
                trade = parse.parse_trade(raw, stream.symbol)
            except ValueError as exc:
                self._note_parse_errors(1, f"trades: {describe_error(exc)}")
                continue
            stream.remember(key)
            self._venue_clock.observe(trade.ts)
            await stream.handler(trade)

    async def _on_candle(self, raw: Any) -> None:
        try:
            stream = self._streams.get(("candle", raw["s"], raw["i"]))
            if not isinstance(stream, _CandleStream):
                return
            candle = parse.parse_candle(
                raw,
                stream.symbol,
                stream.timeframe,
                closed=False,
                lot_size=self._lot_size(stream.symbol),
            )
        except (KeyError, TypeError, ValueError) as exc:
            self._note_parse_errors(1, f"candle: {describe_error(exc)}")
            return
        # Only the OPEN time feeds the venue clock: "T" is the bar's scheduled end, and
        # observing it would make the forming bar look closed (D-062 never closes by clock).
        self._venue_clock.observe(candle.open_time)
        previous = stream.last
        if previous is not None and candle.open_time < previous.open_time:
            return  # an update for an older bar after a newer one: never re-open a bar
        if previous is not None and candle.open_time > previous.open_time and not stream.stale:
            # The venue's first update of a later bar closes the previous one, exactly once.
            await stream.handler(previous.evolve(closed=True))
        stream.last = candle
        stream.stale = False
        await stream.handler(candle)

    # ================================================================== helpers

    def _note_parse_errors(self, count: int, what: str) -> None:
        self.stats.parse_errors += count
        self.stats.last_error = short_text(f"parse: {what}")
        self.stats.last_error_at = self.transport.clock()
        # One throttle key per kind ("l2Book", "trades", ...), not per message text: the text
        # varies, and a key per text would let the throttle's table grow without bound.
        kind = what.split(":", 1)[0][:30]
        self._log.warning(f"parse:{kind}", "hyperliquid: %d %s", count, what)
