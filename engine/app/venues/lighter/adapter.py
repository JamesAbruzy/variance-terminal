"""Lighter read-only market data adapter (Phase 2 contract §8.2; docs/venues/lighter.md).

What it does:
- REST (``mainnet.zklighter.elliot.ai``): the venue clock (``GET /``), the markets
  (``orderBookDetails``) and candle history (``candles``), from half of the account tier's
  budget (D-064, D-078): on Standard 30 requests a minute (each costs 1), on Premium 12,000
  weight a minute (each costs 300). ``LIGHTER_ACCOUNT_TIER`` picks the tier.
- ONE WebSocket link (``/stream``, named "ws"): ``market_stats/all`` and
  ``spot_market_stats/all`` (they feed ``get_tickers`` and ``get_funding``), then the books,
  trades and candles the hub asks for. The link pings ``{"type":"ping"}`` every 2.5 s and
  measures latency from the pong (D-058).

Books: a full snapshot on subscribe, then changed levels about every 50 ms. Every update's
``begin_nonce`` must equal the previous message's ``nonce``; on a gap (or a crossed result)
the book is resynced by unsubscribing and subscribing again, paced by ``ResyncGuard``.
Nothing is published while a book is syncing.

Message pacing (D-125): every client message this adapter sends on its connection (subscribes,
unsubscribes, resync pairs, the re-subscribes after a reconnect, pongs) goes through one
``MessagePacer``: at most 150 in any 60 s, below Lighter's 200 a minute per connection. The
link's own pings (24 a minute) are not paced and fit in the rest. Two rules keep the pacing
from hurting the socket:

- the socket's reader task never waits for the pacer (a reader that stops reading makes the
  link think the socket died): a resync that cannot go now is postponed to the maintenance
  loop, and a pong is sent from its own small task;
- after a reconnect, the re-subscribes that fit the window go out at once (in batches of 20);
  the rest go out from a background task as the window frees, each one skipped if its stream
  was dropped meanwhile.

Read-only: no keys, no private channels. Trading and account calls come from
``ReadOnlyTradingMixin``, and ``place_order`` stays the base class's gated method, which the
factory's missing trading permit refuses before any I/O.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import Any, ClassVar

from app.core.config import Settings
from app.domain.enums import TIMEFRAME_SECONDS, AdapterStatus, MarketType, Side, Timeframe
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
from app.venues.common.backoff import Backoff
from app.venues.common.book import ResyncGuard
from app.venues.common.budget import WeightBudget
from app.venues.common.candles import VenueClock, bar_open, closed_flags, resample
from app.venues.common.jsonparse import EPOCH, ms_to_dt, us_to_dt
from app.venues.common.link import WsLink, describe_error
from app.venues.common.logthrottle import ThrottledLog
from app.venues.common.pacer import MessagePacer
from app.venues.common.readonly import ReadOnlyTradingMixin
from app.venues.common.rest import RestClient
from app.venues.common.symbol_map import SymbolMap
from app.venues.common.transport import Transport
from app.venues.errors import (
    BookOutOfSync,
    VenueDataError,
    VenueUnavailable,
    short_text,
)
from app.venues.lighter.constants import (
    APP_PING,
    CANDLES_PATH,
    CANDLES_PER_REQUEST,
    CLIENT_MESSAGE_WINDOW_S,
    CONNECT_TIMEOUT_S,
    CONTROL_MESSAGES_PER_MIN,
    LIGHTER_CLIENT_MESSAGES_PER_MIN,
    MAINTENANCE_INTERVAL_S,
    MARKETS_PATH,
    NATIVE_RESOLUTIONS,
    PONG_REPLY,
    RESAMPLED,
    REST_BUDGETS,
    REST_URL,
    SEED_RETRY_BASE_S,
    SEED_RETRY_CAP_S,
    SNAPSHOT_TIMEOUT_S,
    STATS_FIELDS,
    STATS_SILENT_S,
    STATUS_PATH,
    SUBSCRIBE_BATCH,
    SUBSCRIBE_BATCH_PAUSE_S,
    TICKER_CHANNELS,
    TICKER_POLL_INTERVAL_S,
    VENUE,
    WS_URL,
)
from app.venues.lighter.parse import (
    LighterMarket,
    candle_rows,
    channel_market_id,
    channel_parts,
    newest_by_time,
    parse_candle,
    parse_levels,
    parse_markets,
    parse_stats,
    parse_status,
    parse_trade,
    require_dict,
    require_int,
    trade_order_key,
)
from app.venues.lighter.streams import (
    BookSync,
    CandleStream,
    NativeCandles,
    ResampledCandles,
    TradeStream,
)

logger = logging.getLogger(__name__)

# Errors a venue row or message can raise while being parsed (pydantic's ValidationError is a
# ValueError too). Such a row is skipped and counted; it never stops the stream.
PARSE_ERRORS = (VenueDataError, ValueError, KeyError, TypeError)


def _is_pong(message: Any) -> bool:
    return isinstance(message, dict) and message.get("type") == "pong"


class LighterAdapter(ReadOnlyTradingMixin, VenueAdapter):
    venue_id = VENUE
    status = AdapterStatus.READ_ONLY
    ticker_poll_interval_s: ClassVar[float] = TICKER_POLL_INTERVAL_S
    control_messages_per_min: ClassVar[int | None] = CONTROL_MESSAGES_PER_MIN
    # Timings as attributes so tests can shorten them on an instance.
    connect_timeout_s: float = CONNECT_TIMEOUT_S
    snapshot_timeout_s: float = SNAPSHOT_TIMEOUT_S
    maintenance_interval_s: float = MAINTENANCE_INTERVAL_S
    stats_silent_s: float = STATS_SILENT_S

    def __init__(
        self,
        settings: Settings,
        account: str = MAIN_ACCOUNT,
        *,
        trading_permit: TradingPermit | None = None,
        transport: Transport | None = None,
    ) -> None:
        super().__init__(settings, account, trading_permit=trading_permit, transport=transport)
        mono = self.transport.monotonic
        # Half of the account tier's REST budget (D-078); the unit is shown with the budget.
        budget = REST_BUDGETS[settings.lighter_account_tier]
        self._request_weight = budget.request_weight
        self.rest_budget_unit = budget.unit
        # No I/O here: the REST client opens its connection on first use.
        self._budget = WeightBudget(budget.limit, monotonic=mono, venue=VENUE)
        self._rest = RestClient(
            venue_id=VENUE, base_url=REST_URL, budget=self._budget, transport=self.transport
        )
        self._clock = VenueClock(monotonic=mono)
        self._log = ThrottledLog(logger, monotonic=mono)
        self._guard = ResyncGuard(monotonic=mono, label=VENUE.value)
        # Tests may set a faster Backoff before connect(); None = the link's default.
        self.link_backoff: Backoff | None = None
        self._link: WsLink | None = None
        self._maintenance: asyncio.Task[None] | None = None
        self._seed_tasks: dict[tuple[int, Timeframe], asyncio.Task[None]] = {}
        self._channel_lock: asyncio.Lock | None = None  # created inside the event loop
        self._active_channels: set[str] = set()  # subscribed on the CURRENT connection
        # Every client message on the current connection (D-125); reset by each _on_open.
        self.pacer = MessagePacer(
            LIGHTER_CLIENT_MESSAGES_PER_MIN, CLIENT_MESSAGE_WINDOW_S, monotonic=mono
        )
        # Re-subscribes that did not fit the window right after a reconnect, and pongs: both
        # wait for the pacer in their own tasks, never in the socket's reader.
        self._later: asyncio.Task[None] | None = None
        self._pong_tasks: set[asyncio.Task[None]] = set()
        # +1 on every _on_open: tells the delayed sends which connection they were meant for
        # (the WsLink object stays the same across reconnects).
        self._connection = 0
        # Markets (rebuilt by get_markets).
        self._symbols = SymbolMap.build(VENUE, [])
        self._markets: dict[str, LighterMarket] = {}  # by canonical symbol
        self._by_id: dict[int, LighterMarket] = {}
        self._warned_invalid: set[str] = set()
        # Subscriptions: they survive disconnects and are re-sent after every reconnect.
        self._books: dict[int, BookSync] = {}  # by market_id
        self._trades: dict[int, TradeStream] = {}
        self._candles: dict[tuple[int, Timeframe], CandleStream] = {}
        # The ticker cache fed by market_stats/all and spot_market_stats/all.
        self._stats_rows: dict[int, tuple[dict[str, Any], datetime]] = {}  # raw row, venue time
        self._tickers: dict[int, Ticker] = {}
        # Monotonic time of the latest frame per ticker channel ("market_stats",
        # "spot_market_stats") on the current connection: the cache is served only while live.
        self._stats_heard: dict[str, float] = {}
        # Message "type" -> handler. "connected", "unsubscribed" and "pong" need nothing:
        # every frame already counts as heard (the link records it).
        self._routes: dict[str, Callable[[dict[str, Any], datetime], Awaitable[None]]] = {
            "subscribed/order_book": self._on_book,
            "update/order_book": self._on_book,
            "subscribed/trade": self._on_trades,
            "update/trade": self._on_trades,
            "subscribed/candle": self._on_candles,
            "update/candle": self._on_candles,
            "subscribed/market_stats": self._on_stats,
            "update/market_stats": self._on_stats,
            "subscribed/spot_market_stats": self._on_stats,
            "update/spot_market_stats": self._on_stats,
            "ping": self._on_server_ping,
            "shutdown": self._on_shutdown,
        }

    # ================================================================== lifecycle

    async def connect(self) -> None:
        """Read the venue clock and the markets, open the link and wait (up to 15 s) for its
        first connection. Raises VenueUnavailable / VenueRateLimited on failure. Safe to call
        again after ``close()``."""
        await self._stop_runtime()
        status, _headers = await self._rest.get(STATUS_PATH, weight=self._request_weight)
        self._clock.observe(parse_status(status))
        await self.get_markets()
        link = WsLink(
            name="ws",
            url=WS_URL,
            venue_id=VENUE,
            transport=self.transport,
            on_message=self._on_message,
            on_open=self._on_open,
            app_ping=APP_PING,
            is_pong=_is_pong,
            backoff=self.link_backoff,
        )
        self._link = link
        self.register_link(link.health)
        await link.start()
        self._maintenance = asyncio.create_task(self._maintain(), name="lighter-maintenance")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.connect_timeout_s
        while not link.health.connected:
            if loop.time() >= deadline:
                reason = link.health.last_error
                await self._stop_runtime()
                detail = f" ({reason})" if reason else ""
                raise VenueUnavailable(
                    f"WebSocket did not connect within {self.connect_timeout_s:g} s{detail}",
                    venue=VENUE,
                )
            await asyncio.sleep(0.02)

    async def close(self) -> None:
        """Stop the link, the background tasks and the HTTP client. Idempotent. The
        subscription registry is kept, so a later ``connect()`` re-sends it."""
        await self._stop_runtime()
        await self._rest.aclose()

    async def _stop_runtime(self) -> None:
        tasks = [
            task
            for task in (
                self._maintenance,
                self._later,
                *self._seed_tasks.values(),
                *self._pong_tasks,
            )
            if task
        ]
        self._maintenance = None
        self._later = None
        self._seed_tasks.clear()
        self._pong_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1.0)
        if self._link is not None:
            await self._link.stop()

    def _link_up(self) -> bool:
        return self._link is not None and self._link.health.connected

    def _lock(self) -> asyncio.Lock:
        if self._channel_lock is None:
            self._channel_lock = asyncio.Lock()
        return self._channel_lock

    # ================================================================== markets

    async def get_markets(self) -> list[MarketMeta]:
        body, _headers = await self._rest.get(
            MARKETS_PATH, params={"filter": "all"}, weight=self._request_weight
        )
        parsed = parse_markets(body)
        for name, reason in parsed.invalid:
            if name not in self._warned_invalid:  # once per market, not every 5 minutes
                self._warned_invalid.add(name)
                logger.warning("lighter: market %s skipped (%s)", short_text(name, 40), reason)
        if parsed.excluded:
            logger.debug(
                "lighter: %d markets left out (inactive, hidden, ...)", len(parsed.excluded)
            )
        symbols = SymbolMap.build(
            VENUE, [market.ref for market in parsed.markets], bases=self._settings.market_data_bases
        )
        kept = [market for market in parsed.markets if market.symbol in symbols]
        self._symbols = symbols
        self._markets = {market.symbol: market for market in kept}
        self._by_id = {market.market_id: market for market in kept}
        # Streams keep the newest metadata (decimals can change on a refresh).
        for stream in self._all_streams():
            fresh = self._by_id.get(stream.market.market_id)
            if fresh is not None and fresh.symbol == stream.market.symbol:
                stream.market = fresh
        for market_id in list(self._stats_rows):
            self._parse_ticker(market_id)
        return [market.meta for market in kept]

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        return self._market(symbol).meta

    def to_venue_symbol(self, symbol: str) -> str:
        return self._symbols.ref(symbol).venue_symbol

    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        return self._symbols.from_venue(venue_symbol, market_type)

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        return self._budget.snapshot(VENUE, self.transport.clock())

    def _market(self, symbol: str) -> LighterMarket:
        """The market for a canonical symbol; UnknownSymbolError if it is not in the map."""
        return self._markets[self._symbols.ref(symbol).symbol]

    def _all_streams(self) -> list[BookSync | TradeStream | CandleStream]:
        return [*self._books.values(), *self._trades.values(), *self._candles.values()]

    # ================================================================== tickers & funding

    async def get_tickers(self) -> list[Ticker]:
        """Every listed market with a ``market_stats`` row (served from the stream's cache).

        The cache is only as live as its stream, so it is never served from a dead feed:
        VenueUnavailable while the WebSocket is down, and a channel (perps, spot) that has
        sent nothing for ``stats_silent_s`` contributes no rows (both silent: VenueUnavailable).
        """
        self._require_link("tickers")
        live = {kind for kind in (MarketType.PERP, MarketType.SPOT) if self._stats_live(kind)}
        if not live and self._stats_heard:
            raise VenueUnavailable(
                f"no market_stats update for {self.stats_silent_s:g} s", venue=VENUE
            )
        return [
            self._tickers[market.market_id]
            for market in self._markets.values()
            if market.market_id in self._tickers and market.market_type in live
        ]

    async def get_funding(self, symbol: str) -> FundingRate:
        market = self._market(symbol)
        if market.market_type == MarketType.SPOT:
            raise ValueError(f"{market.symbol} is a spot market: only perps have funding")
        self._require_link("funding")
        ticker = self._tickers.get(market.market_id)
        if ticker is None or ticker.funding is None or not self._stats_live(MarketType.PERP):
            raise VenueDataError(
                f"no live market_stats funding for {market.symbol}",
                field="market_stats",
                venue=VENUE,
            )
        return ticker.funding

    def _require_link(self, what: str) -> None:
        if not self._link_up():
            raise VenueUnavailable(f"the WebSocket that feeds {what} is not connected", venue=VENUE)

    def _stats_live(self, kind: MarketType) -> bool:
        """The ticker channel of this market type sent something on THIS connection, less
        than ``stats_silent_s`` ago (perps update about every second, observed 2026-10-10)."""
        heard = self._stats_heard.get(STATS_FIELDS[kind])
        return heard is not None and self.transport.monotonic() - heard < self.stats_silent_s

    def _clear_stats(self) -> None:
        """Forget the ticker cache (a new connection re-sends every market's row)."""
        self._stats_rows.clear()
        self._tickers.clear()
        self._stats_heard.clear()

    # ================================================================== subscriptions

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        if depth < 1:
            raise ValueError("depth must be at least 1")
        market = self._market(symbol)
        existing = self._books.get(market.market_id)
        if existing is not None:
            existing.handler, existing.depth = on_book, depth  # one handler per stream
            return
        sync = BookSync(market=market, depth=depth, handler=on_book)
        sync.waiting_since = self.transport.monotonic()
        self._books[market.market_id] = sync
        await self._want(sync.channel)

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        market = self._market(symbol)
        existing = self._trades.get(market.market_id)
        if existing is not None:
            existing.handler = on_trade
            return
        stream = TradeStream(market=market, handler=on_trade)
        self._trades[market.market_id] = stream
        await self._want(stream.channel)

    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        market = self._market(symbol)
        tf = Timeframe(timeframe)
        key = (market.market_id, tf)
        existing = self._candles.get(key)
        if existing is not None:
            existing.handler = on_candle
            return
        stream: CandleStream
        if tf in RESAMPLED:
            stream = ResampledCandles(market=market, timeframe=tf, handler=on_candle)
        else:
            stream = NativeCandles(market=market, timeframe=tf, handler=on_candle)
        self._candles[key] = stream
        await self._want(stream.channel)
        if isinstance(stream, ResampledCandles):
            self._start_seed(stream)

    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        check_stream_args(channel, timeframe)
        canonical = normalize_symbol(symbol)
        released: str | None = None
        if channel == "book":
            for market_id, sync in list(self._books.items()):
                if sync.market.symbol == canonical:
                    del self._books[market_id]
                    released = sync.channel
        elif channel == "trades":
            for market_id, stream in list(self._trades.items()):
                if stream.market.symbol == canonical:
                    del self._trades[market_id]
                    released = stream.channel
        else:  # "candles": check_stream_args made sure a timeframe was given
            wanted_tf = Timeframe(timeframe) if timeframe is not None else None
            for key, candles in list(self._candles.items()):
                if candles.market.symbol == canonical and key[1] == wanted_tf:
                    del self._candles[key]
                    seed = self._seed_tasks.pop(key, None)
                    if seed is not None:
                        seed.cancel()
                    released = candles.channel
        if released is not None and not self._in_use(released):
            await self._release(released)

    def _in_use(self, channel: str) -> bool:
        return channel in self._ticker_channels() or any(
            s.channel == channel for s in self._all_streams()
        )

    def _ticker_channels(self) -> tuple[str, ...]:
        """``market_stats/all`` and ``spot_market_stats/all``; when MARKET_DATA_BASES narrows
        the markets (D-151), one ``market_stats/{id}`` or ``spot_market_stats/{id}`` per listed
        market instead, so the venue sends only those markets' rows."""
        if not self._settings.market_data_bases:
            return TICKER_CHANNELS
        return tuple(
            f"{'spot_market_stats' if market.market_type == MarketType.SPOT else 'market_stats'}"
            f"/{market_id}"
            for market_id, market in sorted(self._by_id.items())
        )

    async def _want(self, channel: str) -> None:
        """Subscribe ``channel`` on the current connection unless it already is.

        While the link is down (or still opening) nothing is sent: ``_on_open`` subscribes
        every registered stream on each (re)connect. Paced (D-125): the call waits for room
        in the window WITHOUT holding the channel lock (an unsubscribe or a resync must never
        queue behind a minute-long wait), then decides under the lock. It sends nothing when
        the stream was dropped meanwhile."""

        def needed() -> bool:
            return self._in_use(channel) and channel not in self._active_channels

        while True:
            if not self._link_up() or not await self.pacer.wait_for_room(needed):
                return
            async with self._lock():
                if channel in self._active_channels or not self._link_up():
                    return
                if not self._in_use(channel):
                    return  # dropped while waiting: never sent
                if not self.pacer.try_acquire():
                    continue  # another message took the free slot first: wait again
                if await self._send({"type": "subscribe", "channel": channel}):
                    self._active_channels.add(channel)
                return

    async def _release(self, channel: str) -> None:
        """Unsubscribe ``channel`` if nothing uses it any more (paced like ``_want``)."""

        def needed() -> bool:
            return not self._in_use(channel) and channel in self._active_channels

        while True:
            if self._link_up() and not await self.pacer.wait_for_room(needed):
                return  # wanted again (or already gone) meanwhile: nothing to send
            async with self._lock():
                if channel not in self._active_channels:
                    return
                if not self._link_up():
                    # Nothing can be sent; the next on_open subscribes only what is wanted.
                    self._active_channels.discard(channel)
                    return
                if self._in_use(channel):
                    return  # wanted again: the venue keeps serving it, it stays active
                if not self.pacer.try_acquire():
                    continue
                self._active_channels.discard(channel)
                await self._send({"type": "unsubscribe", "channel": channel})
                return

    async def _send(
        self, message: dict[str, Any], still_needed: Callable[[], bool] | None = None
    ) -> bool:
        """Send one message (D-125).

        ``still_needed``: when given, the message waits for the pacer and is dropped (False)
        if it is no longer needed by the time it would go. When None, the caller has already
        taken its slot with ``pacer.try_acquire`` and the message goes at once. False also when
        the socket is gone (the next on_open re-sends what is still wanted)."""
        link = self._link
        if link is None:
            return False
        if still_needed is not None and not await self.pacer.acquire(still_needed):
            return False
        try:
            await link.send_json(message)
        except VenueUnavailable:
            return False
        return True

    def _channel_wanted(self, channel: str) -> bool:
        return self._in_use(channel)

    async def _on_open(self) -> None:
        """After every (re)connect: the ticker channels first, then every registered stream.

        Every book restarts its sync from scratch. Sent in batches: Lighter allows 50
        client messages in flight per connection. The pacer starts empty (the venue counts
        per connection); whatever does not fit it now is sent later by ``_subscribe_later``,
        so ``connected`` never waits a minute for the window."""
        link = self._link
        if link is None:
            return
        if self._later is not None:
            self._later.cancel()  # it belonged to the previous connection
            self._later = None
        self._connection += 1
        connection = self._connection
        later: list[str] = []
        async with self._lock():
            self._active_channels.clear()
            self.pacer.reset()
            # The ticker cache describes the OLD connection: anything could have changed while
            # we were away. The market_stats subscribe answer below lists every market again.
            self._clear_stats()
            now = self.transport.monotonic()
            for sync in self._books.values():
                sync.restart(now)
                sync.resync_at = None
                self.book_reset(sync.market.symbol)
            for stream in self._candles.values():
                # Updates may have been missed while disconnected: a bar seen before the gap
                # must never be published as closed with those values (D-062).
                stream.restart()
            channels: list[str] = list(self._ticker_channels())
            for stream in self._all_streams():
                if stream.channel not in channels:
                    channels.append(stream.channel)
            sent = 0
            for index, channel in enumerate(channels):
                if not self._channel_wanted(channel):
                    continue
                if not self.pacer.try_acquire():
                    later = channels[index:]  # the window is full: the rest go out later
                    break
                if sent and sent % SUBSCRIBE_BATCH == 0:
                    await asyncio.sleep(SUBSCRIBE_BATCH_PAUSE_S)
                # A failure here ends this connection; the link reconnects and calls us again.
                await link.send_json({"type": "subscribe", "channel": channel})
                sent += 1
                self._active_channels.add(channel)
        if later:
            self._log.warning(
                "pacer:reconnect",
                "lighter: %d re-subscribes wait for the message pace (150 a minute)",
                len(later),
            )
            self._later = asyncio.create_task(
                self._subscribe_later(connection, later), name="lighter-resubscribe"
            )
        for stream in self._candles.values():
            if isinstance(stream, ResampledCandles):
                self._start_seed(stream)  # days may have rolled over while we were away

    async def _subscribe_later(self, connection: int, channels: list[str]) -> None:
        """The re-subscribes that did not fit the window right after a reconnect: each one
        waits for room in the window (holding no lock), and is skipped if its stream was
        dropped (or the connection changed) by the time it would go. Still in batches of 20
        with a pause between them."""

        def same_connection() -> bool:
            return self._connection == connection and self._link_up()

        sent = 0
        for channel in channels:

            def needed(channel: str = channel) -> bool:
                return (
                    same_connection()
                    and self._channel_wanted(channel)
                    and channel not in self._active_channels
                )

            went = False
            while True:
                if not await self.pacer.wait_for_room(needed):
                    break  # dropped, already subscribed, or another connection: skip it
                async with self._lock():
                    if not needed():
                        break
                    if not self.pacer.try_acquire():
                        continue
                    if await self._send({"type": "subscribe", "channel": channel}):
                        self._active_channels.add(channel)
                        went = True
                    break
            if not same_connection():
                return
            if went:
                sent += 1
                if sent % SUBSCRIBE_BATCH == 0:
                    await asyncio.sleep(SUBSCRIBE_BATCH_PAUSE_S)

    # ================================================================== incoming messages

    async def _on_message(self, message: Any, received_at: datetime) -> None:
        if not isinstance(message, dict):
            self._parse_error("frame", "a frame that is not a JSON object")
            return
        stamp = message.get("timestamp")  # the API server's frame time, ms (most channels)
        if isinstance(stamp, int) and not isinstance(stamp, bool):
            with contextlib.suppress(VenueDataError):
                self._clock.observe(ms_to_dt(stamp))
        kind = message.get("type")
        if kind is None and "error" in message:
            self._on_venue_error(message["error"])
            return
        handler = self._routes.get(kind) if isinstance(kind, str) else None
        if handler is not None:
            await handler(message, received_at)

    async def _on_server_ping(self, _message: dict[str, Any], _received_at: datetime) -> None:
        # The SDK answers a server ping with a pong (seen only in its source): so do we. The
        # pong is paced like every other client message (D-125), from its own task: this
        # handler runs in the socket's reader, which must never wait for the pacer.
        connection = self._connection

        async def send_pong() -> None:
            # Not "link up": a server ping can arrive while _on_open is still re-subscribing.
            # A closed socket makes send_json fail, which _send turns into False.
            await self._send(dict(PONG_REPLY), lambda: self._connection == connection)

        task = asyncio.create_task(send_pong(), name="lighter-pong")
        self._pong_tasks.add(task)
        task.add_done_callback(self._pong_tasks.discard)

    async def _on_shutdown(self, message: dict[str, Any], _received_at: datetime) -> None:
        # The server announces a restart (SDK source: {"type":"shutdown","close_in_ms":...}).
        logger.info("lighter: venue shutdown notice (%s); reconnecting", short_text(message, 120))
        if self._link is not None:
            await self._link.reconnect("venue shutdown")

    def _on_venue_error(self, error: object) -> None:
        """``{"error":{"code":30005,"message":"..."}}``. It names no channel, and subscribe
        answers arrive out of order, so it cannot be tied to one subscription: a refused book
        subscribe is caught by its missing snapshot (``snapshot_timeout_s``)."""
        code = error.get("code") if isinstance(error, dict) else None
        text = error.get("message") if isinstance(error, dict) else error
        detail = short_text(f"venue error {code}: {str(text).strip()}")
        self.stats.last_error = detail
        self.stats.last_error_at = self.transport.clock()
        self._log.warning(f"venue-error:{code}", "lighter: %s", detail)

    # --- books ---------------------------------------------------------------------------

    async def _on_book(self, message: dict[str, Any], received_at: datetime) -> None:
        try:
            market_id = channel_market_id(message.get("channel"))
        except VenueDataError:
            self._parse_error("order_book", "a book message without a market id")
            return
        sync = self._books.get(market_id)
        if sync is None:
            return  # unsubscribed (or a late message after unsubscribe)
        snapshot = message.get("type") == "subscribed/order_book"
        try:
            payload = require_dict(message.get("order_book"), field="order_book")
            bids = parse_levels(payload.get("bids"), sync.market, field="bids")
            asks = parse_levels(payload.get("asks"), sync.market, field="asks")
            nonce = require_int(payload.get("nonce"), field="order_book.nonce")
            if snapshot:
                sync.book.replace(bids, asks)
                sync.waiting_since = None
            else:
                if sync.nonce is None:
                    return  # syncing: updates before the snapshot are ignored
                begin = require_int(payload.get("begin_nonce"), field="order_book.begin_nonce")
                if begin != sync.nonce:
                    raise BookOutOfSync(
                        sync.market.symbol, f"gap: begin_nonce {begin} != nonce {sync.nonce}"
                    )
                for price, size in bids:
                    sync.book.set_level(Side.BUY, price, size)
                for price, size in asks:
                    sync.book.set_level(Side.SELL, price, size)
            sync.nonce = nonce
            stamp = require_int(payload.get("last_updated_at"), field="order_book.last_updated_at")
            book = sync.book.build(
                venue=VENUE,
                symbol=sync.market.symbol,
                depth=sync.depth,
                ts=us_to_dt(stamp),  # microseconds
                received_at=received_at,
                seq=nonce,
            )
        except BookOutOfSync as exc:
            await self._resync(sync, exc.args[0] if exc.args else "out of sync")
            return
        except PARSE_ERRORS as exc:
            self._parse_error("order_book", describe_error(exc))
            await self._resync(sync, "a book message did not parse")
            return
        await sync.handler(book)

    async def _resync(self, sync: BookSync, reason: str) -> None:
        """The local book cannot be trusted: stop publishing it and fetch a fresh snapshot
        (unsubscribe + subscribe), as soon as the ResyncGuard allows."""
        symbol = sync.market.symbol
        self.stats.resyncs[symbol] = self.stats.resyncs.get(symbol, 0) + 1
        self._log.warning(f"resync:{symbol}", "lighter %s order book resync: %s", symbol, reason)
        sync.restart(None)
        self.book_reset(symbol)
        sync.resync_at = self.transport.monotonic()
        # Called from the socket's reader (a gap, a bad book): never wait here for the channel
        # lock or the pacer; a resync that cannot go at once is left to the maintenance loop.
        await self._try_resync(sync, may_wait=False)

    async def _try_resync(self, sync: BookSync, *, may_wait: bool = True) -> None:
        wait = self._guard.may_resync(sync.market.symbol)
        now = self.transport.monotonic()
        if wait > 0:
            sync.resync_at = now + wait  # the maintenance loop tries again then
            return
        if not self._link_up():
            sync.resync_at = None  # the next on_open subscribes it with a fresh snapshot
            return
        lock = self._lock()
        if not may_wait and lock.locked():
            # Someone holds the lock (possibly waiting for the pacer): the maintenance loop
            # does this resync as soon as it can. Checked and taken with no await in between.
            sync.resync_at = now
            return
        async with lock:
            if self._books.get(sync.market.market_id) is not sync:
                return  # unsubscribed meanwhile
            subscribed = sync.channel in self._active_channels
            # Both messages of the pair or neither (D-125): an unsubscribe without its
            # subscribe would leave the book dark until the next reconnect.
            if not self.pacer.try_acquire(2 if subscribed else 1):
                sync.resync_at = now + max(0.05, self.pacer.retry_after_s())
                return
            self._guard.note_resync(sync.market.symbol)
            sync.resync_at = None
            if subscribed:
                await self._send({"type": "unsubscribe", "channel": sync.channel})
            if await self._send({"type": "subscribe", "channel": sync.channel}):
                self._active_channels.add(sync.channel)
            sync.waiting_since = self.transport.monotonic()

    async def _maintain(self) -> None:
        """Runs while connected: performs resyncs the guard postponed, and resyncs books whose
        snapshot never came (a refused or lost subscribe)."""
        while True:
            await asyncio.sleep(self.maintenance_interval_s)
            try:
                await self._maintain_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let the loop die
                self._log.warning(
                    "maintenance", "lighter maintenance failed (%s)", describe_error(exc)
                )

    async def _maintain_once(self) -> None:
        if not self._link_up():
            return
        now = self.transport.monotonic()
        for sync in list(self._books.values()):
            if sync.resync_at is not None:
                if now >= sync.resync_at:
                    await self._try_resync(sync)
            elif (
                sync.nonce is None
                and sync.waiting_since is not None
                and now - sync.waiting_since >= self.snapshot_timeout_s
            ):
                await self._resync(sync, f"no snapshot within {self.snapshot_timeout_s:g} s")

    # --- trades --------------------------------------------------------------------------

    async def _on_trades(self, message: dict[str, Any], _received_at: datetime) -> None:
        try:
            stream = self._trades.get(channel_market_id(message.get("channel")))
        except VenueDataError:
            self._parse_error("trade", "a trade message without a market id")
            return
        if stream is None:
            return
        rows = [*(message.get("trades") or []), *(message.get("liquidation_trades") or [])]
        trades = []
        for row in rows:
            try:
                trades.append(parse_trade(row, stream.market))
            except PARSE_ERRORS as exc:
                self._parse_error("trade", describe_error(exc))
        # The subscribe answer lists the newest first: publish oldest first, each id once.
        for trade in sorted(trades, key=trade_order_key):
            if stream.is_new(trade):
                await stream.handler(trade)

    # --- candles -------------------------------------------------------------------------

    async def _on_candles(self, message: dict[str, Any], _received_at: datetime) -> None:
        try:
            parts = channel_parts(message.get("channel"))
            market_id, resolution = int(parts[1]), parts[2]
            rows = newest_by_time(
                require_dict(row, field="candle") for row in (message.get("candles") or [])
            )
        except (*PARSE_ERRORS, IndexError) as exc:
            self._parse_error("candle", describe_error(exc))
            return
        for key, stream in list(self._candles.items()):
            if key[0] != market_id or NATIVE_RESOLUTIONS[stream.source] != resolution:
                continue
            candles = []
            for row in rows:
                try:
                    candles.append(parse_candle(row, stream.market, stream.source, closed=False))
                except PARSE_ERRORS as exc:
                    self._parse_error("candle", describe_error(exc))
            needs_seed = await stream.on_rows(candles)
            if needs_seed and isinstance(stream, ResampledCandles):
                self._start_seed(stream)

    def _start_seed(self, stream: ResampledCandles) -> None:
        """Load the current 3d/1w bucket's earlier days from REST, in the background."""
        key = (stream.market.market_id, stream.timeframe)
        previous = self._seed_tasks.pop(key, None)
        if previous is not None:
            previous.cancel()
        task = asyncio.create_task(self._seed(stream), name=f"lighter-seed:{stream.market.symbol}")
        self._seed_tasks[key] = task
        task.add_done_callback(lambda done: self._forget_seed(key, done))

    def _forget_seed(self, key: tuple[int, Timeframe], task: asyncio.Task[None]) -> None:
        if self._seed_tasks.get(key) is task:
            del self._seed_tasks[key]

    async def _seed(self, stream: ResampledCandles) -> None:
        backoff = Backoff(
            base_s=SEED_RETRY_BASE_S, cap_s=SEED_RETRY_CAP_S, random=self.transport.random
        )
        while True:
            try:
                daily = await self._fetch_candles(
                    stream.market, Timeframe.D1, end=None, count=stream.days_per_bar + 1
                )
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning(
                    f"seed:{stream.market.symbol}",
                    "lighter %s %s: loading the current bucket failed (%s); retrying",
                    stream.market.symbol,
                    stream.timeframe.value,
                    describe_error(exc),
                )
                await asyncio.sleep(backoff.next_delay())
        if self._candles.get((stream.market.market_id, stream.timeframe)) is stream:
            await stream.seed(daily)

    # --- tickers -------------------------------------------------------------------------

    async def _on_stats(self, message: dict[str, Any], received_at: datetime) -> None:
        """``market_stats:all`` / ``spot_market_stats:all``: a map market_id -> row. The
        first message lists every market; updates carry only the markets that changed."""
        field = "spot_market_stats" if "spot_market_stats" in message else "market_stats"
        stamp = message.get("timestamp")
        try:
            ts = ms_to_dt(stamp) if isinstance(stamp, int) else received_at
            rows = require_dict(message.get(field), field=field)
            if isinstance(rows.get("market_id"), int):  # a single-market channel
                rows = {str(rows["market_id"]): rows}
        except PARSE_ERRORS as exc:
            self._parse_error(field, describe_error(exc))
            return
        self._stats_heard[field] = self.transport.monotonic()
        for key, row in rows.items():
            try:
                market_id = int(key)
            except ValueError:
                self._parse_error(field, f"market key {short_text(key, 20)!r} is not a number")
                continue
            if not isinstance(row, dict):
                self._parse_error(field, "a row that is not an object")
                continue
            old = self._stats_rows.get(market_id)
            merged = {**old[0], **row} if old else dict(row)
            self._stats_rows[market_id] = (merged, ts)
            self._parse_ticker(market_id)

    def _parse_ticker(self, market_id: int) -> None:
        market = self._by_id.get(market_id)
        row = self._stats_rows.get(market_id)
        if market is None or row is None:
            self._tickers.pop(market_id, None)  # not a market we list (inactive, hidden, ...)
            return
        try:
            parsed = parse_stats(row[0], market, row[1])
        except PARSE_ERRORS as exc:
            self._tickers.pop(market_id, None)  # never keep serving a row we could not read
            self._parse_error(f"market_stats:{market.symbol}", describe_error(exc))
            return
        if parsed.crossed:
            self._log.warning(
                f"crossed:{market.symbol}",
                "lighter %s ticker is crossed (bid >= ask); bid and ask dropped",
                market.symbol,
            )
        self._tickers[market_id] = parsed.ticker

    def _parse_error(self, key: str, detail: str) -> None:
        self.stats.parse_errors += 1
        self.stats.last_error = short_text(f"{key}: {detail}")
        self.stats.last_error_at = self.transport.clock()
        self._log.warning(f"parse:{key}", "lighter %s: skipped (%s)", key, detail)

    # ================================================================== REST candles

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
            raise ValueError("limit must be 1 to 1000")
        tf = Timeframe(timeframe)
        market = self._market(symbol)
        end = require_aware_to_utc(end) if end is not None else None
        start = require_aware_to_utc(start) if start is not None else None
        if tf in NATIVE_RESOLUTIONS:
            return await self._fetch_candles(market, tf, end=end, start=start, count=limit)
        # 3d / 1w: built from 1d bars (D-062). Fetch up to the END of the bucket that holds
        # `end`, so that bucket is built from all of its days, then cut at `end`.
        days_per_bar, alignment = RESAMPLED[tf]
        daily_end = None
        if end is not None:
            last_bucket = bar_open(end - timedelta(microseconds=1), tf, alignment)
            daily_end = last_bucket + timedelta(seconds=TIMEFRAME_SECONDS[tf])
        daily = await self._fetch_candles(
            market, Timeframe.D1, end=daily_end, count=(limit + 1) * days_per_bar
        )
        bars = resample(daily, tf, alignment=alignment, venue_now=self._clock.now())
        bars = [
            bar
            for bar in bars
            if (end is None or bar.open_time < end) and (start is None or bar.open_time >= start)
        ]
        return bars[-limit:]

    async def _fetch_candles(
        self,
        market: LighterMarket,
        timeframe: Timeframe,
        *,
        end: datetime | None,
        count: int,
        start: datetime | None = None,
    ) -> list[Candle]:
        """The newest ``count`` bars of a native resolution with ``open_time < end``, paging
        backwards 500 at a time (ascending, unique open times, newest last).

        Lighter's ``count_back`` means "at least this many bars back from end_timestamp"
        (observed 2026-10-10), so each page asks for exactly the bars still missing; a page
        with fewer bars than asked is the start of the market's history."""
        tf_ms = TIMEFRAME_SECONDS[timeframe] * 1000
        # `end` is exclusive; without one, reach one bar past now to include the forming bar.
        cursor = _to_ms(end) - 1 if end is not None else _to_ms(self.transport.clock()) + tf_ms
        start_ms = _to_ms(start) if start is not None else None
        rows: dict[int, dict[str, Any]] = {}
        while len(rows) < count:
            wanted = min(CANDLES_PER_REQUEST, count - len(rows))
            body, _headers = await self._rest.get(
                CANDLES_PATH,
                params={
                    "market_id": market.market_id,
                    "resolution": NATIVE_RESOLUTIONS[timeframe],
                    "start_timestamp": max(0, cursor - wanted * tf_ms),
                    "end_timestamp": cursor,
                    "count_back": wanted,
                },
                weight=self._request_weight,
            )
            page = []
            for row in candle_rows(body):
                stamp = row.get("t")
                if isinstance(stamp, int) and not isinstance(stamp, bool) and stamp <= cursor:
                    page.append((stamp, row))
            older = [(stamp, row) for stamp, row in page if stamp not in rows]
            rows.update(older)
            if len(page) < wanted or not older:
                break  # the start of the history
            cursor = min(stamp for stamp, _row in older) - 1
            if start_ms is not None and cursor < start_ms:
                break
        ordered = [rows[stamp] for stamp in sorted(rows) if start_ms is None or stamp >= start_ms][
            -count:
        ]
        candles = self._parse_candles(ordered, market, timeframe)
        return candles[-count:]

    def _parse_candles(
        self, rows: Iterable[dict[str, Any]], market: LighterMarket, timeframe: Timeframe
    ) -> list[Candle]:
        parsed: list[Candle] = []
        for row in rows:
            try:
                parsed.append(parse_candle(row, market, timeframe, closed=False))
            except PARSE_ERRORS as exc:
                self._parse_error("candles", describe_error(exc))
        # Closed by the VENUE's clock (D-062): open_time + timeframe <= venue now.
        flags = closed_flags([c.open_time for c in parsed], timeframe, self._clock.now())
        return [
            candle.evolve(closed=True) if closed else candle
            for candle, closed in zip(parsed, flags, strict=True)
        ]


def _to_ms(moment: datetime) -> int:
    """Milliseconds since 1970 for an aware datetime, in integer arithmetic (no float)."""
    return (moment - EPOCH) // timedelta(milliseconds=1)
