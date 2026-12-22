"""The market data hub: the one owner of every venue's market data (D-057).

What it does (Phase 2 contract §9):

- **Lifecycle.** For each market-data venue (listed in MARKET_DATA_VENUES, adapter built) a
  background task calls ``connect()`` then ``get_markets()``; on failure the venue shows state
  ``error`` and is retried after 5 s, doubling to 5 minutes (straight to 5 minutes after HTTP
  451). Once loaded it refreshes the markets every 5 minutes and polls ``get_tickers()``.
  Startup never waits on a venue; one venue failing never stops the engine.
- **Pins.** The watchlist's books stay subscribed for the life of the process (the Market
  Overview's prices and spreads come from them).
- **Fan-out.** Consumers (browser connections, later the paper engine and strategies) are
  ``HubSink``s. Venue subscriptions are reference-counted across sinks; the first reference
  subscribes at the venue, and the last one leaving unsubscribes after a 30 s grace, so page
  changes do not churn the venue. Each sink gets at most a book every 250 ms, trades every
  250 ms, the forming candle every 500 ms (closed bars at once) and tickers once a second.
- **Limits.** At most 50 venue streams per venue and channel, the pins included (client books
  leave room for the pins while a venue's markets load). Venues whose adapter declares
  ``control_messages_per_min`` also get a pace for subscribe / unsubscribe calls
  (``control.py``): a new stream is refused, never squeezed in by evicting, once it is spent.
- **Only live data.** The hub drops a market's book when the venue disconnects or the
  adapter restarts the book's sync (``book_reset``), and hands a book to a new subscriber only
  while the venue is connected: a pre-gap or pre-disconnect book is never served as current.
  Ticker rows stop using a ticker when the polls have failed for a while or the ticker's venue
  time is too old.
- **Health.** Every change of a venue's ``connected`` goes to the event log (at most one entry
  per venue per 30 s), and every book, trade, candle, NEW ticker data (a poll that brought a
  newer venue time) or candle history that arrives updates the heartbeat's "venue read" time.
- **Asset identity.** Watchlist entries and market listings carry their cross-venue asset id
  (``app.domain.assets``): the same base ticker is the same coin only when the ids match.
- **Grid accessors** (Phase 3): ``market_meta``, ``live_book`` and ``live_ticker`` give the
  grid API a market's rules and its live book and ticker, with the same "only live data"
  rules as the streams.
- **Market listeners** (Phase 4, D-128, ``listeners.py``): the paper venue and the grid
  runners get every book and trade inline, unthrottled, before the browser fan-out; their
  streams are held like pins and come before browser streams at the 50-stream cap. The hub
  also tells connection listeners when it logs a venue (dis)connecting, and exposes the
  market-data REST budget (``rest_budget``) and the book depth per venue (``book_depth_cap``):
  together these make it the ``MarketView`` the paper venue reads.

Only this module calls the adapters' market data methods. Adapter handlers call back into the
hub inline; they only store the data and schedule pushes (no I/O, no waiting).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from app.api.schemas import (
    BookStatus,
    CandleOut,
    LinkStatus,
    MarketListing,
    MarketsResponse,
    MarketStatusResponse,
    MarketTicker,
    RestBudgetOut,
    SubscriptionCounts,
    TickersResponse,
    TradeOut,
    VenueMarketsState,
    VenueMarketStatus,
    WatchlistEntry,
    WatchlistResponse,
    WsBook,
    WsCandle,
    WsError,
    WsTickers,
    WsTrades,
)
from app.core.clock import Clock
from app.core.config import MARKET_DATA_VENUE_IDS, Settings
from app.db.event_log import log_event
from app.domain.assets import (
    DISTINCT_ASSETS,
    MAX_SAME_ASSET_DIVERGENCE,
    agreeing_prices,
    asset_id,
    venue_scoped_asset_id,
)
from app.domain.enums import AdapterStatus, MarketType, Timeframe, VenueId
from app.domain.models import Candle, MarketMeta, OrderBook, RateLimitBudget, Ticker, Trade
from app.domain.symbols import normalize_symbol, parse_symbol
from app.engine.market_data.config import HubConfig
from app.engine.market_data.control import ControlBudget
from app.engine.market_data.errors import (
    MarketDataDisabled,
    TooManySubscriptions,
    UnknownMarket,
    VenueNotAvailable,
    unknown_market_message,
    venue_unavailable_message,
)
from app.engine.market_data.listeners import (
    LISTENER_CHANNELS,
    REASON_BOOK_RESYNC,
    REASON_VENUE_DISCONNECTED,
    VENUE_BOOK_LEVELS,
    ConnectionListener,
    ListenerHandle,
    MarketListener,
)
from app.engine.market_data.streams import HubSink, StreamKey
from app.engine.market_data.tickers import book_is_fresh, build_market_ticker, same_row
from app.engine.market_data.watchlist import (
    MAX_WATCHLIST_PINS,
    WATCHLIST_BASES,
    watchlist_markets,
)
from app.engine.state import EngineState
from app.venues.base import MAIN_ACCOUNT, AdapterKey, VenueAdapter
from app.venues.common.link import describe_error
from app.venues.common.logthrottle import ThrottledLog
from app.venues.errors import (
    UnknownSymbolError,
    VenueDataError,
    VenueRateLimited,
    VenueUnavailable,
    short_text,
)
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

STATE_DISABLED = "disabled"
STATE_LOADING = "loading"
STATE_READY = "ready"
STATE_ERROR = "error"

REASON_SWITCHED_OFF = "switched off in MARKET_DATA_VENUES"
REASON_NOT_BUILT = "adapter not built yet"
REASON_LOADING = "its markets are still loading"

MAX_KEYS_PER_SINK = 100
MAX_STREAMS_PER_CHANNEL = 50  # per venue and channel, the pinned books included
TRADES_KEPT = 100  # per market
TRADES_SNAPSHOT = 50  # sent to a new subscriber
TRADES_PER_MESSAGE = 100
ADAPTER_CHANNELS = ("book", "trades", "candles")


def _phase_reason(venue: VenueId) -> str:
    return f"it arrives in Phase {get_venue(venue).market_data_phase}"


def known_clash_note(venue: VenueId, base: str) -> str | None:
    """The sentence shown for a market in ``DISTINCT_ASSETS`` (a known ticker clash, such as
    Binance's PRL), else None. The market list and the watchlist use the same words."""
    if (VenueId(venue), base) not in DISTINCT_ASSETS:
        return None
    return (
        f"{get_venue(venue).name}'s {base} is a different coin from {base} on other venues "
        "(a known ticker clash): never compared."
    )


def _adapter_of(runtime: _Venue) -> VenueAdapter:
    # Only enabled venues reach the callers, and an enabled venue always has an adapter.
    if runtime.adapter is None:
        raise RuntimeError(f"{runtime.venue.value} has no adapter")
    return runtime.adapter


def _is_451(exc: BaseException) -> bool:
    return isinstance(exc, VenueUnavailable) and exc.http_status == 451


@dataclass(eq=False)
class _Venue:
    """The hub's state for one venue in MARKET_DATA_VENUE_IDS."""

    venue: VenueId
    adapter: VenueAdapter | None
    enabled: bool  # serves market data in this process
    disabled_reason: str | None  # why not (None when enabled, or when market data is off)
    disabled_error: str | None  # what the API shows as "error" for a disabled venue
    state: str
    error: str | None = None  # why loading failed (state "error")
    poll_error: str | None = None  # the latest ticker poll or market refresh failure
    markets: dict[str, MarketMeta] = field(default_factory=dict)
    venue_symbols: dict[str, str] = field(default_factory=dict)
    markets_loaded_at: datetime | None = None
    tickers: dict[str, Ticker] = field(default_factory=dict)
    tickers_updated_at: datetime | None = None  # the hub time of the last successful poll
    newest_ticker_ts: datetime | None = None  # the newest venue time any poll has brought
    budget: RateLimitBudget | None = None
    # Paces this venue's subscribe / unsubscribe calls (unlimited unless the adapter declares
    # control_messages_per_min; see control.py).
    control: ControlBudget = field(default_factory=lambda: ControlBudget(None))
    started: bool = False  # connect() was called: close() it on stop
    logged_connected: bool = False  # the last connected state written to the event log
    logged_at: datetime | None = None
    listener_errors: int = 0  # market listener callbacks that raised (D-128)

    @property
    def loaded(self) -> bool:
        return self.markets_loaded_at is not None


@dataclass(eq=False)
class _SinkSub:
    """One sink's subscription to one adapter-level stream."""

    sink: HubSink
    key: StreamKey
    depth: int
    last_push: float = float("-inf")  # loop time of the last throttled push
    timer: asyncio.TimerHandle | None = None
    trade_seq: int = 0  # the newest trade already pushed to this sink
    last_book: OrderBook | None = None
    last_candle: Candle | None = None


@dataclass(eq=False)
class _Stream:
    """One venue stream (book, trades or candles of one market), shared by its sinks."""

    key: StreamKey
    subs: dict[HubSink, _SinkSub] = field(default_factory=dict)
    pinned: bool = False
    adapter_state: str = "pending"  # pending | subscribing | subscribed
    grace: asyncio.TimerHandle | None = None
    released_at: float = 0.0  # loop time the last sink left (eviction picks the oldest)
    # The last published book, while it can still be trusted: dropped when the venue
    # disconnects or the adapter restarts the book's sync (book_reset).
    book: OrderBook | None = None
    last_book_at: datetime | None = None  # receive time of the last book (for the status)
    trades: deque[tuple[int, Trade]] = field(default_factory=lambda: deque(maxlen=TRADES_KEPT))
    trade_seq: int = 0
    bar: Candle | None = None
    # Engine market listeners (D-128), by handle id: they hold the stream like a pin.
    listeners: dict[int, MarketListener] = field(default_factory=dict)

    @property
    def in_use(self) -> bool:
        """Something still needs this stream: a browser, a pin or an engine listener."""
        return bool(self.subs) or self.pinned or bool(self.listeners)


@dataclass(eq=False)
class _OpLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0  # running or waiting adapter calls for this key


def _candle_out(candle: Candle) -> CandleOut:
    return CandleOut(
        open_time=candle.open_time,
        open=candle.open,
        high=candle.high,
        low=candle.low,
        close=candle.close,
        volume=candle.volume,
        closed=candle.closed,
    )


def _trade_out(trade: Trade) -> TradeOut:
    return TradeOut(
        trade_id=trade.trade_id, price=trade.price, size=trade.size, side=trade.side, ts=trade.ts
    )


def _book_message(book: OrderBook, depth: int) -> WsBook:
    return WsBook(
        venue=book.venue,
        symbol=book.symbol,
        seq=book.seq,
        ts=book.ts,
        received_at=book.received_at,
        bids=[(level.price, level.size) for level in book.bids[:depth]],
        asks=[(level.price, level.size) for level in book.asks[:depth]],
    )


def _candle_message(candle: Candle) -> WsCandle:
    return WsCandle(
        venue=candle.venue,
        symbol=candle.symbol,
        timeframe=candle.timeframe,
        candle=_candle_out(candle),
    )


class MarketDataHub:
    def __init__(
        self,
        adapters: Mapping[AdapterKey, VenueAdapter],
        *,
        settings: Settings,
        clock: Clock,
        engine_state: EngineState,
        sessionmaker: Any,
        config: HubConfig | None = None,
    ) -> None:
        self.config = config if config is not None else HubConfig()
        self.enabled = settings.market_data_enabled
        self._clock = clock
        self._engine_state = engine_state
        self._sessionmaker = sessionmaker
        self._log = ThrottledLog(logger)
        self._venues: dict[VenueId, _Venue] = {}
        main = {
            venue: adapter
            for (venue, account), adapter in adapters.items()
            if account == MAIN_ACCOUNT
        }
        for venue in MARKET_DATA_VENUE_IDS:  # registry order
            adapter = main.get(venue)
            built = adapter is not None and adapter.status != AdapterStatus.NOT_IMPLEMENTED
            switched_on = venue in settings.market_data_venues
            if not self.enabled:
                reason, error = None, None
            elif not switched_on:
                reason, error = REASON_SWITCHED_OFF, None
            elif not built:
                reason, error = REASON_NOT_BUILT, REASON_NOT_BUILT
            else:
                reason, error = None, None
            enabled = self.enabled and switched_on and built
            self._venues[venue] = _Venue(
                venue=venue,
                adapter=adapter,
                enabled=enabled,
                disabled_reason=reason,
                disabled_error=error,
                state=STATE_LOADING if enabled else STATE_DISABLED,
                control=ControlBudget(
                    adapter.control_messages_per_min if enabled and adapter is not None else None,
                    window_s=self.config.control_window_s,
                ),
            )
        self._streams: dict[StreamKey, _Stream] = {}
        self._sink_keys: dict[HubSink, set[StreamKey]] = {}
        self._ticker_subs: dict[HubSink, dict[tuple[VenueId, str], int]] = {}
        self._rows: dict[tuple[VenueId, str], MarketTicker] = {}
        self._row_versions: dict[tuple[VenueId, str], int] = {}
        self._adapter_has: set[StreamKey] = set()  # streams the adapter currently serves us
        # One lock per stream key while an adapter call for it is running or waiting (with
        # the number of users, so the entry is removed when the last one is done).
        self._op_locks: dict[StreamKey, _OpLock] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._candle_cache: dict[tuple[Any, ...], tuple[float, list[Candle]]] = {}
        self._candle_inflight: dict[tuple[Any, ...], asyncio.Task[list[Candle]]] = {}
        self._listener_seq = 0
        self._handles: dict[int, ListenerHandle] = {}
        self._connection_listeners: list[ConnectionListener] = []
        self._started = False
        self._stopped = False

    # ================================================================== lifecycle

    @property
    def venues(self) -> list[VenueId]:
        """The venues serving market data in this process, in registry order."""
        return [v.venue for v in self._venues.values() if v.enabled]

    async def start(self) -> None:
        """Start one background task per market-data venue and return at once."""
        if self._started:
            return
        self._started = True
        if not self.enabled or not self.venues:
            return
        for runtime in self._venues.values():
            if runtime.enabled:
                _adapter_of(runtime).set_book_reset_listener(
                    self._book_reset_handler(runtime.venue)
                )
                self._spawn(self._run_venue(runtime), f"market-data:{runtime.venue.value}")
        self._spawn(self._health_loop(), "market-data:health")
        self._spawn(self._ticker_loop(), "market-data:tickers")

    async def stop(self) -> None:
        """Cancel every task and timer, then close the adapters this hub started (2 s each)."""
        if self._stopped:
            return
        self._stopped = True
        tasks = [*self._tasks, *self._candle_inflight.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5.0)
        for stream in self._streams.values():
            if stream.grace is not None:
                stream.grace.cancel()
            for sub in stream.subs.values():
                if sub.timer is not None:
                    sub.timer.cancel()
        for runtime in self._venues.values():
            if runtime.enabled and runtime.adapter is not None:
                runtime.adapter.set_book_reset_listener(None)
            if runtime.started and runtime.adapter is not None:
                try:
                    await asyncio.wait_for(runtime.adapter.close(), 2.0)
                except Exception as exc:
                    logger.error(
                        "Closing %s market data failed (%s)",
                        runtime.venue.value,
                        type(exc).__name__,
                    )

    def _spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            exc = task.exception()
            logger.error(
                "Market data task %s failed (%s)",
                task.get_name(),
                describe_error(exc),  # type: ignore[arg-type]
                exc_info=(type(exc), exc, exc.__traceback__),  # type: ignore[arg-type]
            )

    # ================================================================== per-venue task

    async def _run_venue(self, runtime: _Venue) -> None:
        adapter = _adapter_of(runtime)
        delay = self.config.connect_retry_initial_s
        while True:
            try:
                runtime.started = True
                await adapter.connect()
                await self._load_markets(runtime)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                runtime.state = STATE_ERROR
                runtime.error = self._reason(exc)
                wait = self.config.connect_retry_max_s if _is_451(exc) else delay
                logger.warning(
                    "%s market data could not start (%s); retrying in %.0f s",
                    get_venue(runtime.venue).name,
                    runtime.error,
                    wait,
                )
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(adapter.close(), 2.0)  # a clean slate for the retry
                await asyncio.sleep(wait)
                delay = min(delay * 2, self.config.connect_retry_max_s)
        runtime.state = STATE_READY
        runtime.error = None
        logger.info(
            "%s market data ready: %d markets", get_venue(runtime.venue).name, len(runtime.markets)
        )
        self._after_markets_loaded(runtime)
        await self._poll_loop(runtime, adapter)

    @staticmethod
    def _reason(exc: BaseException) -> str:
        if isinstance(exc, VenueUnavailable):
            return exc.reason
        if isinstance(exc, VenueRateLimited):
            return f"rate-limited; retrying in {exc.retry_after_s:.0f} s"
        return describe_error(exc)

    async def _load_markets(self, runtime: _Venue) -> None:
        adapter = _adapter_of(runtime)
        metas = await adapter.get_markets()
        markets: dict[str, MarketMeta] = {}
        venue_symbols: dict[str, str] = {}
        for meta in metas:
            if meta.venue != runtime.venue:
                continue  # an adapter bug; never let another venue's market in
            try:
                venue_symbols[meta.symbol] = adapter.to_venue_symbol(meta.symbol)
            except Exception:
                venue_symbols[meta.symbol] = meta.symbol
            markets[meta.symbol] = meta
        runtime.markets = markets
        runtime.venue_symbols = venue_symbols
        runtime.markets_loaded_at = self._clock()
        # Rows of markets that disappeared would never update again.
        for key in [k for k in self._rows if k[0] == runtime.venue and k[1] not in markets]:
            self._rows.pop(key, None)

    def _after_markets_loaded(self, runtime: _Venue) -> None:
        """Pin the watchlist books and serve the subscriptions that waited for the markets."""
        for meta in watchlist_markets([runtime.venue], {runtime.venue: runtime.markets}):
            key = StreamKey("book", runtime.venue, meta.symbol, None)
            stream = self._streams.get(key)
            if stream is None:
                self._make_room_for_pin(key)
                stream = self._new_stream(key)
            stream.pinned = True
            if stream.grace is not None:
                stream.grace.cancel()
                stream.grace = None
        for stream in list(self._streams.values()):
            if stream.key.venue != runtime.venue or stream.adapter_state != "pending":
                continue
            if stream.key.symbol in runtime.markets:
                self._start_adapter_subscribe(stream)
            else:
                self._fail_stream(stream, "unknown_market")
        for sink, subs in list(self._ticker_subs.items()):
            for venue, symbol in list(subs):
                if venue == runtime.venue and symbol not in runtime.markets:
                    key = StreamKey("ticker", venue, symbol, None)
                    self._drop_sink_key(sink, key)
                    sink.push(
                        key,
                        WsError(
                            code="unknown_market", message=unknown_market_message(venue, symbol)
                        ),
                    )

    async def _poll_loop(self, runtime: _Venue, adapter: VenueAdapter) -> None:
        loop = asyncio.get_running_loop()
        next_tickers = loop.time()
        next_markets = loop.time() + self.config.markets_refresh_s
        while True:
            now = loop.time()
            if now >= next_tickers:
                await self._poll_tickers(runtime, adapter)
                next_tickers = loop.time() + max(0.01, adapter.ticker_poll_interval_s)
            if now >= next_markets:
                await self._refresh_markets(runtime)
                next_markets = loop.time() + self.config.markets_refresh_s
            await asyncio.sleep(max(0.0, min(next_tickers, next_markets) - loop.time()))

    async def _poll_tickers(self, runtime: _Venue, adapter: VenueAdapter) -> None:
        try:
            tickers = await adapter.get_tickers()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            runtime.poll_error = short_text(f"tickers: {self._reason(exc)}")
            self._log.warning(
                f"tickers:{runtime.venue.value}",
                "%s tickers failed (%s)",
                runtime.venue.value,
                runtime.poll_error,
            )
            if not self._tickers_live(runtime):
                runtime.tickers = {}  # a dead feed's prices are never shown as current
            return
        runtime.tickers = {
            t.symbol: t for t in tickers if t.venue == runtime.venue and t.symbol in runtime.markets
        }
        runtime.tickers_updated_at = self._clock()
        runtime.poll_error = None
        # "Venue read" means NEW data arrived. An adapter serving the same cached rows again
        # (a stream-fed cache whose feed died) must not make the heartbeat look alive.
        newest = max((t.ts for t in runtime.tickers.values()), default=None)
        if newest is not None and (
            runtime.newest_ticker_ts is None or newest > runtime.newest_ticker_ts
        ):
            runtime.newest_ticker_ts = newest
            self._venue_read()

    async def _refresh_markets(self, runtime: _Venue) -> None:
        try:
            await self._load_markets(runtime)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            runtime.poll_error = short_text(f"markets: {self._reason(exc)}")
            self._log.warning(
                f"markets:{runtime.venue.value}",
                "%s market refresh failed (%s); keeping the previous list",
                runtime.venue.value,
                runtime.poll_error,
            )
            return
        self._after_markets_loaded(runtime)

    # ================================================================== health and tickers

    async def _health_loop(self) -> None:
        while True:
            for runtime in self._venues.values():
                if runtime.enabled and runtime.adapter is not None:
                    if not runtime.adapter.health().connected:
                        self._drop_books(runtime.venue)  # nothing it sent is live any more
                    await self._check_connection(runtime, runtime.adapter)
                    try:
                        runtime.budget = await runtime.adapter.get_rate_limit_budget()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        runtime.budget = None
            await asyncio.sleep(self.config.health_check_s)

    async def _check_connection(self, runtime: _Venue, adapter: VenueAdapter) -> None:
        """Log each change of ``connected``, at most one entry per venue per debounce period.

        Flaps inside the period are not logged; once it has passed, the current state is
        logged if it differs from the last entry, so the log always catches up."""
        connected = adapter.health().connected
        if connected == runtime.logged_connected:
            return
        now = self._clock()
        if runtime.logged_at is not None and now - runtime.logged_at < timedelta(
            seconds=self.config.event_debounce_s
        ):
            return
        runtime.logged_connected = connected
        runtime.logged_at = now
        name = get_venue(runtime.venue).name
        source = f"venue:{runtime.venue.value}"
        if connected:
            self._notify_connection(runtime.venue, True, None)
            await log_event(
                self._sessionmaker, "info", source, f"{name} market data connected", now=now
            )
        else:
            reason = self._disconnect_reason(adapter)
            self._notify_connection(runtime.venue, False, reason)
            await log_event(
                self._sessionmaker,
                "warning",
                source,
                f"{name} market data disconnected: {reason}",
                now=now,
            )

    @staticmethod
    def _disconnect_reason(adapter: VenueAdapter) -> str:
        for link in adapter.link_health():
            if not link.connected and link.last_error:
                return f"{link.name}: {link.last_error}"
        return adapter.stats.last_error or "connection lost"

    async def _ticker_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.ticker_push_s)
            self.flush_tickers()

    def flush_tickers(self) -> None:
        """Push one ``tickers`` message per sink with its rows that changed since last time."""
        if not self._ticker_subs:
            return
        wanted = {key for subs in self._ticker_subs.values() for key in subs}
        connected = self._connected_map()
        for venue, symbol in wanted:
            self._row(venue, symbol, connected)
        for sink, subs in list(self._ticker_subs.items()):
            rows: list[MarketTicker] = []
            for key, sent in subs.items():
                version = self._row_versions.get(key, 0)
                if version > sent and key in self._rows:
                    rows.append(self._rows[key])
                    subs[key] = version
            if rows:
                first = rows[0]
                sink.push(
                    StreamKey("ticker", first.venue, first.symbol, None), WsTickers(tickers=rows)
                )

    def _connected_map(self) -> dict[VenueId, bool]:
        return {
            runtime.venue: bool(runtime.adapter is not None and runtime.adapter.health().connected)
            for runtime in self._venues.values()
            if runtime.enabled
        }

    def _row(
        self, venue: VenueId, symbol: str, connected: Mapping[VenueId, bool]
    ) -> MarketTicker | None:
        """The current UI row of one market (recomputed; ``updated_at`` moves only on change)."""
        runtime = self._venues.get(venue)
        if runtime is None or not runtime.enabled:
            return None
        meta = runtime.markets.get(symbol)
        market_type = meta.market_type if meta is not None else parse_symbol(symbol).market_type
        stream = self._streams.get(StreamKey("book", venue, symbol, None))
        book = stream.book if stream is not None else None
        now = self._clock()
        fresh = book_is_fresh(
            book,
            connected=connected.get(venue, False),
            now=now,
            fresh_s=self._book_fresh_s(runtime),
        )
        key = (venue, symbol)
        previous = self._rows.get(key)
        candidate = build_market_ticker(
            venue=venue,
            symbol=symbol,
            market_type=market_type,
            ticker=self._live_ticker(runtime, symbol),
            book=book,
            book_fresh=fresh,
            updated_at=now,
        )
        if candidate is None:
            if previous is None:
                return None
            # The data went away (the book went stale and there is no ticker): say so.
            candidate = MarketTicker(
                venue=venue,
                symbol=symbol,
                market_type=market_type,
                bid=None,
                ask=None,
                mid=None,
                spread_bps=None,
                last=None,
                mark=None,
                volume_24h_quote=None,
                funding=None,
                price_source=None,
                ts=None,
                updated_at=now,
            )
        if previous is not None and same_row(previous, candidate):
            return previous
        self._rows[key] = candidate
        self._row_versions[key] = self._row_versions.get(key, 0) + 1
        return candidate

    def _book_fresh_s(self, runtime: _Venue) -> float:
        """How old a book may be and still give a row its bid / ask: the adapter's own value
        when its feed is slow by design (Hyperliquid, D-067), else the hub's default."""
        own = runtime.adapter.book_fresh_s if runtime.adapter is not None else None
        return own if own is not None else self.config.book_fresh_s

    def _book_current(self, stream: _Stream) -> bool:
        """The stream's book may be handed to a NEW subscriber as the market's current state:
        the hub still holds it and the venue is connected right now. A frozen book is never
        sent as if it were live; the subscriber gets nothing until the next real book.

        "Still holds it" is what makes it current: the book is dropped the moment the
        adapter restarts its sync (``book_reset``: a gap, a bad book, a reconnect) and when the
        venue disconnects (the health loop). There is deliberately no age limit here: Lighter
        and Binance send a book only when it CHANGES, so the correct book of a quiet market
        can be minutes old while the link (pinged every 2.5 s) and the sequence are intact.
        Observed live 2026-10-10: Lighter's PRL book often had no change for over 5 s. (The
        Market Overview's bid / ask do use an age limit, ``book_fresh_s``: they fall back to
        the ticker, a book subscriber has no fallback.)"""
        runtime = self._venues.get(stream.key.venue)
        if stream.book is None or runtime is None or runtime.adapter is None:
            return False
        return runtime.adapter.health().connected

    def _drop_books(self, venue: VenueId) -> None:
        for stream in list(self._streams.values()):
            if stream.key.venue == venue and stream.key.channel == "book":
                had_book = stream.book is not None
                stream.book = None
                if had_book:  # tell the engine once per drop, not on every health tick
                    self._book_invalid(stream, REASON_VENUE_DISCONNECTED)

    def _book_reset_handler(self, venue: VenueId) -> Callable[[str], None]:
        def on_reset(symbol: str) -> None:
            # The adapter restarted this book's sync (a gap, a bad book, a reconnect): the
            # pre-gap book is not the venue's state any more. Nothing is pushed; existing
            # subscribers see the book's age, new ones wait for the next snapshot.
            with contextlib.suppress(ValueError):
                stream = self._streams.get(StreamKey("book", venue, normalize_symbol(symbol)))
                if stream is not None:
                    stream.book = None
                    self._book_invalid(stream, REASON_BOOK_RESYNC)

        return on_reset

    def _ticker_max_age_s(self, runtime: _Venue) -> float:
        interval = runtime.adapter.ticker_poll_interval_s if runtime.adapter is not None else 15.0
        return max(self.config.ticker_stale_polls * interval, self.config.ticker_stale_min_s)

    def _tickers_live(self, runtime: _Venue) -> bool:
        """The last successful ticker poll is recent enough to show its rows."""
        at = runtime.tickers_updated_at
        limit = timedelta(seconds=self._ticker_max_age_s(runtime))
        return at is not None and self._clock() - at <= limit

    def _live_ticker(self, runtime: _Venue, symbol: str) -> Ticker | None:
        """The market's ticker, unless it comes from a dead feed: polls failing for too long,
        or the ticker's own venue time older than ``ticker_max_age_s``. Then the row has no
        ticker values at all (never a mid or a spread from dead data)."""
        if not self._tickers_live(runtime):
            return None
        ticker = runtime.tickers.get(symbol)
        if ticker is None:
            return None
        if self._clock() - ticker.ts > timedelta(seconds=self.config.ticker_max_age_s):
            return None
        return ticker

    def _venue_read(self) -> None:
        self._engine_state.last_venue_read_at = self._clock()

    # ================================================================== subscriptions

    def _available(self, venue: VenueId) -> _Venue:
        """The venue's runtime, or why it serves no market data (raises)."""
        if not self.enabled:
            raise MarketDataDisabled()
        venue = VenueId(venue)
        runtime = self._venues.get(venue)
        if runtime is None:
            raise VenueNotAvailable(venue, _phase_reason(venue))
        if not runtime.enabled:
            raise VenueNotAvailable(venue, runtime.disabled_reason or REASON_SWITCHED_OFF)
        return runtime

    async def subscribe(self, sink: HubSink, key: StreamKey, *, depth: int = 20) -> None:
        """Add one stream to ``sink``. Returns without waiting for the venue; the initial state
        the hub already has is pushed to the sink at once (after the caller's ack, which the
        sink's control lane sends first). A duplicate subscribe changes nothing.

        Raises MarketDataDisabled, VenueNotAvailable, UnknownMarket (only once the venue's
        markets are loaded; while loading the subscription is accepted) or
        TooManySubscriptions."""
        key = StreamKey(
            key.channel, VenueId(key.venue), normalize_symbol(key.symbol), key.timeframe
        )
        runtime = self._available(key.venue)
        if runtime.loaded and key.symbol not in runtime.markets:
            raise UnknownMarket(key.venue, key.symbol)
        keys = self._sink_keys.setdefault(sink, set())
        if key in keys:
            return
        if len(keys) >= MAX_KEYS_PER_SINK:
            raise TooManySubscriptions(
                f"This connection already has {MAX_KEYS_PER_SINK} subscriptions."
            )
        if key.channel == "ticker":
            keys.add(key)
            subs = self._ticker_subs.setdefault(sink, {})
            row = self._row(key.venue, key.symbol, self._connected_map())
            subs[(key.venue, key.symbol)] = self._row_versions.get((key.venue, key.symbol), 0)
            if row is not None:
                sink.push(key, WsTickers(tickers=[row]))
            return
        stream = self._streams.get(key)
        if stream is None:
            evict = self._room_for(runtime, key)
            # A new stream costs a venue subscribe, plus an unsubscribe when it evicts one.
            self._check_control_budget(runtime, 2 if evict is not None else 1)
            if evict is not None:
                self._drop_stream(evict)
            stream = self._new_stream(key)
        keys.add(key)
        sub = _SinkSub(sink=sink, key=key, depth=depth)
        stream.subs[sink] = sub
        if stream.grace is not None:
            stream.grace.cancel()
            stream.grace = None
        self._send_initial(stream, sub)

    async def unsubscribe(self, sink: HubSink, key: StreamKey) -> None:
        """Remove one stream from ``sink`` (a key it does not hold is fine)."""
        try:
            key = StreamKey(
                key.channel, VenueId(key.venue), normalize_symbol(key.symbol), key.timeframe
            )
        except ValueError:
            return
        self._drop_sink_key(sink, key)

    def detach(self, sink: HubSink) -> None:
        """The consumer is gone (its connection closed): drop all of its keys."""
        for key in list(self._sink_keys.get(sink, ())):
            self._drop_sink_key(sink, key)
        self._sink_keys.pop(sink, None)
        self._ticker_subs.pop(sink, None)

    def _drop_sink_key(self, sink: HubSink, key: StreamKey) -> None:
        keys = self._sink_keys.get(sink)
        if keys is None or key not in keys:
            return
        keys.discard(key)
        if key.channel == "ticker":
            subs = self._ticker_subs.get(sink)
            if subs is not None:
                subs.pop((key.venue, key.symbol), None)
            return
        stream = self._streams.get(key)
        if stream is None:
            return
        sub = stream.subs.pop(sink, None)
        if sub is not None and sub.timer is not None:
            sub.timer.cancel()
        self._start_grace(stream)

    def _start_grace(self, stream: _Stream) -> None:
        """Nothing uses ``stream`` any more: unsubscribe at the venue after the grace period
        (so switching pages, or a grid switched off and on, does not churn the venue)."""
        if stream.in_use or stream.grace is not None:
            return
        loop = asyncio.get_running_loop()
        stream.released_at = loop.time()
        stream.grace = loop.call_later(self.config.unsubscribe_grace_s, self._grace_expired, stream)

    def _grace_expired(self, stream: _Stream) -> None:
        stream.grace = None
        if self._streams.get(stream.key) is stream and not stream.in_use:
            self._drop_stream(stream)

    def _same_channel(self, key: StreamKey) -> list[_Stream]:
        """The venue's streams on ``key``'s channel, oldest first."""
        return [
            s
            for s in self._streams.values()
            if s.key.venue == key.venue and s.key.channel == key.channel
        ]

    @staticmethod
    def _too_many_message(key: StreamKey) -> str:
        return (
            f"{get_venue(key.venue).name} already has {MAX_STREAMS_PER_CHANNEL} "
            f"{key.channel} subscriptions."
        )

    def _room_for(self, runtime: _Venue, key: StreamKey) -> _Stream | None:
        """Enforce the per-venue limit of 50 venue streams per channel (pins included).

        Returns the stream to give up for the new one (one only kept alive by its grace
        period), or None when there is room; raises TooManySubscriptions when the channel is
        full of streams in use. While the venue's markets are still loading, client books
        leave room for the watchlist pins (``MAX_WATCHLIST_PINS``), so pinning them later
        never takes the venue past 50 book streams."""
        same = self._same_channel(key)
        cap = MAX_STREAMS_PER_CHANNEL
        if key.channel == "book" and not runtime.loaded:
            cap -= MAX_WATCHLIST_PINS
        if len(same) < cap:
            return None
        idle = [s for s in same if not s.in_use]
        if not idle:
            raise TooManySubscriptions(self._too_many_message(key))
        return min(idle, key=lambda s: s.released_at)

    def _make_room_for_pin(self, key: StreamKey) -> None:
        """Room for a watchlist pin under the 50-stream cap. Normally there is (client books
        leave room while loading); if a market refresh adds a watchlist market to a full
        channel, an idle stream is given up, else the newest client stream is ended with
        too_many_subscriptions: the pins (the Market Overview's prices) come first."""
        same = self._same_channel(key)
        if len(same) < MAX_STREAMS_PER_CHANNEL:
            return
        idle = [s for s in same if not s.in_use]
        if idle:
            self._drop_stream(min(idle, key=lambda s: s.released_at))
            return
        # A running grid's stream (an engine listener) is never ended for a pin.
        newest = next((s for s in reversed(same) if not s.pinned and not s.listeners), None)
        if newest is not None:
            self._fail_stream(newest, "too_many_subscriptions", self._too_many_message(key))

    def _check_control_budget(self, runtime: _Venue, needed: int) -> None:
        """Refuse a new stream when the venue's control-message budget cannot carry the venue
        calls it needs (control.py). Never evict to make room while the budget is spent."""
        headroom = runtime.control.headroom()
        if headroom is None:
            return
        # Streams accepted while the markets load subscribe at the venue once they are loaded.
        waiting = sum(
            1
            for s in self._streams.values()
            if s.key.venue == runtime.venue and s.adapter_state == "pending"
        )
        if headroom - waiting >= needed:
            return
        seconds = runtime.control.retry_after_whole_s()
        self._log.warning(
            f"control-budget:{runtime.venue.value}",
            "%s subscription changes are paced: a new stream was refused",
            runtime.venue.value,
        )
        raise TooManySubscriptions(
            f"{get_venue(runtime.venue).name} subscriptions are changing too fast; "
            f"try again in {seconds} seconds."
        )

    def _new_stream(self, key: StreamKey) -> _Stream:
        stream = _Stream(key=key)
        self._streams[key] = stream
        runtime = self._venues.get(key.venue)
        if runtime is not None and runtime.loaded:
            self._start_adapter_subscribe(stream)
        return stream

    def _drop_stream(self, stream: _Stream) -> None:
        if self._streams.get(stream.key) is stream:
            del self._streams[stream.key]
        if stream.grace is not None:
            stream.grace.cancel()
            stream.grace = None
        for sub in stream.subs.values():
            if sub.timer is not None:
                sub.timer.cancel()
        if stream.adapter_state != "pending":
            self._venues[stream.key.venue].control.enqueue()
            self._spawn(self._adapter_op(stream.key, self._do_unsubscribe, stream.key), "md:unsub")

    def _fail_stream(self, stream: _Stream, code: str, reason: str = "") -> None:
        """End a stream the hub cannot serve (the venue refused it, its market is unknown, or
        a pin needed its slot): tell its sinks (with their request id) and drop it."""
        key = stream.key
        if code == "unknown_market":
            message = unknown_market_message(key.venue, key.symbol)
        elif code == "too_many_subscriptions":
            message = reason
        else:
            message = venue_unavailable_message(key.venue, reason or "the venue refused the stream")
        for sink in list(stream.subs):
            keys = self._sink_keys.get(sink)
            if keys is not None:
                keys.discard(key)
            sink.push(key, WsError(code=code, message=message))
        stream.subs.clear()
        if stream.listeners:
            stream.book = None
            self._book_invalid(stream, message)
            if code == "venue_unavailable":
                # The venue refused the subscribe. A running grid's stream is not given up:
                # it stays registered, and the next market refresh (every 5 minutes)
                # subscribes it again. Meanwhile the engine sees no book (fail closed).
                stream.adapter_state = "pending"
                return
            # The market is gone: the engine's listeners lose this stream.
            for listener_id in list(stream.listeners):
                self._forget_handle_channel(listener_id, key)
            stream.listeners.clear()
        stream.pinned = False
        self._drop_stream(stream)

    # --- adapter calls (serialised per stream key, so an unsubscribe and a re-subscribe of the
    # same stream always reach the venue in the order they were decided; paced per venue by
    # its control budget, and skipped when no longer needed by the time their turn comes) ---

    def _start_adapter_subscribe(self, stream: _Stream) -> None:
        stream.adapter_state = "subscribing"
        self._venues[stream.key.venue].control.enqueue()
        self._spawn(self._adapter_op(stream.key, self._do_subscribe, stream), "md:sub")

    async def _adapter_op(self, key: StreamKey, op: Callable[..., Any], *args: Any) -> None:
        entry = self._op_locks.get(key)
        if entry is None:
            entry = self._op_locks[key] = _OpLock()
        entry.users += 1
        try:
            async with entry.lock:
                await op(*args)
        finally:
            entry.users -= 1
            # Nobody holds or waits for it any more: forget it, so the table never grows
            # with every stream the operator ever opened.
            if entry.users == 0 and self._op_locks.get(key) is entry:
                del self._op_locks[key]

    async def _do_subscribe(self, stream: _Stream) -> None:
        key = stream.key
        runtime = self._venues[key.venue]

        def needed() -> bool:
            return self._streams.get(key) is stream and key not in self._adapter_has

        if not await runtime.control.take(needed):
            if self._streams.get(key) is stream:
                # A newer stream took over before the old one's unsubscribe went out, so the
                # venue still serves this key (handlers route by key): nothing to send.
                stream.adapter_state = "subscribed"
            return  # or dropped before its turn
        adapter = _adapter_of(runtime)
        try:
            if key.channel == "book":
                await adapter.subscribe_book(
                    key.symbol, self.config.hub_book_depth, self._on_book_handler(key)
                )
            elif key.channel == "trades":
                await adapter.subscribe_trades(key.symbol, self._on_trade_handler(key))
            else:
                if key.timeframe is None:
                    raise ValueError("a candles stream needs a timeframe")
                await adapter.subscribe_candles(
                    key.symbol, key.timeframe, self._on_candle_handler(key)
                )
        except asyncio.CancelledError:
            raise
        except UnknownSymbolError:
            self._fail_stream(stream, "unknown_market")
            return
        except Exception as exc:
            logger.warning(
                "%s %s %s subscribe failed (%s)",
                key.venue.value,
                key.channel,
                key.symbol,
                describe_error(exc),
            )
            self._fail_stream(stream, "venue_unavailable", self._reason(exc))
            return
        self._adapter_has.add(key)
        if self._streams.get(key) is stream:
            stream.adapter_state = "subscribed"

    async def _do_unsubscribe(self, key: StreamKey) -> None:
        runtime = self._venues[key.venue]

        def needed() -> bool:
            # Not when the venue never got the subscribe, nor when a new stream for the same
            # key has been opened meanwhile (it keeps the venue subscription as it is).
            return key in self._adapter_has and key not in self._streams

        if not await runtime.control.take(needed):
            return
        self._adapter_has.discard(key)
        adapter = _adapter_of(runtime)
        try:
            await adapter.unsubscribe(key.symbol, key.channel, timeframe=key.timeframe)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "%s %s %s unsubscribe failed (%s)",
                key.venue.value,
                key.channel,
                key.symbol,
                describe_error(exc),
            )

    # --- handlers the adapters call (inline, quick, no I/O) ---

    def _on_book_handler(self, key: StreamKey) -> Callable[[OrderBook], Coroutine[Any, Any, None]]:
        async def on_book(book: OrderBook) -> None:
            self.on_book(key, book)

        return on_book

    def _on_trade_handler(self, key: StreamKey) -> Callable[[Trade], Coroutine[Any, Any, None]]:
        async def on_trade(trade: Trade) -> None:
            self.on_trade(key, trade)

        return on_trade

    def _on_candle_handler(self, key: StreamKey) -> Callable[[Candle], Coroutine[Any, Any, None]]:
        async def on_candle(candle: Candle) -> None:
            self.on_candle(key, candle)

        return on_candle

    def on_book(self, key: StreamKey, book: OrderBook) -> None:
        self._venue_read()
        stream = self._streams.get(key)  # looked up by key: the stream may have been replaced
        if stream is None:
            return
        stream.book = book
        stream.last_book_at = book.received_at
        # Engine listeners first, inline and unthrottled (D-128); then the browsers' pushes.
        if stream.listeners:
            self._deliver(stream, lambda listener: listener.on_book(book))
        for sub in list(stream.subs.values()):
            self._schedule(sub, self.config.book_push_s)

    def on_trade(self, key: StreamKey, trade: Trade) -> None:
        self._venue_read()
        stream = self._streams.get(key)
        if stream is None:
            return
        stream.trade_seq += 1
        stream.trades.append((stream.trade_seq, trade))
        if stream.listeners:
            received_at = self._clock()  # the hub's receive time (D-106 compares it)
            self._deliver(stream, lambda listener: listener.on_trade(trade, received_at))
        for sub in list(stream.subs.values()):
            self._schedule(sub, self.config.trades_push_s)

    def on_candle(self, key: StreamKey, candle: Candle) -> None:
        self._venue_read()
        stream = self._streams.get(key)
        if stream is None:
            return
        stream.bar = candle
        if candle.closed:
            # A final bar goes out at once, to everyone, never coalesced away.
            message = _candle_message(candle)
            for sub in list(stream.subs.values()):
                sub.last_candle = candle
                sub.sink.push(key, message)
            return
        for sub in list(stream.subs.values()):
            self._schedule(sub, self.config.candle_push_s)

    # --- throttled fan-out ---

    def _schedule(self, sub: _SinkSub, interval: float) -> None:
        if sub.timer is not None:
            return  # a push is already planned; it will send the newest state
        loop = asyncio.get_running_loop()
        wait = sub.last_push + interval - loop.time()
        if wait <= 0:
            self._flush(sub)
        else:
            sub.timer = loop.call_later(wait, self._flush_later, sub)

    def _flush_later(self, sub: _SinkSub) -> None:
        sub.timer = None
        self._flush(sub)

    def _flush(self, sub: _SinkSub) -> None:
        stream = self._streams.get(sub.key)
        if stream is None or stream.subs.get(sub.sink) is not sub:
            return
        message: BaseModel | None = None
        if sub.key.channel == "book":
            # A book that just arrived is live, even when the venue is not "connected" as a
            # whole: Binance is connected only when all three of its links are, and one dead
            # link must not freeze the futures books flowing on a healthy one. A book the
            # adapter reset, or the venue's disconnect dropped, is None here: nothing to send.
            if stream.book is not None and stream.book is not sub.last_book:
                message = _book_message(stream.book, sub.depth)
                sub.last_book = stream.book
        elif sub.key.channel == "trades":
            fresh = [trade for seq, trade in stream.trades if seq > sub.trade_seq]
            if fresh:
                message = WsTrades(
                    venue=sub.key.venue,
                    symbol=sub.key.symbol,
                    snapshot=False,
                    trades=[_trade_out(t) for t in fresh[-TRADES_PER_MESSAGE:]],
                )
                sub.trade_seq = stream.trade_seq
        elif stream.bar is not None and not stream.bar.closed and stream.bar is not sub.last_candle:
            message = _candle_message(stream.bar)
            sub.last_candle = stream.bar
        if message is not None:
            sub.sink.push(sub.key, message)
            sub.last_push = asyncio.get_running_loop().time()

    def _send_initial(self, stream: _Stream, sub: _SinkSub) -> None:
        """What the hub already has, at once: the book (only while it is current, never one
        from before a disconnect or a resync), the last 50 trades, the latest bar."""
        pushed = False
        if sub.key.channel == "book" and stream.book is not None and self._book_current(stream):
            sub.sink.push(sub.key, _book_message(stream.book, sub.depth))
            sub.last_book = stream.book
            pushed = True
        elif sub.key.channel == "trades":
            recent = [trade for _seq, trade in stream.trades][-TRADES_SNAPSHOT:]
            # Always sent, even empty: the first trades message after a subscribe is the
            # snapshot, so the client can replace whatever list it had.
            sub.sink.push(
                sub.key,
                WsTrades(
                    venue=sub.key.venue,
                    symbol=sub.key.symbol,
                    snapshot=True,
                    trades=[_trade_out(t) for t in recent],
                ),
            )
            sub.trade_seq = stream.trade_seq
            pushed = True
        elif sub.key.channel == "candles" and stream.bar is not None:
            sub.sink.push(sub.key, _candle_message(stream.bar))
            sub.last_candle = stream.bar
            pushed = True
        if pushed:
            sub.last_push = asyncio.get_running_loop().time()

    # ================================================================== REST views

    def _venue_state(self, runtime: _Venue) -> VenueMarketsState:
        return VenueMarketsState(
            id=runtime.venue,
            state=runtime.state,  # type: ignore[arg-type]
            market_count=len(runtime.markets),
            markets_loaded_at=runtime.markets_loaded_at,
            error=runtime.error if runtime.enabled else runtime.disabled_error,
        )

    def _sorted_markets(self, runtime: _Venue) -> list[MarketMeta]:
        return sorted(
            runtime.markets.values(), key=lambda m: (m.market_type != MarketType.PERP, m.symbol)
        )

    def markets_response(
        self, venue: VenueId | None = None, market_type: MarketType | None = None
    ) -> MarketsResponse:
        listings: list[MarketListing] = []
        for runtime in self._venues.values():
            if not runtime.enabled or (venue is not None and runtime.venue != venue):
                continue
            for meta in self._sorted_markets(runtime):
                if market_type is not None and meta.market_type != market_type:
                    continue
                listings.append(
                    MarketListing(
                        venue=meta.venue,
                        symbol=meta.symbol,
                        venue_symbol=runtime.venue_symbols.get(meta.symbol, meta.symbol),
                        market_type=meta.market_type,
                        base=meta.base,
                        quote=meta.quote,
                        tick_size=meta.tick_size,
                        lot_size=meta.lot_size,
                        min_size=meta.min_size,
                        min_notional=meta.min_notional,
                        max_leverage=meta.max_leverage,
                        maker_fee=meta.maker_fee,
                        taker_fee=meta.taker_fee,
                        max_price_sig_figs=meta.max_price_sig_figs,
                        # The static clash table only; the live 10 % price check is a
                        # watchlist feature (it needs live prices of several venues).
                        asset=asset_id(meta.venue, meta.base),
                        asset_note=known_clash_note(meta.venue, meta.base),
                    )
                )
        return MarketsResponse(
            venues=[self._venue_state(runtime) for runtime in self._venues.values()],
            markets=listings,
        )

    def watchlist_response(self) -> WatchlistResponse:
        markets = {v.venue: v.markets for v in self._venues.values() if v.enabled}
        metas = watchlist_markets(self.venues, markets)
        assets = self._watchlist_assets(metas)
        return WatchlistResponse(
            bases=list(WATCHLIST_BASES),
            entries=[
                WatchlistEntry(
                    venue=meta.venue,
                    symbol=meta.symbol,
                    base=meta.base,
                    quote=meta.quote,
                    market_type="perp",
                    asset=asset,
                    asset_note=note,
                )
                for meta, (asset, note) in zip(metas, assets, strict=True)
            ],
        )

    def _watchlist_assets(self, metas: list[MarketMeta]) -> list[tuple[str, str | None]]:
        """Each entry's cross-venue asset id and, when it is not simply the base, why.

        1. The known clashes (``DISTINCT_ASSETS``, such as Binance's PRL) get an id of their
           own. ``watchlist_markets`` already leaves them out (D-075); the note stays as a
           safety net.
        2. Entries that still share an id must agree on price: one whose live price (mark,
           else mid, else last) differs by more than 10 % from the majority of the others is
           given an id of its own too. A shared ticker is never enough to call two markets
           one coin."""
        ids = [asset_id(meta.venue, meta.base) for meta in metas]
        result: list[tuple[str, str | None]] = [
            (aid, known_clash_note(meta.venue, meta.base))
            for meta, aid in zip(metas, ids, strict=True)
        ]
        connected = self._connected_map()
        groups: dict[str, list[int]] = {}
        for index, aid in enumerate(ids):
            groups.setdefault(aid, []).append(index)
        pct = (MAX_SAME_ASSET_DIVERGENCE * 100).normalize()
        for indexes in groups.values():
            prices: dict[int, Decimal] = {}
            for index in indexes:
                price = self._reference_price(metas[index], connected)
                if price is not None:
                    prices[index] = price
            if len({metas[i].venue for i in prices}) < 2:
                continue  # one venue only: nothing to compare across venues
            agreeing = agreeing_prices(prices)
            for index in prices:
                if index not in agreeing:
                    meta = metas[index]
                    result[index] = (
                        venue_scoped_asset_id(meta.venue, meta.base),
                        f"Its price differs by more than {pct:f} % from {meta.base} on other "
                        "venues: treated as a different coin.",
                    )
        return result

    def _reference_price(
        self, meta: MarketMeta, connected: Mapping[VenueId, bool]
    ) -> Decimal | None:
        """The market's live price for identity checks: its row's mark, else mid, else last."""
        row = self._row(meta.venue, meta.symbol, connected)
        if row is None:
            return None
        for price in (row.mark, row.mid, row.last):
            if price is not None:
                return price
        return None

    def tickers_response(
        self, venue: VenueId | None = None, market_type: MarketType | None = None
    ) -> TickersResponse:
        """One row per market that has data, in the same order as ``markets_response``."""
        connected = self._connected_map()
        rows: list[MarketTicker] = []
        for runtime in self._venues.values():
            if not runtime.enabled or (venue is not None and runtime.venue != venue):
                continue
            for meta in self._sorted_markets(runtime):
                if market_type is not None and meta.market_type != market_type:
                    continue
                row = self._row(runtime.venue, meta.symbol, connected)
                if row is not None:
                    rows.append(row)
        return TickersResponse(tickers=rows, server_time=self._clock())

    def status(self) -> MarketStatusResponse:
        venues: list[VenueMarketStatus] = []
        for runtime in self._venues.values():
            adapter = runtime.adapter if runtime.enabled else None
            counts = {channel: 0 for channel in ADAPTER_CHANNELS}
            books: list[BookStatus] = []
            for stream in self._streams.values():
                if stream.key.venue != runtime.venue:
                    continue
                counts[stream.key.channel] += 1
                if stream.key.channel == "book":
                    books.append(
                        BookStatus(
                            symbol=stream.key.symbol,
                            resyncs=adapter.stats.resyncs.get(stream.key.symbol, 0)
                            if adapter
                            else 0,
                            last_update_at=stream.last_book_at,
                        )
                    )
            budget = runtime.budget if adapter is not None else None
            venues.append(
                VenueMarketStatus(
                    id=runtime.venue,
                    state=runtime.state,  # type: ignore[arg-type]
                    connected=bool(adapter is not None and adapter.health().connected),
                    links=[
                        LinkStatus(
                            name=link.name,
                            connected=link.connected,
                            last_heard_at=link.last_heard_at,
                            latency_ms=link.latency_ms,
                            reconnects=link.reconnects,
                            last_error=link.last_error,
                        )
                        for link in (adapter.link_health() if adapter is not None else [])
                    ],
                    market_count=len(runtime.markets),
                    markets_loaded_at=runtime.markets_loaded_at,
                    tickers_updated_at=runtime.tickers_updated_at,
                    subscriptions=SubscriptionCounts(**counts),
                    books=sorted(books, key=lambda b: b.symbol),
                    rest_budget=(
                        RestBudgetOut(
                            limit=budget.limit,
                            remaining=budget.remaining,
                            window_seconds=budget.window_seconds,
                            unit=adapter.rest_budget_unit,
                        )
                        if budget is not None and adapter is not None
                        else None
                    ),
                    parse_errors=adapter.stats.parse_errors if adapter is not None else 0,
                    last_error=(
                        (runtime.error or runtime.poll_error or adapter.stats.last_error)
                        if adapter is not None
                        else runtime.disabled_error
                    ),
                )
            )
        return MarketStatusResponse(enabled=self.enabled, server_time=self._clock(), venues=venues)

    # ================================================================== grid accessors

    def market_meta(self, venue: VenueId, symbol: str) -> MarketMeta:
        """A market's rules (tick, lot, minimums) for the grid API.

        Raises MarketDataDisabled, VenueNotAvailable (not a market-data venue, switched off,
        or its markets are not loaded yet: the load error when there is one, else "its
        markets are still loading", as ``candles`` does) or UnknownMarket."""
        runtime = self._available(venue)
        symbol = normalize_symbol(symbol)
        if not runtime.loaded:
            raise VenueNotAvailable(runtime.venue, runtime.error or REASON_LOADING)
        meta = runtime.markets.get(symbol)
        if meta is None:
            raise UnknownMarket(runtime.venue, symbol)
        return meta

    def live_book(self, venue: VenueId, symbol: str) -> OrderBook | None:
        """The market's book while it is current (``_book_current``: the venue is connected
        and the book was not reset since); None when nobody subscribed it or the venue is
        down. Never a frozen book passed off as live."""
        try:
            key = StreamKey("book", VenueId(venue), normalize_symbol(symbol), None)
        except ValueError:
            return None
        stream = self._streams.get(key)
        if stream is None or not self._book_current(stream):
            return None
        return stream.book

    def live_ticker(self, venue: VenueId, symbol: str) -> Ticker | None:
        """The market's ticker unless it comes from a dead feed (``_live_ticker``); None for a
        venue that serves no market data here."""
        try:
            runtime = self._venues.get(VenueId(venue))
            symbol = normalize_symbol(symbol)
        except ValueError:
            return None
        if runtime is None or not runtime.enabled:
            return None
        return self._live_ticker(runtime, symbol)

    # ================================================================== market listeners

    async def add_market_listener(
        self,
        venue: VenueId,
        symbol: str,
        listener: MarketListener,
        *,
        channels: frozenset[str] = LISTENER_CHANNELS,
    ) -> ListenerHandle:
        """Follow one market's books and/or trades for the engine (D-128; ``listeners.py``).

        Validates like ``subscribe`` (MarketDataDisabled, VenueNotAvailable, UnknownMarket once
        the markets are loaded, TooManySubscriptions) and holds every stream like a pin until
        ``remove_market_listener``. At the 50-stream cap it ends the newest browser stream of
        that venue and channel; it never ends a pin or another listener's stream. The current
        book (when the hub holds a live one) is delivered at once; past trades are not."""
        wanted = frozenset(channels)
        if not wanted or not wanted <= LISTENER_CHANNELS:
            raise ValueError("channels must be a non-empty subset of {'book', 'trades'}")
        runtime = self._available(venue)
        symbol = normalize_symbol(symbol)
        if runtime.loaded and symbol not in runtime.markets:
            raise UnknownMarket(runtime.venue, symbol)
        keys = [StreamKey(channel, runtime.venue, symbol, None) for channel in sorted(wanted)]  # type: ignore[arg-type]
        for key in keys:
            if key not in self._streams:
                self._room_for_listener(runtime, key)
        self._listener_seq += 1
        handle = ListenerHandle(
            id=self._listener_seq, venue=runtime.venue, symbol=symbol, channels=wanted
        )
        self._handles[handle.id] = handle
        for key in keys:
            stream = self._streams.get(key)
            if stream is None:
                stream = self._new_stream(key)
            stream.listeners[handle.id] = listener
            if stream.grace is not None:
                stream.grace.cancel()
                stream.grace = None
        book_stream = self._streams.get(StreamKey("book", runtime.venue, symbol, None))
        if (
            "book" in wanted
            and book_stream is not None
            and book_stream.book is not None
            and self._book_current(book_stream)
        ):
            book = book_stream.book
            self._deliver(book_stream, lambda one: one.on_book(book), only=handle.id)
        return handle

    def remove_market_listener(self, handle: ListenerHandle) -> None:
        """Stop delivering to ``handle``'s listener. A stream nothing else uses is then
        unsubscribed at the venue after the normal grace period. Unknown handles are fine."""
        if self._handles.pop(handle.id, None) is None:
            return
        for channel in handle.channels:
            stream = self._streams.get(StreamKey(channel, handle.venue, handle.symbol, None))  # type: ignore[arg-type]
            if stream is None or stream.listeners.pop(handle.id, None) is None:
                continue
            # No running loop (shutdown): nothing is unsubscribed then, which is fine.
            with contextlib.suppress(RuntimeError):
                self._start_grace(stream)

    def add_connection_listener(self, callback: ConnectionListener) -> None:
        """``callback(venue, connected, reason)`` at exactly the points the hub writes its
        debounced "market data connected / disconnected" event-log entries (alerts use it).
        It must return at once; one that raises is logged and does not stop the others."""
        self._connection_listeners.append(callback)

    def listener_errors(self) -> dict[VenueId, int]:
        """Market listener callbacks that raised, per venue (for System Monitoring)."""
        return {
            runtime.venue: runtime.listener_errors
            for runtime in self._venues.values()
            if runtime.enabled
        }

    def _room_for_listener(self, runtime: _Venue, key: StreamKey) -> None:
        """Make room for an engine listener's new stream under the 50-stream cap (D-128).

        In order: there is room; an idle stream (only kept by its grace period) is given up;
        the NEWEST browser stream of that venue and channel is ended with
        too_many_subscriptions. Pins and other listeners' streams are never ended; when only
        those remain, TooManySubscriptions. Like pins, listeners skip the control-budget
        admission check (their venue calls are still paced by it)."""
        same = self._same_channel(key)
        cap = MAX_STREAMS_PER_CHANNEL
        if key.channel == "book" and not runtime.loaded:
            cap -= MAX_WATCHLIST_PINS  # leave the watchlist pins their room while loading
        if len(same) < cap:
            return
        idle = [s for s in same if not s.in_use]
        if idle:
            self._drop_stream(min(idle, key=lambda s: s.released_at))
            return
        browsers = [s for s in same if s.subs and not s.pinned and not s.listeners]
        if browsers:
            message = f"{get_venue(key.venue).name} needs this slot for a running grid."
            self._fail_stream(browsers[-1], "too_many_subscriptions", message)
            return
        raise TooManySubscriptions(self._too_many_message(key))

    def _deliver(
        self,
        stream: _Stream,
        call: Callable[[MarketListener], None],
        *,
        only: int | None = None,
    ) -> None:
        """Call each listener of ``stream`` (or only handle ``only``). One that raises is
        logged (throttled) and counted; delivery to the others continues."""
        runtime = self._venues.get(stream.key.venue)
        for listener_id, listener in list(stream.listeners.items()):
            if only is not None and listener_id != only:
                continue
            try:
                call(listener)
            except Exception as exc:
                if runtime is not None:
                    runtime.listener_errors += 1
                self._log.warning(
                    f"listener:{stream.key.venue.value}:{type(exc).__name__}",
                    "%s %s market listener failed (%s)",
                    stream.key.venue.value,
                    stream.key.symbol,
                    describe_error(exc),
                )

    def _book_invalid(self, stream: _Stream, reason: str) -> None:
        if not stream.listeners or stream.key.channel != "book":
            return
        venue, symbol = stream.key.venue, stream.key.symbol
        self._deliver(stream, lambda listener: listener.on_book_invalid(venue, symbol, reason))

    def _forget_handle_channel(self, listener_id: int, key: StreamKey) -> None:
        handle = self._handles.get(listener_id)
        if handle is None:
            return
        left = handle.channels - {key.channel}
        if left:
            self._handles[listener_id] = ListenerHandle(
                id=handle.id, venue=handle.venue, symbol=handle.symbol, channels=left
            )
        else:
            del self._handles[listener_id]

    def _notify_connection(self, venue: VenueId, connected: bool, reason: str | None) -> None:
        for callback in list(self._connection_listeners):
            try:
                callback(venue, connected, reason)
            except Exception as exc:
                self._log.warning(
                    f"connection-listener:{type(exc).__name__}",
                    "a market data connection listener failed (%s)",
                    describe_error(exc),
                )

    # ================================================================== the paper venue's view

    def markets(self, venue: VenueId) -> list[MarketMeta]:
        """Every loaded market of ``venue`` (perps first, then by symbol). Raises like
        ``market_meta`` when the venue serves no market data or is still loading."""
        runtime = self._available(venue)
        if not runtime.loaded:
            raise VenueNotAvailable(runtime.venue, runtime.error or REASON_LOADING)
        return self._sorted_markets(runtime)

    def book_depth_cap(self, venue: VenueId) -> int:
        """How many levels a side a published book of ``venue`` can hold: the hub's depth
        (50), or fewer where the venue's book is shorter (Hyperliquid 20, D-077)."""
        depth = self.config.hub_book_depth
        return min(depth, VENUE_BOOK_LEVELS.get(VenueId(venue), depth))

    def rest_budget(self, venue: VenueId) -> RateLimitBudget | None:
        """The venue's market-data REST budget as the health loop last read it (None before
        the first read, or for a venue that serves no market data)."""
        try:
            runtime = self._venues.get(VenueId(venue))
        except ValueError:
            return None
        if runtime is None or not runtime.enabled:
            return None
        return runtime.budget

    # ================================================================== candle history

    async def candles(
        self,
        venue: VenueId,
        symbol: str,
        timeframe: Timeframe,
        *,
        limit: int = 500,
        end: datetime | None = None,
    ) -> list[Candle]:
        """Candle history from the venue, cached for a few seconds; identical concurrent
        requests share one venue call. Raises like ``subscribe`` (UnknownMarket, ...), plus
        VenueNotAvailable while the markets are not loaded or when the venue's answer could
        not be read (the adapter's VenueDataError), UnknownMarket when the adapter no longer
        knows the market, and the adapter's VenueUnavailable / VenueRateLimited."""
        runtime = self._available(venue)
        symbol = normalize_symbol(symbol)
        if not runtime.loaded:
            raise VenueNotAvailable(runtime.venue, runtime.error or REASON_LOADING)
        if symbol not in runtime.markets:
            raise UnknownMarket(runtime.venue, symbol)
        adapter = _adapter_of(runtime)
        key = (runtime.venue, symbol, Timeframe(timeframe), limit, end)
        loop = asyncio.get_running_loop()
        cached = self._candle_cache.get(key)
        if cached is not None and cached[0] > loop.time():
            return list(cached[1])
        task = self._candle_inflight.get(key)
        if task is None:
            task = asyncio.create_task(
                adapter.get_candles(symbol, Timeframe(timeframe), end=end, limit=limit)
            )
            self._candle_inflight[key] = task
            task.add_done_callback(lambda done, k=key: self._candle_done(k, done))
        # shield: a client that goes away must not cancel the call other requests share.
        try:
            result = await asyncio.shield(task)
        except VenueDataError as exc:
            # A body the adapter could not read: the venue is not usable right now (503),
            # never an internal error (contract §9.5).
            self._log.warning(
                f"candles:{runtime.venue.value}",
                "%s candle history could not be read (%s)",
                runtime.venue.value,
                describe_error(exc),
            )
            raise VenueNotAvailable(
                runtime.venue, "the venue sent a candle response that could not be read"
            ) from None
        except UnknownSymbolError:
            # The adapter's symbol map no longer has it (a market refresh dropped it).
            raise UnknownMarket(runtime.venue, symbol) from None
        return list(result)

    def _candle_done(self, key: tuple[Any, ...], task: asyncio.Task[list[Candle]]) -> None:
        self._candle_inflight.pop(key, None)
        if task.cancelled() or task.exception() is not None:
            return
        self._venue_read()
        loop = asyncio.get_running_loop()
        self._candle_cache[key] = (loop.time() + self.config.candle_cache_s, task.result())
        # Keep the cache small: drop expired entries.
        now = loop.time()
        for stale in [k for k, (expires, _rows) in self._candle_cache.items() if expires <= now]:
            self._candle_cache.pop(stale, None)
