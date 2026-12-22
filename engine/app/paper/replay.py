"""The deterministic replay harness (Phase 4 contract §8.17).

A *tape* is a ``.jsonl`` file (UTF-8, LF): a header line, then one market event per line in
receive order. Recorded tapes come from ``python -m app.cli paper-record`` (public endpoints
only); synthetic ones are written by hand for one rule each.

    {"format":"replay/1","venue":"lighter","symbol":"SOL-PERP","meta":{...MarketMeta...},
     "source":"synthetic","description":"...","recorded_at":null}
    {"t":"2026-10-11T12:00:00.120Z","kind":"book","ts":"...","seq":123,
     "bids":[["110.299","5.2"]],"asks":[["110.300","4.0"]]}
    {"t":"2026-10-11T12:00:00.180Z","kind":"trade","trade_id":"981","price":"110.299",
     "size":"0.4","side":"sell","ts":"..."}
    {"t":"2026-10-11T12:00:01.000Z","kind":"invalid","reason":"book resync"}
    {"t":"2026-10-11T12:00:02.000Z","kind":"ticker","mid":"110.30","last":null,
     "mark":"110.31","funding":null}

``t`` is the LOCAL receive time (it becomes the book's ``received_at`` and the print's receive
time); ``ts`` is the venue's time. Numbers are strings, never floats.

    header, events = load_replay(path)
    scheduler = VirtualScheduler(events[0].t)
    market = ReplayMarket([(header, events)])          # a MarketView, no network
    broker = PaperBroker(..., market=market, scheduler=scheduler, store=MemoryPaperStore())
    driver = ReplayDriver(events, scheduler=scheduler, market=market)
    await driver.run()                                 # time moves only with the tape

The same tape replayed twice gives the same fills, ids and PnL: the paper venue's time is the
scheduler's, and every worker is waited for (``settle``) after each event.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from app.core.scheduler import VirtualScheduler
from app.domain.enums import Side, Timeframe, VenueId
from app.domain.funding import funding_unit_confirmed
from app.domain.models import (
    BookLevel,
    Candle,
    FundingRate,
    MarketMeta,
    OrderBook,
    RateLimitBudget,
    Ticker,
    Trade,
)
from app.domain.symbols import normalize_symbol
from app.domain.types import decimal_to_plain_str, iso_utc_ms, require_aware_to_utc
from app.engine.market_data.errors import UnknownMarket, VenueNotAvailable
from app.engine.market_data.listeners import (
    LISTENER_CHANNELS,
    VENUE_BOOK_LEVELS,
    ConnectionListener,
    ListenerHandle,
    MarketListener,
)
from app.venues.common.jsonparse import loads
from app.venues.registry import VENUES

__all__ = [
    "FORMAT",
    "ReplayDriver",
    "ReplayEvent",
    "ReplayHeader",
    "ReplayMarket",
    "dump_event",
    "dump_header",
    "load_replay",
    "merge_events",
    "parse_replay",
]

FORMAT = "replay/1"
HUB_BOOK_DEPTH = 50
EventKind = Literal["book", "trade", "invalid", "ticker"]


@dataclass(frozen=True)
class ReplayHeader:
    format: Literal["replay/1"]
    venue: VenueId
    symbol: str
    meta: MarketMeta
    source: Literal["recorded", "synthetic"]
    description: str
    recorded_at: datetime | None


@dataclass(frozen=True)
class ReplayEvent:
    t: datetime  # local receive time
    kind: EventKind
    book: OrderBook | None = None
    trade: Trade | None = None
    ticker: Ticker | None = None
    reason: str | None = None
    # The tape's market (set by load_replay): an "invalid" event names no market itself.
    venue: VenueId | None = None
    symbol: str | None = None


# --------------------------------------------------------------------------- reading


def _time(value: Any, what: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be an ISO time string")
    return require_aware_to_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def _dec(value: Any, what: str) -> Decimal:
    """A tape's numbers are STRINGS ("110.30"), never JSON numbers: a number that went
    through a float somewhere is exactly what the tapes must not carry."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a number string")
    return Decimal(value)


def _opt_dec(value: Any, what: str) -> Decimal | None:
    return None if value is None else _dec(value, what)


def _levels(raw: Any, what: str) -> tuple[BookLevel, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{what} must be a list of [price, size]")
    levels = []
    for pair in raw:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError(f"{what} must be a list of [price, size]")
        levels.append(BookLevel(price=_dec(pair[0], what), size=_dec(pair[1], what)))
    return tuple(levels)


def _header(raw: Any) -> ReplayHeader:
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise ValueError(f"the first line must be a {FORMAT} header")
    venue = VenueId(raw["venue"])
    symbol = normalize_symbol(raw["symbol"])
    meta = MarketMeta.model_validate(raw["meta"])
    if meta.venue != venue or meta.symbol != symbol:
        raise ValueError("the header's meta must describe the tape's venue and symbol")
    source = raw.get("source")
    if source not in ("recorded", "synthetic"):
        raise ValueError("source must be 'recorded' or 'synthetic'")
    recorded = raw.get("recorded_at")
    return ReplayHeader(
        format=FORMAT,
        venue=venue,
        symbol=symbol,
        meta=meta,
        source=source,
        description=str(raw.get("description", "")),
        recorded_at=_time(recorded, "recorded_at") if recorded is not None else None,
    )


def _event(raw: Any, header: ReplayHeader) -> ReplayEvent:
    if not isinstance(raw, dict):
        raise ValueError("an event must be a JSON object")
    t = _time(raw.get("t"), "t")
    kind = raw.get("kind")
    venue, symbol = header.venue, header.symbol
    if kind == "book":
        book = OrderBook(
            venue=venue,
            symbol=symbol,
            bids=_levels(raw.get("bids", []), "bids"),
            asks=_levels(raw.get("asks", []), "asks"),
            ts=_time(raw.get("ts"), "ts"),
            received_at=t,
            seq=raw.get("seq"),
        )
        return ReplayEvent(t=t, kind="book", book=book, venue=venue, symbol=symbol)
    if kind == "trade":
        trade_id = raw.get("trade_id")
        trade = Trade(
            venue=venue,
            symbol=symbol,
            trade_id=str(trade_id) if trade_id is not None else None,
            price=_dec(raw.get("price"), "price"),
            size=_dec(raw.get("size"), "size"),
            side=Side(raw.get("side")),
            ts=_time(raw.get("ts"), "ts"),
        )
        return ReplayEvent(t=t, kind="trade", trade=trade, venue=venue, symbol=symbol)
    if kind == "invalid":
        return ReplayEvent(
            t=t, kind="invalid", reason=str(raw.get("reason", "")), venue=venue, symbol=symbol
        )
    if kind == "ticker":
        funding_raw = raw.get("funding")
        funding = None
        if funding_raw is not None:
            next_time = funding_raw.get("next_funding_time")
            funding = FundingRate(
                venue=venue,
                symbol=symbol,
                rate=_dec(funding_raw.get("rate"), "funding.rate"),
                interval_hours=int(funding_raw.get("interval_hours", 1)),
                next_funding_time=_time(next_time, "next_funding_time") if next_time else None,
                ts=t,
                unit_confirmed=funding_unit_confirmed(venue),
            )
        ticker = Ticker(
            venue=venue,
            symbol=symbol,
            bid=_opt_dec(raw.get("bid"), "bid"),
            ask=_opt_dec(raw.get("ask"), "ask"),
            mid=_opt_dec(raw.get("mid"), "mid"),
            last=_opt_dec(raw.get("last"), "last"),
            mark=_opt_dec(raw.get("mark"), "mark"),
            funding=funding,
            ts=t,
        )
        return ReplayEvent(t=t, kind="ticker", ticker=ticker, venue=venue, symbol=symbol)
    raise ValueError(f"unknown event kind {kind!r}")


def parse_replay(text: str) -> tuple[ReplayHeader, list[ReplayEvent]]:
    """A tape from its text. Raises ValueError (with the line number) on anything invalid:
    a bad header, a bad event, or ``t`` going backwards."""
    lines = [line for line in text.split("\n") if line.strip()]
    if not lines:
        raise ValueError("an empty tape")
    try:
        header = _header(loads(lines[0]))
    except Exception as exc:
        raise ValueError(f"line 1: {exc}") from exc
    events: list[ReplayEvent] = []
    for number, line in enumerate(lines[1:], start=2):
        try:
            event = _event(loads(line), header)
        except Exception as exc:
            raise ValueError(f"line {number}: {exc}") from exc
        if events and event.t < events[-1].t:
            raise ValueError(f"line {number}: t goes backwards")
        events.append(event)
    return header, events


def load_replay(path: Path) -> tuple[ReplayHeader, list[ReplayEvent]]:
    """Read and validate a tape (strict UTF-8; ``t`` must never go backwards)."""
    return parse_replay(Path(path).read_bytes().decode("utf-8", errors="strict"))


def merge_events(tapes: Iterable[tuple[ReplayHeader, Sequence[ReplayEvent]]]) -> list[ReplayEvent]:
    """Every event of several tapes in one timeline (by ``t``; ties keep tape order)."""
    tagged = [
        (event.t, index, position, event)
        for index, (_header_, events) in enumerate(tapes)
        for position, event in enumerate(events)
    ]
    tagged.sort(key=lambda item: (item[0], item[1], item[2]))
    return [event for *_rest, event in tagged]


# --------------------------------------------------------------------------- writing


def dump_header(header: ReplayHeader) -> str:
    return json.dumps(
        {
            "format": FORMAT,
            "venue": header.venue.value,
            "symbol": header.symbol,
            "meta": header.meta.model_dump(mode="json"),
            "source": header.source,
            "description": header.description,
            "recorded_at": iso_utc_ms(header.recorded_at) if header.recorded_at else None,
        },
        separators=(",", ":"),
    )


def _s(value: Decimal | None) -> str | None:
    return decimal_to_plain_str(value) if value is not None else None


def dump_event(event: ReplayEvent) -> str:
    """One event as a tape line (numbers as plain strings)."""
    body: dict[str, Any] = {"t": iso_utc_ms(event.t), "kind": event.kind}
    if event.kind == "book" and event.book is not None:
        book = event.book
        body.update(
            ts=iso_utc_ms(book.ts),
            seq=book.seq,
            bids=[[_s(level.price), _s(level.size)] for level in book.bids],
            asks=[[_s(level.price), _s(level.size)] for level in book.asks],
        )
    elif event.kind == "trade" and event.trade is not None:
        trade = event.trade
        body.update(
            trade_id=trade.trade_id,
            price=_s(trade.price),
            size=_s(trade.size),
            side=trade.side.value,
            ts=iso_utc_ms(trade.ts),
        )
    elif event.kind == "invalid":
        body["reason"] = event.reason
    elif event.kind == "ticker" and event.ticker is not None:
        ticker = event.ticker
        funding = ticker.funding
        body.update(
            mid=_s(ticker.mid),
            last=_s(ticker.last),
            mark=_s(ticker.mark),
            funding=(
                {
                    "rate": _s(funding.rate),
                    "interval_hours": funding.interval_hours,
                    "next_funding_time": (
                        iso_utc_ms(funding.next_funding_time) if funding.next_funding_time else None
                    ),
                }
                if funding is not None
                else None
            ),
        )
    return json.dumps(body, separators=(",", ":"))


# --------------------------------------------------------------------------- the market


class ReplayMarket:
    """A ``MarketView`` fed from tapes: no network, no hub. ``feed(event)`` updates the live
    book and ticker and calls the market listeners inline, like the hub does (D-128)."""

    def __init__(
        self,
        tapes: Sequence[tuple[ReplayHeader, Sequence[ReplayEvent]]],
        *,
        depth_cap: int | None = None,
        rest_budget: RateLimitBudget | None = None,
    ) -> None:
        self._metas: dict[tuple[VenueId, str], MarketMeta] = {}
        for header, _events in tapes:
            self._metas[(header.venue, header.symbol)] = header.meta
        self._depth_cap = depth_cap
        self._rest_budget = rest_budget
        self._books: dict[tuple[VenueId, str], OrderBook | None] = {}
        self._tickers: dict[tuple[VenueId, str], Ticker] = {}
        self._listeners: dict[
            tuple[VenueId, str], dict[int, tuple[MarketListener, frozenset[str]]]
        ] = {}
        self._connection: list[ConnectionListener] = []
        self._next_id = 0
        self.fed = 0

    def add_tape(self, header: ReplayHeader) -> None:
        """Serve another tape's market too."""
        self._metas[(header.venue, header.symbol)] = header.meta

    # --- MarketView -----------------------------------------------------------------------

    @property
    def venues(self) -> list[VenueId]:
        present = {venue for venue, _symbol in self._metas}
        return [spec.id for spec in VENUES if spec.id in present]

    def market_meta(self, venue: VenueId, symbol: str) -> MarketMeta:
        venue = VenueId(venue)
        symbol = normalize_symbol(symbol)
        if venue not in self.venues:
            raise VenueNotAvailable(venue, "not in this replay")
        meta = self._metas.get((venue, symbol))
        if meta is None:
            raise UnknownMarket(venue, symbol)
        return meta

    def markets(self, venue: VenueId) -> list[MarketMeta]:
        venue = VenueId(venue)
        if venue not in self.venues:
            raise VenueNotAvailable(venue, "not in this replay")
        return [meta for (v, _s), meta in sorted(self._metas.items()) if v == venue]

    def live_book(self, venue: VenueId, symbol: str) -> OrderBook | None:
        return self._books.get((VenueId(venue), normalize_symbol(symbol)))

    def live_ticker(self, venue: VenueId, symbol: str) -> Ticker | None:
        return self._tickers.get((VenueId(venue), normalize_symbol(symbol)))

    def book_depth_cap(self, venue: VenueId) -> int:
        if self._depth_cap is not None:
            return self._depth_cap
        return min(HUB_BOOK_DEPTH, VENUE_BOOK_LEVELS.get(VenueId(venue), HUB_BOOK_DEPTH))

    def rest_budget(self, venue: VenueId) -> RateLimitBudget | None:
        budget = self._rest_budget
        if budget is None or budget.venue != VenueId(venue):
            return None
        return budget

    def set_rest_budget(self, budget: RateLimitBudget | None) -> None:
        self._rest_budget = budget

    async def add_market_listener(
        self,
        venue: VenueId,
        symbol: str,
        listener: MarketListener,
        *,
        channels: frozenset[str] = LISTENER_CHANNELS,
    ) -> ListenerHandle:
        venue = VenueId(venue)
        symbol = normalize_symbol(symbol)
        self.market_meta(venue, symbol)  # UnknownMarket / VenueNotAvailable
        wanted = frozenset(channels)
        if not wanted or not wanted <= LISTENER_CHANNELS:
            raise ValueError("channels must be a non-empty subset of {'book', 'trades'}")
        self._next_id += 1
        handle = ListenerHandle(id=self._next_id, venue=venue, symbol=symbol, channels=wanted)
        self._listeners.setdefault((venue, symbol), {})[handle.id] = (listener, wanted)
        book = self._books.get((venue, symbol))
        if book is not None and "book" in wanted:
            listener.on_book(book)
        return handle

    def remove_market_listener(self, handle: ListenerHandle) -> None:
        self._listeners.get((handle.venue, handle.symbol), {}).pop(handle.id, None)

    def add_connection_listener(self, callback: ConnectionListener) -> None:
        self._connection.append(callback)

    async def candles(
        self,
        venue: VenueId,
        symbol: str,
        timeframe: Timeframe,
        *,
        limit: int = 500,
        end: datetime | None = None,
    ) -> list[Candle]:
        raise VenueNotAvailable(VenueId(venue), "a replay has no candle history")

    # --- feeding ------------------------------------------------------------------------

    def listener_count(self, venue: VenueId, symbol: str) -> int:
        return len(self._listeners.get((VenueId(venue), normalize_symbol(symbol)), {}))

    async def feed(self, event: ReplayEvent) -> None:
        """Apply one tape event and deliver it to the market's listeners, inline."""
        self.fed += 1
        if event.kind == "book" and event.book is not None:
            key = (event.book.venue, event.book.symbol)
            self._books[key] = event.book
            for listener, channels in list(self._listeners.get(key, {}).values()):
                if "book" in channels:
                    listener.on_book(event.book)
        elif event.kind == "trade" and event.trade is not None:
            key = (event.trade.venue, event.trade.symbol)
            for listener, channels in list(self._listeners.get(key, {}).values()):
                if "trades" in channels:
                    listener.on_trade(event.trade, event.t)
        elif event.kind == "invalid":
            if event.venue is None or event.symbol is None:
                raise ValueError("an invalid event needs its tape's venue and symbol")
            key = (event.venue, event.symbol)
            self._books[key] = None
            for listener, channels in list(self._listeners.get(key, {}).values()):
                if "book" in channels:
                    listener.on_book_invalid(event.venue, event.symbol, event.reason or "")
        elif event.kind == "ticker" and event.ticker is not None:
            self._tickers[(event.ticker.venue, event.ticker.symbol)] = event.ticker

    def disconnect(self, venue: VenueId, connected: bool, reason: str | None = None) -> None:
        """Tell connection listeners a venue (dis)connected (tests)."""
        for callback in list(self._connection):
            callback(VenueId(venue), connected, reason)


# --------------------------------------------------------------------------- the driver


class ReplayDriver:
    """Plays events on virtual time: for each event, run every timer due before it, feed it,
    and wait until every worker is idle again (``settle``)."""

    def __init__(
        self,
        events: Sequence[ReplayEvent],
        *,
        scheduler: VirtualScheduler,
        market: ReplayMarket,
    ) -> None:
        self._events = list(events)
        self._scheduler = scheduler
        self._market = market
        self._position = 0

    @property
    def remaining(self) -> int:
        return len(self._events) - self._position

    async def run(
        self,
        *,
        until: datetime | None = None,
        on_event: Callable[[ReplayEvent], Awaitable[None]] | None = None,
    ) -> None:
        """Play the tape (up to ``until``, inclusive; then time moves on to ``until``)."""
        while self._position < len(self._events):
            event = self._events[self._position]
            if until is not None and event.t > until:
                break
            await self._scheduler.run_until(event.t)
            await self._market.feed(event)
            await self._scheduler.settle()
            self._position += 1
            if on_event is not None:
                await on_event(event)
        if until is not None:
            await self._scheduler.run_until(until)

    async def advance(self, seconds: float) -> None:
        """Move time with no events (timers fire)."""
        await self._scheduler.advance(seconds)


def shifted(event: ReplayEvent, *, t: datetime) -> ReplayEvent:
    """A copy of ``event`` received at ``t`` instead (synthetic scenarios)."""
    book = event.book.evolve(received_at=t) if event.book is not None else None
    return replace(event, t=t, book=book)
