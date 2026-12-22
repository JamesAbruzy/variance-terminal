"""The interface every venue adapter implements.

The rest of the engine talks only to this interface, never to a venue SDK directly. An
adapter's job is translation: venue-native symbols, numbers and messages in, the shared
models from ``app.domain.models`` out.

One adapter instance per (venue, account), never a shared one (DECISIONS D-025). The account
is fixed when the adapter is built. Every researched venue selects a sub-account by its own
key, signer or ``vaultAddress``; a switchable "current account" on a shared instance would let
two concurrent grids redirect each other's orders and cancels.

Rules for implementers:
- ``__init__`` must not do network I/O (adapters are built at startup, before anything connects).
  Build REST clients and WebSocket links from ``self.transport`` (tests inject fakes there).
- Health (D-058): run every socket as an ``app.venues.common.link.WsLink`` and
  ``register_link(link.health)`` it in ``connect()``. A link counts every frame as heard, pings
  every 2.5 s, measures latency from the ping round trip and reports itself not connected
  after 10 s of silence, so ``health()`` (which aggregates the links) is real without any
  further work. An adapter without links calls ``mark_heard()`` on every message instead.
- Only the market data hub calls ``connect``, ``subscribe_*``, ``unsubscribe``,
  ``get_tickers``, ``get_markets`` and ``close`` (D-057). Keep ONE handler per stream
  (subscribing again replaces it), accept subscriptions while disconnected, and re-send ALL of
  them after every (re)connect (every book restarts its sync from scratch). Handlers belong to
  the hub: await them inline, in order; they return quickly and never do I/O.
- Call ``self.book_reset(symbol)`` whenever a book's sync restarts (a sequence gap, a crossed
  book, a reconnect, ``close()``): the hub then stops handing out the last book it got, which
  is no longer the venue's state. Serve ticker caches fed by a stream only while that stream
  is live (raise ``VenueUnavailable`` otherwise), never from a dead feed.
- Trading calls and account reads act only on ``self.account``.
- Implement ``_submit_order`` and ``_submit_amend``, NEVER ``place_order`` / ``amend_order``.
  Before calling them, the base versions refuse another account's order, refuse unless the
  engine's trading permit allows it (spec safety rules 1 and 4: the engine is ARMED and this
  adapter may send in the current TRADING_MODE; see ``TradingPermit``), and run the order gate
  (``app.core.money.validate_order`` / ``validate_amend``, spec safety rule 8). So a new
  adapter cannot forget any of them (DECISIONS D-042). Defining ``place_order`` /
  ``amend_order`` in an adapter, or in a helper class (mixin) it inherits ahead of
  ``VenueAdapter``, raises TypeError when the class is defined. Assigning one AFTER the class
  is created (``Adapter.place_order = fn``, i.e. monkeypatching) is NOT guarded: no metaclass
  is used, on purpose. Never do that outside tests. Prices and sizes are ``Decimal``, never
  float.
- Adapters never pass ``trading_permit`` themselves: only the engine's adapter builder does.
  Real adapters get none until Phase 5. A ``PaperPermit`` (Phase 4, D-104) is valid only on a
  simulated adapter (``simulated = True``, the ``app.paper`` adapters): the constructor refuses
  it on any other adapter, and the gate refuses it again before every order.
- ``cancel_order`` / ``cancel_all`` are NOT gated by the permit: the kill switch must be able
  to cancel while the engine is disarmed.
- A venue that cannot do something at all raises ``NotSupportedError`` (Variational has no
  trading API, D-043); ``NotImplementedError`` means "not built yet".
- Build every ``Decimal`` from the venue's raw STRING, never ``Decimal(<float>)``:
  ``Decimal(110.3)`` is 110.29999..., one tick off after rounding (the models refuse such
  values). Where a venue sends JSON numbers (Hyperliquid WS candles are typed ``number``),
  parse with ``json.loads(text, parse_float=Decimal)``. With ccxt, read the raw string fields
  in ``info``, not ccxt's unified float fields.
- Strings sent to a venue come from ``app.domain.types.decimal_to_plain_str``, never
  ``str(decimal)`` (which prints '6.123E-7' below 1E-6).
- Map venue quirks before building a model: an empty ID string ("" from Bybit, "0" from OKX
  for "no client ID") becomes ``None``; a perp's ``quote`` is the venue's settle coin from
  ``app.domain.symbols.PERP_SETTLE_COIN`` (D-027). Asset codes are uppercased by the models.
- Fees, two different things with ONE sign convention (positive = we pay, negative = rebate):
  ``MarketMeta.maker_fee`` / ``taker_fee`` are signed FRACTIONS of the order value (a RATE:
  0.0002 = 2 bps); ``Fill.fee`` is an AMOUNT in ``fee_asset`` (never the rate). OKX uses the
  opposite sign for both (its fills report a charged fee as negative): negate them. Each
  adapter pins its fee units and signs with recorded-response tests (D-031).
"""

from __future__ import annotations

import dataclasses
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar, Literal

from app.core.config import Settings
from app.core.money import validate_amend, validate_order
from app.domain.enums import AdapterStatus, MarketType, Timeframe, VenueId
from app.domain.models import (
    ACCOUNT_PATTERN,
    Balance,
    Candle,
    Fill,
    FundingRate,
    MarketMeta,
    Order,
    OrderBook,
    OrderRequest,
    Position,
    RateLimitBudget,
    Ticker,
    Trade,
    VenueHealth,
)
from app.domain.types import require_aware_to_utc
from app.venues.common.link import LinkHealth, clean_latency_ms
from app.venues.common.transport import Transport
from app.venues.errors import UnknownSymbolError
from app.venues.registry import get_venue

BookHandler = Callable[[OrderBook], Awaitable[None]]
TradeHandler = Callable[[Trade], Awaitable[None]]
CandleHandler = Callable[[Candle], Awaitable[None]]
# The market data streams an adapter serves ("ticker" rows come from get_tickers, not a stream).
StreamChannel = Literal["book", "trades", "candles"]
STREAM_CHANNELS: tuple[str, ...] = ("book", "trades", "candles")
# This account's own order updates and fills (subscribe_account, DECISIONS D-034).
OrderHandler = Callable[[Order], Awaitable[None]]
FillHandler = Callable[[Fill], Awaitable[None]]

# The account every venue has. Phase 1 settings hold one credential set per venue, which is
# this account's; more accounts per venue arrive in Phase 5.
MAIN_ACCOUNT = "main"
# How the engine keys its adapters: (venue, our account label).
AdapterKey = tuple[VenueId, str]

# The public methods that run the order gate before calling an adapter's _submit_* method.
# A subclass may not override them (checked in VenueAdapter.__init_subclass__).
GATED_METHODS = ("place_order", "amend_order")

# Spec safety rules 1 and 4: an order may leave only when the engine is ARMED and this adapter
# is allowed to send in the current TRADING_MODE. The ENGINE decides that (Phase 4, from its
# EngineState and the mode); the adapter only asks. The permit returns True to allow, or a
# reason (str) to refuse. Anything else, including None from a check that forgot to return,
# refuses: fail closed.
TradingPermit = Callable[[], Literal[True] | str]

# The refusal while no permit was given: every real venue adapter until Phase 5 (Phase 4
# trades on paper only), and any adapter built without one.
MSG_TRADING_NOT_ENABLED = (
    "Trading is not enabled for this adapter: it has no trading permit "
    "(real venue orders arrive in Phase 5; Phase 4 trades on paper only)."
)
MSG_PERMIT_UNCLEAR = "Trading refused: the trading permit gave no clear answer (fail closed)."
# A paper permit that somehow reached a real adapter (D-104): refused before anything else.
MSG_PAPER_PERMIT_ON_REAL_ADAPTER = "Refused: a paper permit was given to a real venue adapter."
MSG_PAPER_PERMIT_CONSTRUCTOR = "a paper permit can only be given to a paper adapter"


class PaperPermit:
    """A trading permit that is only valid on a simulated (paper) adapter (D-104).

    It answers like any ``TradingPermit`` (True to allow, a reason to refuse), and carries
    ``paper_only = True``. Why a separate type: a plain permit cannot see which adapter asks,
    so the protection against real orders would rest on wiring alone. With this marker,
    ``VenueAdapter.__init__`` refuses to give it to a real adapter, and the order gate refuses
    it again (before ``get_market_meta``) if it ever got there another way.
    """

    paper_only: ClassVar[bool] = True

    def __init__(self, check: Callable[[], Literal[True] | str]) -> None:
        if not callable(check):
            raise TypeError("a PaperPermit needs a function returning True or a reason")
        self._check = check

    def __call__(self) -> Literal[True] | str:
        return self._check()


class NotSupportedError(NotImplementedError):
    """The venue (or this adapter) cannot do this at all, as opposed to "not built yet".

    Example: Variational has no public trading API, so its trading and account methods raise
    this. A subclass of NotImplementedError, so code that catches "not available" catches
    both; the kill switch and reconciliation (Phase 4) can tell them apart and skip a venue
    that will never have orders instead of reporting it as broken.
    """


class OrderRejectedLocally(ValueError):
    """The engine refused an order or amend before sending anything to the venue.

    ``errors`` lists every reason (from ``validate_order`` / ``validate_amend``, the account
    check, or the trading permit). Nothing was sent, so nothing needs reconciling.
    """

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)


class CancelOutcomeUnknown(Exception):
    """The cancel's answer was unclear (timeout, 5xx, dropped connection, queued, partial
    failure): the order may still rest. Never swallowed; cancels may be retried (D-034).

    Re-sending a cancel cannot add exposure (the worst answer is ``OrderNotOpen``), so the
    order manager keeps its persisted cancel request and sends it again until the order is
    terminal (D-130).
    """

    def __init__(
        self,
        venue: VenueId,
        symbol: str | None,
        *,
        client_id: str | None = None,
        venue_order_id: str | None = None,
        detail: str = "",
    ) -> None:
        ref = client_id if client_id is not None else venue_order_id
        what = f"order {ref}" if ref is not None else "orders"
        where = f"{venue} {symbol}" if symbol else f"{venue}"
        message = f"The outcome of the cancel of {where} {what} is unknown"
        super().__init__(f"{message}: {detail}" if detail else message)
        self.venue = venue
        self.symbol = symbol
        self.client_id = client_id
        self.venue_order_id = venue_order_id


class OrderNotOpen(Exception):
    """The venue says the order is not open: filled, cancelled or unknown to it. The final
    state comes from get_order or the stream. On a just-placed order it can also mean "not
    there yet" (Phase 4 contract §6.5): the order manager then keeps the cancel request and
    sends it again once the order shows up."""

    def __init__(
        self,
        venue: VenueId,
        symbol: str,
        *,
        client_id: str | None = None,
        venue_order_id: str | None = None,
        detail: str = "",
    ) -> None:
        ref = client_id if client_id is not None else venue_order_id
        message = f"{venue} {symbol} order {ref} is not open"
        super().__init__(f"{message}: {detail}" if detail else message)
        self.venue = venue
        self.symbol = symbol
        self.client_id = client_id
        self.venue_order_id = venue_order_id


class AmendOutcomeUnknown(Exception):
    """The venue's answer to an amend was unclear (timeout, 5xx, dropped connection).

    The order still rests at the venue, at either the old or the new price and size: the
    uncertainty is about the AMEND, not about the order's lifecycle. That is why this is an
    exception and not ``state=pending`` (as for an unclear ``place_order``): the state machine
    has no way back from ``resting`` / ``partially_filled`` to ``pending``, and an Order with
    a ``filled_size`` cannot be ``pending`` at all (the model refuses it).

    ``order`` is the order as it was BEFORE the amend. The order manager marks the order
    "amend unconfirmed", NEVER re-sends the amend, and resolves it with ``get_order`` or the
    ``subscribe_account`` stream before it amends, re-places or counts the rung again. (The
    cancel counterparts are ``CancelOutcomeUnknown`` and ``OrderNotOpen``.)
    """

    def __init__(self, order: Order, detail: str = "") -> None:
        ref = order.client_id if order.client_id is not None else order.venue_order_id
        message = f"The outcome of the amend of {order.venue} {order.symbol} order {ref} is unknown"
        super().__init__(f"{message}: {detail}" if detail else message)
        self.order = order


@dataclass
class AdapterStats:
    """Counters an adapter keeps for System Monitoring (``/api/market/status``)."""

    resyncs: dict[str, int] = field(default_factory=dict)  # per canonical symbol
    parse_errors: int = 0  # venue rows or messages skipped because they did not parse
    last_error: str | None = None  # short, secret-free
    last_error_at: datetime | None = None


def check_stream_args(channel: str, timeframe: Timeframe | None) -> None:
    """The ``unsubscribe`` argument rule: ``timeframe`` is required for "candles" and refused
    for the other channels (ValueError). Adapters call this first."""
    if channel not in STREAM_CHANNELS:
        raise ValueError(f"unknown channel {channel!r}: use book, trades or candles")
    if channel == "candles" and timeframe is None:
        raise ValueError("unsubscribe from candles needs the timeframe")
    if channel != "candles" and timeframe is not None:
        raise ValueError(f"a timeframe is only allowed for candles, not {channel}")


def no_trading_api_error(venue_id: VenueId, method: str) -> NotSupportedError:
    """The error for a trading or account call on a venue without a public trading API."""
    spec = get_venue(venue_id)
    return NotSupportedError(
        f"{spec.name}: {method} is not supported (no public trading API, see {spec.docs_path})."
    )


class VenueAdapter(ABC):
    venue_id: ClassVar[VenueId]
    supports_amend: ClassVar[bool] = False
    # What this adapter can do today; shown as "adapter" in /api/venues.
    status: ClassVar[AdapterStatus] = AdapterStatus.NOT_IMPLEMENTED
    # How often the market data hub calls get_tickers() (seconds).
    ticker_poll_interval_s: ClassVar[float] = 15.0
    # How long a published book still counts as live for the Market Overview's bid / ask
    # (seconds). None = the hub's default (HubConfig.book_fresh_s, 5 s). Only a venue whose
    # book feed is slower than that BY DESIGN sets its own: Hyperliquid's 20-level l2Book
    # pushes about every 5 s (D-067). Link health (connected / stale) is NOT affected.
    book_fresh_s: ClassVar[float | None] = None
    # How many subscribe / unsubscribe calls a minute the market data hub may make on this
    # adapter (app/engine/market_data/control.py). None = no hub-side limit: only for an
    # adapter that paces and batches its control messages itself (Binance's StreamSet). Set it
    # to about HALF the venue's documented message limit; the other half is for the adapter's
    # own pings, resyncs and re-subscribes after a reconnect.
    control_messages_per_min: ClassVar[int | None] = None
    # What the REST budget (get_rate_limit_budget) counts: "weight" (most venues weigh each
    # endpoint) or "requests" (Lighter Standard counts plain requests). Shown next to the
    # budget on System Monitoring. A class default; an adapter may set it per instance when
    # it depends on the account (Lighter's tier, D-078).
    rest_budget_unit: Literal["requests", "weight"] = "weight"
    # True only on the app.paper adapters (D-104). A PaperPermit is refused on any adapter whose
    # class does not say True here, at construction and again in the order gate.
    simulated: ClassVar[bool] = False
    # How long after sending a place the venue may still execute it. The order manager marks
    # a never-seen order "absent" only after this (§6.8). None = never automatically: the
    # order stays pending and its rung blocked (every real adapter until Phase 5 sets it).
    absent_grace_s: ClassVar[float | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Spec safety rules 1, 4 and 8 must not depend on every adapter remembering the
        # checks: place_order / amend_order run them, and adapters implement _submit_*.
        # Ask the MRO WHO SUPPLIES each method, not just this class's own namespace: a plain
        # helper class listed first (class BinanceAdapter(CcxtTrading, VenueAdapter)) would
        # otherwise put its own place_order in front of the gate without a word.
        offenders: list[str] = []
        for name in GATED_METHODS:
            owner = next(klass for klass in cls.__mro__ if name in vars(klass))
            if owner is not VenueAdapter:
                offenders.append(name if owner is cls else f"{name} (from {owner.__name__})")
        if offenders:
            raise TypeError(
                f"{cls.__name__} must not override {', '.join(offenders)}: implement "
                "_submit_order / _submit_amend instead (the base methods run the arm check "
                "and the order gate)"
            )

    def __init__(
        self,
        settings: Settings,
        account: str = MAIN_ACCOUNT,
        *,
        trading_permit: TradingPermit | None = None,
        transport: Transport | None = None,
    ) -> None:
        # The same rule as the models' AccountStr, so an adapter can never be built for a
        # label ("main ", "Main") that its own orders and fills would not match.
        if not isinstance(account, str) or not re.fullmatch(ACCOUNT_PATTERN, account):
            raise ValueError(
                f"account {account!r} is not a valid label: use 1-32 of a-z, 0-9 and '-', "
                "starting with a letter or digit"
            )
        if trading_permit is not None and not callable(trading_permit):
            raise TypeError("trading_permit must be a function returning True or a reason")
        # D-104: a paper permit belongs to a simulated adapter only. Checked on the CLASS
        # attribute, so an instance cannot claim to be simulated.
        if (
            getattr(trading_permit, "paper_only", False) is True
            and type(self).simulated is not True
        ):
            raise TypeError(MSG_PAPER_PERMIT_CONSTRUCTOR)
        # Keep a reference only; credentials are read from settings when actually needed.
        self._settings = settings
        self._account = account
        # None (Phase 1: no arm switch yet) refuses every order; see _trading_refusal.
        self._trading_permit = trading_permit
        # The network (real, or a test's fakes). Building it does no I/O.
        self._transport = transport if transport is not None else Transport()
        self._connected = False
        self._latency_ms: int | None = None
        self._last_heard_at: datetime | None = None
        self._links: dict[str, LinkHealth] = {}  # by link name, in registration order
        self._stats = AdapterStats()
        self._book_reset_listener: Callable[[str], None] | None = None
        self._reconnect_listener: Callable[[], None] | None = None

    @property
    def account(self) -> str:
        """The one account this instance acts for (read-only, fixed for its lifetime)."""
        return self._account

    @property
    def transport(self) -> Transport:
        """Where this adapter's REST clients and WebSocket links come from."""
        return self._transport

    @property
    def stats(self) -> AdapterStats:
        """Live counters (resyncs, parse errors, last error); adapters update them in place."""
        return self._stats

    @property
    def has_trading_api(self) -> bool:
        """False for a venue without a public trading API (the registry's trading_phase is
        None, e.g. Variational): its trading and account methods raise NotSupportedError."""
        return get_venue(self.venue_id).has_trading_api

    # --- lifecycle & health (concrete) ---------------------------------------------------

    def register_link(self, link: LinkHealth) -> None:
        """Make one WebSocket link's health part of ``health()``. Registering a name again
        replaces the old entry (``connect()`` after ``close()``)."""
        self._links[link.name] = link

    def link_health(self) -> list[LinkHealth]:
        """Copies of every registered link's health, for ``/api/market/status``."""
        return [dataclasses.replace(link) for link in self._links.values()]

    def health(self) -> VenueHealth:
        """Snapshot for the status endpoint and the WS heartbeat.

        With links registered (D-058): connected only when EVERY link is (Binance runs three
        sockets; one healthy socket must not hide a dead one), ``last_heard_at`` = the OLDEST
        link's (None if any link was never heard), ``latency_ms`` = the HIGHEST known link
        latency. Without links: what ``mark_heard`` recorded (Phase 1 behaviour)."""
        links = list(self._links.values())
        if not links:
            return VenueHealth(
                id=self.venue_id,
                connected=self._connected,
                latency_ms=self._latency_ms,
                last_heard_at=self._last_heard_at,
            )
        heard = [link.last_heard_at for link in links]
        oldest = None if any(at is None for at in heard) else min(at for at in heard if at)
        latencies = [link.latency_ms for link in links if link.latency_ms is not None]
        return VenueHealth(
            id=self.venue_id,
            connected=all(link.connected for link in links),
            latency_ms=max(latencies) if latencies else None,
            last_heard_at=oldest,
        )

    def mark_heard(self, at: datetime, latency_ms: float | None) -> None:
        """Record that a message just arrived (call on every message, pongs included).

        ``at`` must be timezone-aware. ``latency_ms`` may be a float and may be slightly
        negative: it is stored as a whole number of at least 0 (None if not a real number).
        """
        # Check here, at the adapter that passed the bad value, instead of later in health():
        # there it would break the status endpoint and the WS heartbeat for EVERY venue.
        self._last_heard_at = require_aware_to_utc(at)  # ValueError for a naive datetime
        # Whole ms, at least 0 (clock skew can make a difference slightly negative), None for
        # anything that is not a finite number: the same cleaning the links use.
        self._latency_ms = clean_latency_ms(latency_ms)

    async def close(self) -> None:  # noqa: B027 - intentionally a no-op default, not abstract
        """Release connections: close the links and HTTP clients and cancel the adapter's
        tasks within 2 s. Idempotent. The base version does nothing; real adapters override it.
        """

    # --- book resets (concrete) ----------------------------------------------------------

    def set_book_reset_listener(self, listener: Callable[[str], None] | None) -> None:
        """The market data hub's callback for "the last book published for this canonical
        symbol can no longer be trusted" (None removes it). It must return at once, no I/O."""
        self._book_reset_listener = listener

    def book_reset(self, symbol: str) -> None:
        """Call this whenever a book's sync restarts (a sequence gap, a crossed book, a
        reconnect, a resync): the adapter publishes nothing for ``symbol`` until a new
        snapshot arrives, and the hub must not keep handing out the pre-gap book meanwhile."""
        listener = self._book_reset_listener
        if listener is not None:
            listener(symbol)

    # --- account stream reconnects (concrete) ---------------------------------------------

    def set_reconnect_listener(self, listener: Callable[[], None] | None) -> None:
        """The order manager's callback for "this account's order stream reconnected": it then
        reconciles the account (Phase 4 contract §6.9, trigger ``reconnect``). None removes it.
        The callback returns at once and does no I/O."""
        self._reconnect_listener = listener

    def account_reconnected(self) -> None:
        """Call this whenever the account's own order and fill stream (re)connects after a
        gap (a paper venue reloaded after a halt, a real account socket reconnected): events
        may have been missed, so the order manager reconciles."""
        listener = self._reconnect_listener
        if listener is not None:
            listener()

    # --- market data ---------------------------------------------------------------------
    # subscribe_* and get_* raise UnknownSymbolError (app.venues.errors) for a symbol that is
    # not in the current symbol map, and ValueError for a request the venue cannot serve.

    @abstractmethod
    async def connect(self) -> None:
        """Load the markets and open the links; raise on failure. Safe to call again after
        ``close()``."""

    @abstractmethod
    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        """Publish validated books (``L2Book.build``, top ``depth`` levels) to ``on_book``."""

    @abstractmethod
    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None: ...

    @abstractmethod
    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        """The forming bar with ``closed=False`` on every venue update, then exactly once with
        ``closed=True`` (venue flag, or the venue's first update of a later bar; D-062)."""

    @abstractmethod
    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        """Stop one stream. ``timeframe`` is required for "candles" and refused for the other
        channels (ValueError; see ``check_stream_args``)."""

    @abstractmethod
    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        """At most ``limit`` (1-1000, else ValueError) candles, ascending, unique open times,
        the newest last; with ``end``, every ``open_time < end``. Paginates internally."""

    @abstractmethod
    async def get_funding(self, symbol: str) -> FundingRate:
        """The current rate, as a fraction per ``interval_hours`` (D-040). ValueError for a
        spot symbol."""

    @abstractmethod
    async def get_tickers(self) -> list[Ticker]:
        """Every market in the symbol map that the venue's bulk source covers. Rows that do
        not parse are skipped and counted in ``stats.parse_errors``."""

    # --- trading -------------------------------------------------------------------------

    async def place_order(self, request: OrderRequest) -> Order:
        """Place one order (Phase 5): check it, then hand it to ``_submit_order``.

        Fails closed, with nothing sent, in this order: NotSupportedError on a venue without
        a trading API; OrderRejectedLocally when the request is for another account or venue,
        when the trading permit refuses (spec safety rules 1 and 4: not ARMED, or not allowed
        in this TRADING_MODE; checked BEFORE ``get_market_meta`` and again right before
        sending), when the market is unknown (``UnknownSymbolError`` from ``get_market_meta``),
        or when ``validate_order`` finds any problem with it (spec safety rule 8: tick, lot,
        minimum size and notional). Do not override this; implement ``_submit_order``.
        """
        if not self.has_trading_api:
            raise no_trading_api_error(self.venue_id, "place_order")
        if request.account != self.account or request.venue != self.venue_id:
            raise OrderRejectedLocally(
                [
                    f"Order is for {request.venue} account {request.account!r}, but this "
                    f"adapter is {self.venue_id} account {self.account!r}."
                ]
            )
        _require_trading_permit(self)  # no metadata I/O at all while disarmed
        meta = await _market_meta_or_refuse(self, request.symbol)
        errors = validate_order(meta, request)
        if errors:
            raise OrderRejectedLocally(errors)
        # Again, with no await between this check and the call: the engine may have been
        # disarmed (kill switch) while get_market_meta was waiting, and an order sent after
        # the kill switch's cancel_all would rest unmanaged.
        _require_trading_permit(self)
        return await self._submit_order(request, meta)

    @abstractmethod
    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        """Send one order that already passed ``place_order``'s checks to the venue.

        ``meta`` is the market metadata the request was validated against; use its tick and
        lot to format the price and size (``decimal_to_plain_str``), never re-round them.

        Unknown outcome (DECISIONS D-034): return ``state=rejected`` ONLY when the venue
        definitely rejected the order. On a timeout, a 5xx, a dropped connection or any other
        unclear answer, return the order with ``state=pending`` (``client_id`` set,
        ``venue_order_id`` possibly None) and NEVER re-send it: the first order may be resting,
        and a second one would double the exposure. The order manager resolves it with
        ``get_order`` or from the ``subscribe_account`` stream.
        """

    @abstractmethod
    async def cancel_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> None:
        """Cancel one order of ``self.account``. Not gated by the trading permit (kill switch).

        Return normally ONLY on a definite cancel acknowledgement from the venue. Even then
        the order's final state comes from the ``subscribe_account`` stream or ``get_order``
        (it may have filled first). "Unknown order / already closed" raises ``OrderNotOpen``,
        and an unclear answer (timeout, 5xx, dropped connection, queued transaction) raises
        ``CancelOutcomeUnknown``; neither is ever swallowed: otherwise the order manager would
        believe a rung is cancelled while it may still rest or have filled (D-034).
        """

    @abstractmethod
    async def cancel_all(self, symbol: str | None = None) -> int:
        """Ask the venue to cancel every open order of ``self.account`` (optionally one symbol).

        Not gated by the trading permit: the kill switch must work while disarmed. Returns
        the number of cancel requests the venue ACCEPTED, which is NOT proof the orders are
        gone: Binance futures answers only a code, Lighter's cancel-all is a transaction that
        can be queued, and OKX and Hyperliquid have no cancel-all, so it is emulated with batch
        cancels that can partly fail (docs/venues/*.md). An unclear answer (timeout, 5xx,
        queued transaction, partial failure) RAISES ``CancelOutcomeUnknown``; it never returns
        normally or 0. The kill switch confirms with ``get_open_orders()``, repeating until it
        is empty, before it reports "all cancelled" (D-034).
        """

    async def amend_order(
        self, order: Order, *, price: Decimal | None = None, size: Decimal | None = None
    ) -> Order:
        """Change the price and/or size of one of our live orders: check, then ``_submit_amend``.

        ``size`` is the new TOTAL size (not the remaining size). An amend effectively places
        the order again, so it passes the same checks: the trading permit (spec safety rules
        1 and 4) and ``validate_amend`` (rule 8). Fails closed, with nothing sent, in this
        order: NotSupportedError on a venue without a trading API or when ``supports_amend``
        is False (cancel and re-place instead); OrderRejectedLocally for another account's or
        venue's order, when the trading permit refuses (checked before ``get_market_meta``
        and again right before sending), or on any ``validate_amend`` error. Do not override
        this; implement ``_submit_amend``.
        """
        if not self.has_trading_api:
            raise no_trading_api_error(self.venue_id, "amend_order")
        if not self.supports_amend:
            raise NotSupportedError(
                f"{get_venue(self.venue_id).name}: amend_order is not supported by this "
                "adapter (supports_amend is False); cancel and re-place instead."
            )
        if order.account != self.account or order.venue != self.venue_id:
            raise OrderRejectedLocally(
                [
                    f"Order belongs to {order.venue} account {order.account!r}, but this "
                    f"adapter is {self.venue_id} account {self.account!r}."
                ]
            )
        _require_trading_permit(self)  # no metadata I/O at all while disarmed
        meta = await _market_meta_or_refuse(self, order.symbol)
        errors = validate_amend(meta, order, price, size)
        if errors:
            raise OrderRejectedLocally(errors)
        _require_trading_permit(self)  # again: see place_order
        return await self._submit_amend(order, price=price, size=size, meta=meta)

    @abstractmethod
    async def _submit_amend(
        self,
        order: Order,
        *,
        price: Decimal | None,
        size: Decimal | None,
        meta: MarketMeta,
    ) -> Order:
        """Send an amend that already passed ``amend_order``'s checks to the venue.

        Only reached when ``supports_amend`` is True; other adapters raise NotSupportedError.
        ``size`` is the new TOTAL size.

        Unknown outcome (DECISIONS D-034): on a timeout, a 5xx, a dropped connection or any
        other unclear answer, raise ``AmendOutcomeUnknown(order)`` and NEVER re-send the
        amend. Do NOT return the order as ``pending``: the order still rests (at the old or
        the new price and size), ``resting``/``partially_filled -> pending`` is not a valid
        transition, and a partially filled order cannot be ``pending`` at all. The order
        manager resolves it with ``get_order`` or from the ``subscribe_account`` stream.
        """

    # --- account -------------------------------------------------------------------------

    @abstractmethod
    async def get_balances(self) -> list[Balance]: ...

    @abstractmethod
    async def get_positions(self) -> list[Position]: ...

    @abstractmethod
    async def get_open_orders(self, symbol: str | None = None) -> list[Order]: ...

    @abstractmethod
    async def get_fills(
        self, symbol: str | None = None, since: datetime | None = None
    ) -> list[Fill]: ...

    @abstractmethod
    async def get_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> Order | None:
        """Look up one order of ``self.account`` by client ID or venue order ID.

        None means the venue has no record of it. This is how an order whose outcome was
        unknown (``state=pending`` from ``place_order``) is resolved (DECISIONS D-034).
        """

    @abstractmethod
    async def subscribe_account(self, on_order: OrderHandler, on_fill: FillHandler) -> None:
        """Stream the own order updates and fills of ``self.account`` only (D-034).

        The source of truth for order state; a REST acknowledgement alone never is.
        """

    @abstractmethod
    async def unsubscribe_account(self) -> None:
        """Stop the stream started by ``subscribe_account``."""

    # --- metadata ------------------------------------------------------------------------

    @abstractmethod
    async def get_markets(self) -> list[MarketMeta]:
        """Fetch the markets fresh from the venue and rebuild the symbol map."""

    @abstractmethod
    async def get_market_meta(self, symbol: str) -> MarketMeta:
        """From the cache built by ``get_markets``; UnknownSymbolError if absent."""

    @abstractmethod
    async def get_rate_limit_budget(self) -> RateLimitBudget:
        """A snapshot of the adapter's REST budget (no I/O)."""

    @abstractmethod
    def to_venue_symbol(self, symbol: str) -> str:
        """Canonical ('SOL-PERP') -> venue-native ('SOL', 'SOLUSDT', ...); UnknownSymbolError
        if absent."""

    @abstractmethod
    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        """Venue-native -> canonical; UnknownSymbolError if absent."""


# Module-level functions on purpose, not methods: an adapter cannot override them, so the
# permit check cannot be switched off by a subclass the way a method could be.


def _trading_refusal(adapter: VenueAdapter) -> str | None:
    """Why ``adapter`` may not send an order right now, or None when it may (rules 1 and 4)."""
    permit = adapter._trading_permit
    if permit is None:
        return MSG_TRADING_NOT_ENABLED
    # D-104: a paper permit on a real adapter is refused BEFORE it is even asked, whatever it
    # would answer (the constructor refuses this too; this catches any other way in).
    if getattr(permit, "paper_only", False) is True and type(adapter).simulated is not True:
        return MSG_PAPER_PERMIT_ON_REAL_ADAPTER
    verdict = permit()
    if verdict is True:  # exactly True: 1 or another truthy value is not an answer
        return None
    if isinstance(verdict, str) and verdict.strip():
        return verdict
    return MSG_PERMIT_UNCLEAR


def _require_trading_permit(adapter: VenueAdapter) -> None:
    """Raise OrderRejectedLocally (nothing sent) unless the trading permit allows sending."""
    refusal = _trading_refusal(adapter)
    if refusal is not None:
        raise OrderRejectedLocally([refusal])


async def _market_meta_or_refuse(adapter: VenueAdapter, symbol: str) -> MarketMeta:
    """``get_market_meta``, with an unknown market turned into a local refusal: nothing was
    sent, so the order manager can record a definite ``rejected`` instead of an unknown
    outcome (Phase 4 contract §5.2)."""
    try:
        return await adapter.get_market_meta(symbol)
    except UnknownSymbolError as exc:
        raise OrderRejectedLocally([str(exc)]) from exc


def main_account_adapters(adapters: Mapping[AdapterKey, VenueAdapter]) -> list[VenueAdapter]:
    """The ``main`` adapter of each venue, in registry order.

    For venue-level lists (``/api/venues``, the ``venues`` array in the status and the
    heartbeat), which stay one entry per venue however many accounts exist.
    """
    return [adapter for (_venue, account), adapter in adapters.items() if account == MAIN_ACCOUNT]
