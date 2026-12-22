"""Binance read-only market data adapter: USDⓈ-M perps and spot (Phase 2 contract §8.3).

What it serves (public, unauthenticated mainnet data only; no keys, no orders):

- **Markets** from both ``exchangeInfo`` endpoints, mapped to canonical names (``SOL-PERP`` =
  the USDT perp, ``SOL-USDC-PERP`` = the USDC perp, ``SOL/USDC`` = spot; ``parse.py``). The
  symbol map is keyed by (Binance symbol, market type), because ``SOLUSDC`` is both a perp
  and a spot pair.
- **Order books** with Binance's official snapshot + diff procedure (``book_sync.py``): only
  books that ``L2Book.build`` accepts are published, never while syncing, never crossed.
- **Trades** (``aggTrade``), **candles** (``kline``, closed exactly once on ``k.x``) and
  **tickers** (bulk REST every 30 s; funding with the per-symbol interval from fundingInfo).

Three WebSocket links (D-058), because Binance routes streams by path and a stream on the
wrong path is silently empty (docs/venues/binance.md, Gotcha 1):

    futures-public   wss://fstream.binance.com/public/stream     futures depth
    futures-market   wss://fstream.binance.com/market/stream     futures aggTrade + kline
    spot             wss://stream.binance.com:9443/stream         every spot stream

Each link pings with protocol ping frames (Binance has no app-level ping) and is reopened a
little before Binance's 24 h limit; ``health()`` is green only when all three are up.

REST is paced by two budgets at half of Binance's per-IP limits (D-064): futures 1200 and
spot 3000 weight a minute. ``X-MBX-USED-WEIGHT-1M`` from EVERY response (error responses
included) feeds back into them, and an HTTP 418 (IP ban) or 429 pauses every call to that
host for its ``Retry-After`` (default 120 s / 60 s).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any, ClassVar

import httpx2

from app.core.config import Settings
from app.domain.enums import AdapterStatus, MarketType, Timeframe, VenueId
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
from app.venues.binance.book_sync import FUTURES_RULES, SPOT_RULES, Action, DepthSync, Outcome
from app.venues.binance.constants import (
    DEPTH_PATH,
    DEPTH_SNAPSHOT_LIMIT,
    FUNDING_INFO_BUDGET,
    FUNDING_INFO_REFRESH_S,
    FUNDING_INFO_RETRY_S,
    FUNDING_INFO_WINDOW_S,
    FUTURES_BOOK_TICKER,
    FUTURES_EXCHANGE_INFO,
    FUTURES_FUNDING_INFO,
    FUTURES_PREMIUM_INDEX,
    FUTURES_TICKER_24HR,
    FUTURES_TIME,
    KLINES_MAX_LIMIT,
    KLINES_PATH,
    LINK_MAX_AGE_S,
    LINK_NAMES,
    LINK_URLS,
    MARKET_DATA_BUDGET,
    MAX_BOOK_DEPTH,
    PAUSE_DEFAULT_S,
    PER_SYMBOL_TICKERS_MAX,
    REST_URLS,
    SERVER_WEIGHT_LIMIT,
    SHUTDOWN_STREAM,
    SNAPSHOT_TIMEOUT_S,
    SPOT_BOOK_TICKER,
    SPOT_EXCHANGE_INFO,
    SPOT_EXCHANGE_INFO_PARAMS,
    SPOT_TICKER_24HR,
    STREAM_ROUTES,
    TICKER_POLL_INTERVAL_S,
    W_DEPTH_SNAPSHOT,
    W_FUTURES_BOOK_TICKER_ALL,
    W_FUTURES_BOOK_TICKER_ONE,
    W_FUTURES_EXCHANGE_INFO,
    W_FUTURES_PREMIUM_INDEX_ALL,
    W_FUTURES_PREMIUM_INDEX_ONE,
    W_FUTURES_TICKER_24HR_ALL,
    W_FUTURES_TICKER_24HR_ONE,
    W_FUTURES_TIME,
    W_SPOT_BOOK_TICKER_ALL,
    W_SPOT_BOOK_TICKER_SYMBOLS,
    W_SPOT_EXCHANGE_INFO,
    W_SPOT_TICKER_24HR_ALL,
    W_SPOT_TICKER_24HR_PER_SYMBOL,
    WEIGHT_HEADER,
    WEIGHT_HEADER_IGNORED_PATHS,
    Product,
    depth_stream,
    kline_stream,
    klines_weight,
    product_of,
    trade_stream,
)
from app.venues.binance.parse import (
    VENUE,
    DepthEvent,
    ParsedMarkets,
    TickerBatch,
    build_futures_tickers,
    build_spot_tickers,
    parse_agg_trade,
    parse_depth_event,
    parse_depth_snapshot,
    parse_funding_intervals,
    parse_futures_markets,
    parse_premium_index,
    parse_rest_klines,
    parse_server_time,
    parse_spot_markets,
    parse_ws_kline,
)
from app.venues.binance.streams import StreamSet
from app.venues.common.backoff import Backoff
from app.venues.common.book import ResyncGuard
from app.venues.common.budget import WeightBudget
from app.venues.common.candles import EPOCH, VenueClock
from app.venues.common.jsonparse import ms_to_dt
from app.venues.common.link import WsLink, describe_error
from app.venues.common.logthrottle import ThrottledLog
from app.venues.common.readonly import ReadOnlyTradingMixin
from app.venues.common.rest import RestClient, retry_after_seconds
from app.venues.common.symbol_map import MarketRef, SymbolMap
from app.venues.common.transport import Transport
from app.venues.errors import (
    BookOutOfSync,
    UnknownSymbolError,
    VenueDataError,
    VenueRateLimited,
    VenueUnavailable,
    short_text,
)

logger = logging.getLogger(__name__)

_PRODUCT_BY_HOST: dict[str, Product] = {
    httpx2.URL(url).host: product for product, url in REST_URLS.items()
}
_ONE_MS = timedelta(milliseconds=1)


def _ms_ceil(at: datetime) -> int:
    """``at`` as whole milliseconds since 1970, rounded UP (exact integer arithmetic)."""
    whole, rest = divmod(require_aware_to_utc(at) - EPOCH, _ONE_MS)
    return whole + (1 if rest else 0)


class _HttpObserver(httpx2.AsyncBaseTransport):
    """Sees every Binance HTTP response before ``RestClient`` turns errors into exceptions.

    That is the only place where both the usage header of a 429/418 answer and the status of
    a ban are visible. It never changes a request or a response."""

    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        on_response: Callable[[httpx2.Request, httpx2.Response], None],
    ) -> None:
        self._inner = inner
        self._on_response = on_response

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        self._on_response(request, response)
        return response

    async def aclose(self) -> None:
        # Deliberately nothing: RestClient re-creates its client after aclose(), and the
        # adapter closes the inner transport it owns itself (in close()).
        return None


@dataclass
class _BookEntry:
    symbol: str  # canonical
    venue_symbol: str
    product: Product
    link: str
    stream: str
    depth: int
    handler: BookHandler
    sync: DepthSync
    generation: int = 0  # bumped on every restart: a late snapshot of an old attempt is ignored
    task: asyncio.Task[None] | None = None  # the snapshot fetch, or a delayed resync


@dataclass
class _TradeEntry:
    symbol: str
    link: str
    stream: str
    handler: TradeHandler
    last_agg_id: int | None = None  # aggregate trade ids only grow: anything older is a repeat


@dataclass
class _CandleEntry:
    symbol: str
    timeframe: Timeframe
    link: str
    stream: str
    handler: CandleHandler
    last_open: datetime | None = None
    last_closed: datetime | None = None  # a closed bar is published exactly once


@dataclass
class _FundingIntervals:
    hours: dict[str, int] = field(default_factory=dict)  # Binance symbol -> interval
    loaded_at: float | None = None  # monotonic
    failed_at: float | None = None  # monotonic


class BinanceAdapter(ReadOnlyTradingMixin, VenueAdapter):
    venue_id: ClassVar[VenueId] = VenueId.BINANCE
    status: ClassVar[AdapterStatus] = AdapterStatus.READ_ONLY
    ticker_poll_interval_s: ClassVar[float] = TICKER_POLL_INTERVAL_S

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
        # Link tunables: tests shorten them on the instance before connect().
        self.link_ping_interval_s = 2.5
        self.link_dead_after_s = 10.0
        self.link_max_age_s = LINK_MAX_AGE_S
        self.link_backoff: Backoff | None = None

        self._budgets = {
            product: WeightBudget(MARKET_DATA_BUDGET[product], monotonic=mono, venue=VENUE)
            for product in Product
        }
        self._funding_budget = WeightBudget(
            FUNDING_INFO_BUDGET, window_s=FUNDING_INFO_WINDOW_S, monotonic=mono, venue=VENUE
        )
        self._server_limits = dict(SERVER_WEIGHT_LIMIT)
        self._paused_until: dict[Product, float] = {}
        self._rest: dict[Product, RestClient] = {}
        self._http_observer: _HttpObserver | None = None
        self._http_owned: httpx2.AsyncBaseTransport | None = None  # created (and closed) here

        self._venue_clock = VenueClock(monotonic=mono)
        self._guard = ResyncGuard(monotonic=mono, label="binance")
        self._throttled = ThrottledLog(logger, monotonic=mono)
        self._symbol_map: SymbolMap | None = None
        self._metas: dict[str, MarketMeta] = {}
        self._funding = _FundingIntervals()
        self._funding_lock = asyncio.Lock()

        self._stream_sets = {name: StreamSet(name, monotonic=mono) for name in LINK_NAMES}
        self._ws_links: dict[str, WsLink] = {}
        self._refresh_tasks: dict[str, asyncio.Task[None]] = {}
        self._books: dict[str, _BookEntry] = {}
        self._trades: dict[str, _TradeEntry] = {}
        self._candles: dict[tuple[str, Timeframe], _CandleEntry] = {}
        self._links_started = False

    # ================================================================== lifecycle

    @property
    def stream_sets(self) -> dict[str, StreamSet]:
        """The streams each link carries, by link name (System Monitoring, tests)."""
        return dict(self._stream_sets)

    @property
    def venue_now(self) -> datetime | None:
        """Binance's clock as last seen (None before any venue timestamp)."""
        return self._venue_clock.now()

    async def connect(self) -> None:
        """Load the markets (raises on failure), sync the venue clock and the funding
        intervals (best effort), then open the three links in the background."""
        await self.get_markets()
        try:
            body = await self._get(Product.FUTURES, FUTURES_TIME, weight=W_FUTURES_TIME)
            self._venue_clock.observe(parse_server_time(body))
        except (VenueUnavailable, VenueRateLimited, VenueDataError) as exc:
            # Not fatal: every stream event's "E" feeds the clock too.
            self._note_error(f"server time: {describe_error(exc)}")
        await self._refresh_funding_intervals(force=True)
        if not self._links_started:
            await self._start_links()

    async def close(self) -> None:
        """Close the links and HTTP clients and cancel every task. Idempotent; subscriptions
        are kept and re-sent by the next connect()."""
        await asyncio.gather(
            *(streams.stop() for streams in self._stream_sets.values()), return_exceptions=True
        )
        # Links first: once they are stopped no frame can start a new snapshot task.
        links, self._ws_links = list(self._ws_links.values()), {}
        await asyncio.gather(*(link.stop() for link in links), return_exceptions=True)
        self._links_started = False
        tasks = list(self._refresh_tasks.values())
        self._refresh_tasks.clear()
        for entry in self._books.values():
            if entry.task is not None:
                tasks.append(entry.task)
            self._restart_book(entry)  # cancels its snapshot fetch or delayed resync
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1.0)
        clients, self._rest = list(self._rest.values()), {}
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)
        owned, self._http_owned = self._http_owned, None
        self._http_observer = None
        if owned is not None:
            with contextlib.suppress(Exception):
                await owned.aclose()

    async def _start_links(self) -> None:
        for name in LINK_NAMES:
            link = WsLink(
                name=name,
                url=LINK_URLS[name],
                venue_id=VENUE,
                transport=self.transport,
                on_message=self._frame_handler(name),
                on_open=self._open_handler(name),
                app_ping=None,  # Binance has no app ping: the link sends protocol pings
                ping_interval_s=self.link_ping_interval_s,
                dead_after_s=self.link_dead_after_s,
                backoff=self.link_backoff,
            )
            self._ws_links[name] = link
            self._stream_sets[name].attach(link.send_json)
            self.register_link(link.health)
        for name, link in self._ws_links.items():
            await link.start()
            self._stream_sets[name].start()
        self._links_started = True

    def _open_handler(self, name: str) -> Callable[[], Awaitable[None]]:
        async def on_open() -> None:
            # A new socket carries nothing and continues no sequence: every book on this link
            # starts its sync from scratch, then every wanted stream is subscribed again.
            for entry in self._books.values():
                if entry.link == name:
                    self._restart_book(entry)
            await self._stream_sets[name].resend_all()
            self._schedule_refresh(name)

        return on_open

    def _schedule_refresh(self, name: str) -> None:
        """Reopen the link before Binance drops it at 24 h (cleaner than a dropped socket)."""
        old = self._refresh_tasks.pop(name, None)
        if old is not None and old is not asyncio.current_task():
            old.cancel()
        self._refresh_tasks[name] = asyncio.create_task(
            self._refresh_later(name), name=f"binance-refresh:{name}"
        )

    async def _refresh_later(self, name: str) -> None:
        await asyncio.sleep(self.link_max_age_s)
        link = self._ws_links.get(name)
        if link is not None:
            await link.reconnect("scheduled reconnect before Binance's 24 h limit")

    # ================================================================== REST plumbing

    def _client(self, product: Product) -> RestClient:
        client = self._rest.get(product)
        if client is None:
            if self._http_observer is None:
                inner = self.transport.http
                if inner is None:
                    # The same transport httpx2.AsyncClient builds by default (system trust
                    # store via truststore); owned here so close() can release it.
                    inner = self._http_owned = httpx2.AsyncHTTPTransport()
                self._http_observer = _HttpObserver(inner, self._on_http_response)
            client = RestClient(
                venue_id=VENUE,
                base_url=REST_URLS[product],
                budget=self._budgets[product],
                transport=dataclasses.replace(self.transport, http=self._http_observer),
            )
            self._rest[product] = client
        return client

    def _check_pause(self, product: Product) -> None:
        left = self._paused_until.get(product, 0.0) - self.transport.monotonic()
        if left > 0:
            raise VenueRateLimited(
                left,
                venue=VENUE,
                message=f"Binance {product.value} REST is paused after HTTP 418/429; "
                f"retry in {left:.0f} s",
            )

    async def _get(
        self, product: Product, path: str, *, params: dict[str, Any] | None = None, weight: int
    ) -> Any:
        self._check_pause(product)  # before taking any budget
        body, _headers = await self._client(product).get(path, params=params, weight=weight)
        return body

    def _on_http_response(self, request: httpx2.Request, response: httpx2.Response) -> None:
        product = _PRODUCT_BY_HOST.get(request.url.host)
        if product is None:
            return
        used = response.headers.get(WEIGHT_HEADER)
        if used is not None and request.url.path not in WEIGHT_HEADER_IGNORED_PATHS:
            with contextlib.suppress(ValueError):
                self._budgets[product].note_server_usage(
                    int(used.strip()), self._server_limits[product]
                )
        status = response.status_code
        if status in PAUSE_DEFAULT_S:
            seconds = retry_after_seconds(response.headers, PAUSE_DEFAULT_S[status])
            until = self.transport.monotonic() + seconds
            self._paused_until[product] = max(self._paused_until.get(product, 0.0), until)
            what = "IP ban" if status == 418 else "rate limit"
            text = (
                f"HTTP {status} ({what}) from Binance {product.value}: every "
                f"{product.value} REST call paused for {seconds:.0f} s"
            )
            self._note_error(text)
            self._throttled.warning(f"pause:{product.value}:{status}", "%s", text)

    async def _get_all(self, *calls: Awaitable[Any]) -> list[Any]:
        """Await every call (none is left running); raise the first failure."""
        results = await asyncio.gather(*calls, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return list(results)

    # ================================================================== metadata

    async def get_markets(self) -> list[MarketMeta]:
        futures_info, spot_info = await self._get_all(
            self._get(Product.FUTURES, FUTURES_EXCHANGE_INFO, weight=W_FUTURES_EXCHANGE_INFO),
            self._get(
                Product.SPOT,
                SPOT_EXCHANGE_INFO,
                params=dict(SPOT_EXCHANGE_INFO_PARAMS),
                weight=W_SPOT_EXCHANGE_INFO,
            ),
        )
        futures = parse_futures_markets(futures_info)
        spot = parse_spot_markets(spot_info)
        self._log_markets(Product.FUTURES, futures)
        self._log_markets(Product.SPOT, spot)
        symbol_map = SymbolMap.build(
            VENUE, futures.refs + spot.refs, bases=self._settings.market_data_bases
        )
        metas = [meta for meta in futures.metas + spot.metas if meta.symbol in symbol_map]
        self._symbol_map = symbol_map
        self._metas = {meta.symbol: meta for meta in metas}
        return metas

    def _log_markets(self, product: Product, parsed: ParsedMarkets) -> None:
        if parsed.server_weight_limit is not None:
            self._server_limits[product] = parsed.server_weight_limit
        if parsed.invalid:
            self.stats.parse_errors += len(parsed.invalid)
            self._throttled.warning(
                f"markets-invalid:{product.value}",
                "Binance %s: %d markets skipped because they did not parse: %s",
                product.value,
                len(parsed.invalid),
                "; ".join(parsed.invalid[:5]),
            )
        if parsed.off_grid:
            self._throttled.warning(
                f"markets-off-grid:{product.value}",
                "Binance %s: %d markets left out because minPrice/minQty is off the tick/step "
                "grid (D-061): %s",
                product.value,
                len(parsed.off_grid),
                ", ".join(parsed.off_grid[:10]),
            )
        logger.info(
            "Binance %s: %d markets listed, %d left out on purpose",
            product.value,
            len(parsed.metas),
            len(parsed.excluded),
        )

    def _map(self) -> SymbolMap:
        if self._symbol_map is None:
            raise VenueUnavailable("Binance markets are not loaded yet", venue=VENUE)
        return self._symbol_map

    def _ref(self, symbol: str) -> MarketRef:
        if self._symbol_map is None:
            raise UnknownSymbolError(VENUE, symbol)
        return self._symbol_map.ref(symbol)

    def _refs(self) -> list[MarketRef]:
        symbol_map = self._map()
        return [symbol_map.ref(symbol) for symbol in symbol_map.symbols]

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        return self._metas[self._ref(symbol).symbol]

    def to_venue_symbol(self, symbol: str) -> str:
        return self._ref(symbol).venue_symbol

    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        if self._symbol_map is None:
            raise UnknownSymbolError(VENUE, venue_symbol)
        return self._symbol_map.from_venue(venue_symbol, market_type)

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        """The budget with the lower remaining share (futures or spot)."""
        now = self.transport.clock()
        snapshots = [budget.snapshot(VENUE, now) for budget in self._budgets.values()]
        return min(snapshots, key=lambda snap: Fraction(snap.remaining, snap.limit))

    # ================================================================== funding

    async def _refresh_funding_intervals(self, *, force: bool = False) -> None:
        """fundingInfo at connect and every 30 minutes (best effort: a failure only means no
        funding until the next try, never an assumed interval)."""
        async with self._funding_lock:
            now = self.transport.monotonic()
            state = self._funding
            fresh = state.loaded_at is not None and now - state.loaded_at < FUNDING_INFO_REFRESH_S
            if fresh and not force:
                return
            if state.failed_at is not None and now - state.failed_at < FUNDING_INFO_RETRY_S:
                return
            try:
                self._check_pause(Product.FUTURES)
                await self._funding_budget.acquire(1)  # its own 500-per-5-min budget
                body = await self._get(Product.FUTURES, FUTURES_FUNDING_INFO, weight=0)
                hours, errors = parse_funding_intervals(body)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state.failed_at = self.transport.monotonic()
                self._note_error(f"fundingInfo: {describe_error(exc)}")
                self._throttled.warning(
                    "funding-info", "Binance fundingInfo failed (%s)", describe_error(exc)
                )
                return
            self.stats.parse_errors += errors
            state.hours = hours
            state.loaded_at = self.transport.monotonic()
            state.failed_at = None

    async def get_funding(self, symbol: str) -> FundingRate:
        ref = self._ref(symbol)
        if ref.market_type != MarketType.PERP:
            raise ValueError(f"{ref.symbol} is a spot market: only perps have funding")
        await self._refresh_funding_intervals()
        hours = self._funding.hours.get(ref.venue_symbol)
        if hours is None:
            raise VenueDataError(
                f"{ref.symbol} has no interval in fundingInfo (an interval is never assumed)",
                field="fundingIntervalHours",
                venue=VENUE,
            )
        body = await self._get(
            Product.FUTURES,
            FUTURES_PREMIUM_INDEX,
            params={"symbol": ref.venue_symbol},
            weight=W_FUTURES_PREMIUM_INDEX_ONE,
        )
        rate = parse_premium_index(body, ref.symbol, hours)
        self._venue_clock.observe(rate.ts)
        return rate

    # ================================================================== tickers

    async def get_tickers(self) -> list[Ticker]:
        """Bulk futures and spot tickers. When one product fails, the other's rows are still
        returned (and the failure is in stats.last_error); when both fail, the first error
        is raised."""
        refs = self._refs()
        await self._refresh_funding_intervals()
        received_at = self.transport.clock()
        results = await asyncio.gather(
            self._futures_tickers(refs, received_at),
            self._spot_tickers(refs, received_at),
            return_exceptions=True,
        )
        tickers: list[Ticker] = []
        failures: list[tuple[Product, Exception]] = []
        for product, result in zip((Product.FUTURES, Product.SPOT), results, strict=True):
            if isinstance(result, Exception):
                failures.append((product, result))
            elif isinstance(result, BaseException):
                raise result  # cancellation and the like are never swallowed
            else:
                tickers.extend(result)
        if len(failures) == len(results):
            raise failures[0][1]
        for product, exc in failures:
            self._note_error(f"{product.value} tickers: {describe_error(exc)}")
        return tickers

    def _narrow(self, refs: list[MarketRef], market_type: MarketType) -> list[str] | None:
        """The venue symbols to ask for one by one, or None for the bulk (all-symbol) calls.

        Only when MARKET_DATA_BASES narrows the markets (D-151) and few are left: then the
        venue sends just those rows instead of every coin's."""
        if not self._settings.market_data_bases:
            return None
        names = [ref.venue_symbol for ref in refs if ref.market_type == market_type]
        return names if len(names) <= PER_SYMBOL_TICKERS_MAX else None

    async def _futures_tickers(self, refs: list[MarketRef], received_at: datetime) -> list[Ticker]:
        names = self._narrow(refs, MarketType.PERP)
        if names is not None:
            if not names:
                return []
            calls = [
                call
                for name in names
                for call in (
                    self._get(
                        Product.FUTURES,
                        FUTURES_TICKER_24HR,
                        params={"symbol": name},
                        weight=W_FUTURES_TICKER_24HR_ONE,
                    ),
                    self._get(
                        Product.FUTURES,
                        FUTURES_BOOK_TICKER,
                        params={"symbol": name},
                        weight=W_FUTURES_BOOK_TICKER_ONE,
                    ),
                    self._get(
                        Product.FUTURES,
                        FUTURES_PREMIUM_INDEX,
                        params={"symbol": name},
                        weight=W_FUTURES_PREMIUM_INDEX_ONE,
                    ),
                )
            ]
            rows = await self._get_all(*calls)
            stats, books, premiums = rows[0::3], rows[1::3], rows[2::3]
        else:
            stats, books, premiums = await self._get_all(
                self._get(Product.FUTURES, FUTURES_TICKER_24HR, weight=W_FUTURES_TICKER_24HR_ALL),
                self._get(Product.FUTURES, FUTURES_BOOK_TICKER, weight=W_FUTURES_BOOK_TICKER_ALL),
                self._get(
                    Product.FUTURES, FUTURES_PREMIUM_INDEX, weight=W_FUTURES_PREMIUM_INDEX_ALL
                ),
            )
        batch = build_futures_tickers(
            stats,
            books,
            premiums,
            refs=refs,
            intervals=self._funding.hours,
            received_at=received_at,
        )
        return self._take_batch(batch, venue_times=True)

    async def _spot_tickers(self, refs: list[MarketRef], received_at: datetime) -> list[Ticker]:
        names = self._narrow(refs, MarketType.SPOT)
        if names is not None:
            if not names:
                return []
            # Binance wants the list as compact JSON: symbols=["BTCUSDT","BTCUSDC"].
            listed = "[" + ",".join(f'"{name}"' for name in names) + "]"
            stats, books = await self._get_all(
                self._get(
                    Product.SPOT,
                    SPOT_TICKER_24HR,
                    params={"type": "MINI", "symbols": listed},
                    weight=W_SPOT_TICKER_24HR_PER_SYMBOL * len(names),
                ),
                self._get(
                    Product.SPOT,
                    SPOT_BOOK_TICKER,
                    params={"symbols": listed},
                    weight=W_SPOT_BOOK_TICKER_SYMBOLS,
                ),
            )
        else:
            stats, books = await self._get_all(
                self._get(
                    Product.SPOT,
                    SPOT_TICKER_24HR,
                    params={"type": "MINI"},
                    weight=W_SPOT_TICKER_24HR_ALL,
                ),
                self._get(Product.SPOT, SPOT_BOOK_TICKER, weight=W_SPOT_BOOK_TICKER_ALL),
            )
        batch = build_spot_tickers(stats, books, refs=refs, received_at=received_at)
        return self._take_batch(batch, venue_times=False)

    def _take_batch(self, batch: TickerBatch, *, venue_times: bool) -> list[Ticker]:
        self.stats.parse_errors += batch.errors
        for symbol in batch.crossed:
            self._throttled.warning(
                f"crossed-ticker:{symbol}",
                "Binance %s ticker is crossed or locked; its bid/ask were dropped",
                symbol,
            )
        if venue_times and batch.tickers:
            self._venue_clock.observe(max(ticker.ts for ticker in batch.tickers))
        return list(batch.tickers)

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
        """One klines call (Binance returns up to 1000 bars per call, our maximum, so no
        paging is needed). ``closed`` comes from the venue clock (D-062)."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be 1 to 1000")
        tf = Timeframe(timeframe)
        ref = self._ref(symbol)
        product = product_of(ref.market_type)
        if start is not None and end is not None and start >= end:
            return []
        params: dict[str, Any] = {
            "symbol": ref.venue_symbol,
            "interval": tf.value,
            "limit": min(limit, KLINES_MAX_LIMIT),
        }
        if start is not None:
            params["startTime"] = _ms_ceil(start)  # Binance filters on the open time
        if end is not None:
            params["endTime"] = _ms_ceil(end) - 1  # inclusive on Binance: open_time < end
        body = await self._get(
            product, KLINES_PATH[product], params=params, weight=klines_weight(product, limit)
        )
        candles, errors = parse_rest_klines(body, ref.symbol, tf, self._venue_clock.now())
        self.stats.parse_errors += errors
        if end is not None:
            candles = [c for c in candles if c.open_time < end]
        if start is not None:
            candles = [c for c in candles if c.open_time >= start]
            return candles[:limit]  # from start onwards, like the venue
        return candles[-limit:]

    # ================================================================== subscriptions

    def _route(self, product: Product, channel: str) -> str:
        return STREAM_ROUTES[(product, channel)]

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        if (
            isinstance(depth, bool)
            or not isinstance(depth, int)
            or not 1 <= depth <= MAX_BOOK_DEPTH
        ):
            raise ValueError(f"depth must be 1 to {MAX_BOOK_DEPTH}")
        ref = self._ref(symbol)
        entry = self._books.get(ref.symbol)
        if entry is not None:  # one handler per stream: a second subscribe replaces it
            entry.handler, entry.depth = on_book, depth
            return
        product = product_of(ref.market_type)
        entry = _BookEntry(
            symbol=ref.symbol,
            venue_symbol=ref.venue_symbol,
            product=product,
            link=self._route(product, "book"),
            stream=depth_stream(ref.venue_symbol),
            depth=depth,
            handler=on_book,
            sync=DepthSync(FUTURES_RULES if product == Product.FUTURES else SPOT_RULES),
        )
        self._books[ref.symbol] = entry
        self._stream_sets[entry.link].add(entry.stream, self._depth_handler(ref.symbol))

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        ref = self._ref(symbol)
        entry = self._trades.get(ref.symbol)
        if entry is not None:
            entry.handler = on_trade
            return
        product = product_of(ref.market_type)
        entry = _TradeEntry(
            symbol=ref.symbol,
            link=self._route(product, "trades"),
            stream=trade_stream(ref.venue_symbol),
            handler=on_trade,
        )
        self._trades[ref.symbol] = entry
        self._stream_sets[entry.link].add(entry.stream, self._trade_handler(ref.symbol))

    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        tf = Timeframe(timeframe)
        ref = self._ref(symbol)
        key = (ref.symbol, tf)
        entry = self._candles.get(key)
        if entry is not None:
            entry.handler = on_candle
            return
        product = product_of(ref.market_type)
        entry = _CandleEntry(
            symbol=ref.symbol,
            timeframe=tf,
            link=self._route(product, "candles"),
            stream=kline_stream(ref.venue_symbol, tf),
            handler=on_candle,
        )
        self._candles[key] = entry
        self._stream_sets[entry.link].add(entry.stream, self._kline_handler(key))

    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        check_stream_args(channel, timeframe)
        try:
            # Not through the symbol map: a market that left the map at a refresh must still
            # be removable. Unsubscribing something we do not have is a no-op.
            canonical = normalize_symbol(symbol)
        except ValueError:
            return
        removed: _BookEntry | _TradeEntry | _CandleEntry | None
        if channel == "book":
            removed = self._books.pop(canonical, None)
            if removed is not None:
                self._restart_book(removed)  # cancels a snapshot in flight
        elif channel == "trades":
            removed = self._trades.pop(canonical, None)
        elif timeframe is not None:  # always set for candles (check_stream_args)
            removed = self._candles.pop((canonical, Timeframe(timeframe)), None)
        else:
            removed = None
        if removed is not None:
            self._stream_sets[removed.link].remove(removed.stream)

    # ================================================================== stream frames

    def _frame_handler(self, name: str) -> Callable[[Any, datetime], Awaitable[None]]:
        async def on_frame(message: Any, received_at: datetime) -> None:
            await self._on_frame(name, message, received_at)

        return on_frame

    async def _on_frame(self, name: str, message: Any, received_at: datetime) -> None:
        streams = self._stream_sets[name]
        if not isinstance(message, dict):
            self._count_parse_error(f"{name}: a frame that is not an object")
            return
        stream = message.get("stream")
        if isinstance(stream, str):
            data = message.get("data")
            if not isinstance(data, dict):
                self._count_parse_error(f"{name} {stream}: a frame without data")
                return
            self._observe_event_time(data.get("E"))
            if stream == SHUTDOWN_STREAM or data.get("e") == "serverShutdown":
                logger.info("Binance %s link: serverShutdown received; reconnecting", name)
                link = self._ws_links.get(name)
                if link is not None:
                    await link.reconnect("venue shutdown (serverShutdown)")
                return
            handler = streams.handler(stream)
            if handler is not None:  # None: a late frame of a stream we just dropped
                await handler(data, received_at)
            return
        if "result" in message and "id" in message:
            streams.on_ack(message["id"])
            return
        error = message.get("error")
        if not isinstance(error, dict) and "code" in message and "msg" in message:
            error = message  # Binance's error frames come in both shapes
        if isinstance(error, dict):
            text = (
                f"Binance {name} link refused {streams.describe(message.get('id'))}: "
                f"{short_text(error.get('msg'), 120)} (code {error.get('code')})"
            )
            self._note_error(text)
            self._throttled.warning(f"refused:{name}", "%s", text)

    def _observe_event_time(self, event_ms: object) -> None:
        if isinstance(event_ms, int) and not isinstance(event_ms, bool) and event_ms > 0:
            with contextlib.suppress(VenueDataError):
                self._venue_clock.observe(ms_to_dt(event_ms))

    # --- order books -----------------------------------------------------------------

    def _depth_handler(self, symbol: str) -> Callable[[Any, datetime], Awaitable[None]]:
        async def on_depth(data: Any, received_at: datetime) -> None:
            entry = self._books.get(symbol)
            if entry is None:
                return
            try:
                event = parse_depth_event(
                    data, received_at, futures=entry.product == Product.FUTURES
                )
            except VenueDataError as exc:
                self._count_parse_error(f"depth {symbol}: {exc}")
                self._resync(entry, f"unreadable diff event ({exc})")  # the chain is broken
                return
            await self._act(entry, entry.sync.on_event(event))

        return on_depth

    async def _act(self, entry: _BookEntry, outcome: Outcome) -> None:
        if outcome.action == Action.FETCH_SNAPSHOT:
            self._cancel_task(entry)
            generation = entry.generation
            entry.task = asyncio.create_task(
                self._fetch_snapshot(entry, generation), name=f"binance-snapshot:{entry.symbol}"
            )
        elif outcome.action == Action.PUBLISH and outcome.event is not None:
            await self._publish_book(entry, outcome.event)
        elif outcome.action == Action.RESYNC:
            self._resync(entry, outcome.reason)

    async def _publish_book(self, entry: _BookEntry, event: DepthEvent) -> None:
        try:
            book = entry.sync.book.build(
                venue=VENUE,
                symbol=entry.symbol,
                depth=entry.depth,
                ts=event.event_time,
                received_at=event.received_at,
                seq=event.final_id,
            )
        except BookOutOfSync as exc:  # crossed, locked or unsorted: never published
            self._resync(entry, str(exc))
            return
        await entry.handler(book)

    async def _fetch_snapshot(self, entry: _BookEntry, generation: int) -> None:
        """Step 2 of the official procedure, in its own task: the reader keeps buffering."""
        try:
            body = await asyncio.wait_for(
                self._get(
                    entry.product,
                    DEPTH_PATH[entry.product],
                    params={"symbol": entry.venue_symbol, "limit": DEPTH_SNAPSHOT_LIMIT},
                    weight=W_DEPTH_SNAPSHOT[entry.product],
                ),
                SNAPSHOT_TIMEOUT_S,
            )
            snapshot = parse_depth_snapshot(body)
        except asyncio.CancelledError:
            raise
        except VenueRateLimited as exc:
            if self._current(entry, generation):
                self._resync(entry, "depth snapshot rate-limited", min_wait=exc.retry_after_s)
            return
        except TimeoutError:
            if self._current(entry, generation):
                self._resync(entry, f"depth snapshot slower than {SNAPSHOT_TIMEOUT_S:.0f} s")
            return
        except Exception as exc:
            if isinstance(exc, VenueDataError):
                self._count_parse_error(f"depth snapshot {entry.symbol}: {exc}")
            if self._current(entry, generation):
                self._resync(entry, f"depth snapshot failed ({describe_error(exc)})")
            return
        if not self._current(entry, generation):
            return  # restarted (or unsubscribed) while the snapshot was on its way
        if snapshot.event_time is not None:
            self._venue_clock.observe(snapshot.event_time)
        try:
            await self._act(entry, entry.sync.on_snapshot(snapshot))
        except Exception as exc:  # the hub's handler: log it, the stream goes on
            self._throttled.warning(
                f"book-handler:{entry.symbol}",
                "Binance %s book handler failed (%s)",
                entry.symbol,
                describe_error(exc),
            )

    def _current(self, entry: _BookEntry, generation: int) -> bool:
        return self._books.get(entry.symbol) is entry and entry.generation == generation

    def _cancel_task(self, entry: _BookEntry) -> None:
        task, entry.task = entry.task, None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _restart_book(self, entry: _BookEntry) -> None:
        """Start a book's sync from scratch (reconnect, unsubscribe, close): not a resync."""
        entry.generation += 1
        self._cancel_task(entry)
        entry.sync.reset()
        self.book_reset(entry.symbol)

    def _resync(self, entry: _BookEntry, reason: str, *, min_wait: float = 0.0) -> None:
        """The book can no longer be trusted: stop publishing it and sync again, paced by the
        ResyncGuard (at most 5 resyncs a minute, then a 30 s rest)."""
        entry.generation += 1
        self._cancel_task(entry)
        entry.sync.pause()  # nothing is published until the new sync completes
        self.book_reset(entry.symbol)
        self._throttled.warning(
            f"resync:{entry.symbol}", "Binance %s order book resync: %s", entry.symbol, reason
        )
        wait = max(self._guard.may_resync(entry.symbol), min_wait)
        if wait <= 0:
            self._guard.note_resync(entry.symbol)
            self.stats.resyncs[entry.symbol] = self.stats.resyncs.get(entry.symbol, 0) + 1
            entry.sync.reset()  # buffering again; the next event asks for a new snapshot
            return
        generation = entry.generation
        entry.task = asyncio.create_task(
            self._resync_later(entry, generation, wait, reason),
            name=f"binance-resync:{entry.symbol}",
        )

    async def _resync_later(
        self, entry: _BookEntry, generation: int, wait: float, reason: str
    ) -> None:
        await asyncio.sleep(wait)
        if self._current(entry, generation):
            self._resync(entry, reason)

    # --- trades and candles ------------------------------------------------------------

    def _trade_handler(self, symbol: str) -> Callable[[Any, datetime], Awaitable[None]]:
        async def on_trade(data: Any, received_at: datetime) -> None:
            entry = self._trades.get(symbol)
            if entry is None:
                return
            try:
                agg_id, trade = parse_agg_trade(data, symbol)
            except ValueError as exc:  # VenueDataError and pydantic's ValidationError
                self._count_parse_error(f"aggTrade {symbol}: {exc}")
                return
            if entry.last_agg_id is not None and agg_id <= entry.last_agg_id:
                return  # already published
            entry.last_agg_id = agg_id
            await entry.handler(trade)

        return on_trade

    def _kline_handler(
        self, key: tuple[str, Timeframe]
    ) -> Callable[[Any, datetime], Awaitable[None]]:
        async def on_kline(data: Any, received_at: datetime) -> None:
            entry = self._candles.get(key)
            if entry is None:
                return
            try:
                candle = parse_ws_kline(data, entry.symbol, entry.timeframe)
            except ValueError as exc:
                self._count_parse_error(f"kline {entry.symbol} {entry.timeframe}: {exc}")
                return
            if entry.last_open is not None and candle.open_time < entry.last_open:
                return  # an older bar arriving late
            if entry.last_closed is not None and candle.open_time <= entry.last_closed:
                return  # this bar was already published as closed: exactly once (D-062)
            entry.last_open = candle.open_time
            if candle.closed:
                entry.last_closed = candle.open_time
            await entry.handler(candle)

        return on_kline

    # ================================================================== bookkeeping

    def _note_error(self, text: str) -> None:
        self.stats.last_error = short_text(text)
        self.stats.last_error_at = self.transport.clock()

    def _count_parse_error(self, text: str) -> None:
        self.stats.parse_errors += 1
        self._throttled.warning(f"parse:{text[:40]}", "Binance: skipped %s", short_text(text))
