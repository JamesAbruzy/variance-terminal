"""Helpers for paper venue tests (PAPER owns this file; other builders import, never edit).

Build a paper venue on a replay market with virtual time, no network, no database::

    h = await PaperHarness.create(LIGHTER_SOL)            # Lighter SOL-PERP, tick 0.001
    adapter = h.adapter()                                 # PaperLighterAdapter (permit: allow)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    order = await h.place(side=Side.BUY, price="99.990", size="1.0")   # runs virtual time
    await h.feed(h.trade("t1", price="99.980", size="2", side=Side.SELL))
    assert h.fills()[0].size == Decimal("1.0")

Tapes for the replay harness::

    header = synthetic_header(LIGHTER_SOL, "a book, then a print")
    events = [book_event(T0, bids=..., asks=...), trade_event(T0 + ms(80), "t1", ...)]
    write_tape(path, header, events)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from app.core.config import LighterAccountTier, Settings
from app.core.scheduler import VirtualScheduler
from app.domain.enums import MarketType, Side, TimeInForce, VenueId
from app.domain.funding import funding_unit_confirmed
from app.domain.models import (
    BookLevel,
    Fill,
    FundingRate,
    MarketMeta,
    Order,
    OrderBook,
    OrderRequest,
    RateLimitBudget,
    Ticker,
    Trade,
)
from app.domain.symbols import PERP_SETTLE_COIN, parse_symbol
from app.paper.adapter import PaperVenueAdapter
from app.paper.broker import PaperBroker
from app.paper.config import PaperConfig
from app.paper.replay import (
    ReplayEvent,
    ReplayHeader,
    ReplayMarket,
    dump_event,
    dump_header,
)
from app.paper.store import MemoryPaperStore, PaperStore
from app.venues.base import PaperPermit

FIXTURES_REPLAY = Path(__file__).resolve().parent / "fixtures" / "replay"
T0 = datetime(2026, 10, 11, 12, 0, 0, tzinfo=UTC)


def ms(value: float) -> timedelta:
    return timedelta(milliseconds=value)


# --------------------------------------------------------------------------- markets


@dataclass(frozen=True)
class MarketSpec:
    venue: VenueId
    symbol: str
    tick: str = "0.001"
    lot: str = "0.001"
    min_size: str = "0.001"
    min_notional: str = "1"
    max_price_sig_figs: int | None = None
    # A recorded tape's real rules (from_meta); None = built from the fields above.
    real_meta: MarketMeta | None = None

    @classmethod
    def from_meta(cls, meta: MarketMeta) -> MarketSpec:
        return cls(
            venue=meta.venue,
            symbol=meta.symbol,
            tick=str(meta.tick_size),
            lot=str(meta.lot_size),
            min_size=str(meta.min_size),
            min_notional=str(meta.min_notional),
            max_price_sig_figs=meta.max_price_sig_figs,
            real_meta=meta,
        )

    def meta(self) -> MarketMeta:
        if self.real_meta is not None:
            return self.real_meta
        parsed = parse_symbol(self.symbol)
        quote = (
            PERP_SETTLE_COIN[self.venue] if parsed.market_type == MarketType.PERP else parsed.quote
        )
        if parsed.market_type == MarketType.PERP and self.symbol.endswith("-USDC-PERP"):
            quote = "USDC"
        return MarketMeta(
            venue=self.venue,
            symbol=self.symbol,
            market_type=parsed.market_type,
            base=parsed.base,
            quote=quote,
            tick_size=Decimal(self.tick),
            lot_size=Decimal(self.lot),
            min_size=Decimal(self.min_size),
            min_notional=Decimal(self.min_notional),
            max_price_sig_figs=self.max_price_sig_figs,
        )


LIGHTER_SOL = MarketSpec(VenueId.LIGHTER, "SOL-PERP")
HYPERLIQUID_BTC = MarketSpec(
    VenueId.HYPERLIQUID,
    "BTC-PERP",
    tick="1",
    lot="0.00001",
    min_size="0.00001",
    min_notional="10",
    max_price_sig_figs=5,
)
BINANCE_SOL = MarketSpec(VenueId.BINANCE, "SOL-PERP", tick="0.01", lot="0.01", min_size="0.01")
BINANCE_SOL_SPOT = MarketSpec(VenueId.BINANCE, "SOL/USDT", tick="0.01", lot="0.001")


def synthetic_header(spec: MarketSpec, description: str) -> ReplayHeader:
    return ReplayHeader(
        format="replay/1",
        venue=spec.venue,
        symbol=spec.symbol,
        meta=spec.meta(),
        source="synthetic",
        description=description,
        recorded_at=None,
    )


def _levels(pairs: Iterable[tuple[str, str]]) -> tuple[BookLevel, ...]:
    return tuple(BookLevel(price=Decimal(p), size=Decimal(s)) for p, s in pairs)


def make_book(
    spec: MarketSpec,
    t: datetime,
    *,
    bids: Iterable[tuple[str, str]] = (),
    asks: Iterable[tuple[str, str]] = (),
    ts: datetime | None = None,
    seq: int | None = None,
) -> OrderBook:
    return OrderBook(
        venue=spec.venue,
        symbol=spec.symbol,
        bids=_levels(bids),
        asks=_levels(asks),
        ts=ts or t,
        received_at=t,
        seq=seq,
    )


def book_event(
    spec: MarketSpec,
    t: datetime,
    *,
    bids: Iterable[tuple[str, str]] = (),
    asks: Iterable[tuple[str, str]] = (),
    ts: datetime | None = None,
    seq: int | None = None,
) -> ReplayEvent:
    book = make_book(spec, t, bids=bids, asks=asks, ts=ts, seq=seq)
    return ReplayEvent(t=t, kind="book", book=book, venue=spec.venue, symbol=spec.symbol)


def trade_event(
    spec: MarketSpec,
    t: datetime,
    trade_id: str | None,
    *,
    price: str,
    size: str,
    side: Side,
    ts: datetime | None = None,
) -> ReplayEvent:
    trade = Trade(
        venue=spec.venue,
        symbol=spec.symbol,
        trade_id=trade_id,
        price=Decimal(price),
        size=Decimal(size),
        side=side,
        ts=ts or t,
    )
    return ReplayEvent(t=t, kind="trade", trade=trade, venue=spec.venue, symbol=spec.symbol)


def invalid_event(spec: MarketSpec, t: datetime, reason: str = "book resync") -> ReplayEvent:
    return ReplayEvent(t=t, kind="invalid", reason=reason, venue=spec.venue, symbol=spec.symbol)


def ticker_event(
    spec: MarketSpec,
    t: datetime,
    *,
    mark: str | None = None,
    mid: str | None = None,
    rate: str | None = None,
    next_funding_time: datetime | None = None,
    interval_hours: int = 1,
) -> ReplayEvent:
    funding = None
    if rate is not None:
        funding = FundingRate(
            venue=spec.venue,
            symbol=spec.symbol,
            rate=Decimal(rate),
            interval_hours=interval_hours,
            next_funding_time=next_funding_time,
            ts=t,
            unit_confirmed=funding_unit_confirmed(spec.venue),
        )
    ticker = Ticker(
        venue=spec.venue,
        symbol=spec.symbol,
        mark=Decimal(mark) if mark is not None else None,
        mid=Decimal(mid) if mid is not None else None,
        funding=funding,
        ts=t,
    )
    return ReplayEvent(t=t, kind="ticker", ticker=ticker, venue=spec.venue, symbol=spec.symbol)


def write_tape(path: Path, header: ReplayHeader, events: Sequence[ReplayEvent]) -> None:
    lines = [dump_header(header), *(dump_event(event) for event in events)]
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


# --------------------------------------------------------------------------- alerts


@dataclass
class RecordingAlerts:
    """An AlertSink that keeps every alert."""

    alerts: list[tuple[str, str, str, str]] = field(default_factory=list)

    def alert(
        self,
        kind: str,
        severity: Literal["info", "warning", "error"],
        title: str,
        detail: str,
        *,
        key: str | None = None,
        grid_id: int | None = None,
    ) -> None:
        self.alerts.append((kind, severity, title, detail))

    def kinds(self) -> list[str]:
        return [kind for kind, *_rest in self.alerts]


# --------------------------------------------------------------------------- the harness


def allow() -> PaperPermit:
    return PaperPermit(lambda: True)


@dataclass
class AccountEvents:
    """What one paper account emitted, in order (the order manager's view)."""

    events: list[Order | Fill] = field(default_factory=list)

    async def on_order(self, order: Order) -> None:
        self.events.append(order)

    async def on_fill(self, fill: Fill) -> None:
        self.events.append(fill)

    def orders(self) -> list[Order]:
        return [e for e in self.events if isinstance(e, Order)]

    def fills(self) -> list[Fill]:
        return [e for e in self.events if isinstance(e, Fill)]


class PaperHarness:
    """A paper broker on a replay market and a virtual clock (see the module docstring)."""

    def __init__(
        self,
        *,
        specs: Sequence[MarketSpec],
        config: PaperConfig,
        store: PaperStore,
        settings: Settings,
        start: datetime,
        rest_budget: RateLimitBudget | None = None,
    ) -> None:
        self.specs = list(specs)
        self.spec = specs[0]
        self.config = config
        self.store = store
        self.settings = settings
        self.scheduler = VirtualScheduler(start)
        headers = [synthetic_header(spec, "harness") for spec in specs]
        self.market = ReplayMarket([(h, []) for h in headers], rest_budget=rest_budget)
        self.alerts = RecordingAlerts()
        self.broker = PaperBroker(
            settings=settings,
            config=config,
            market=self.market,
            sessionmaker=None,
            clock=self.scheduler.now,
            scheduler=self.scheduler,
            alerts=self.alerts,
            store=store,
        )
        self.events: dict[tuple[VenueId, str], AccountEvents] = {}
        self._seq = 0
        # Real sleeps per virtual step in finish(): 0 for the paper venue alone (its workers
        # are idle probes, so settle() already waits for their database writes).
        self.real_waits = 0

    @classmethod
    async def create(
        cls,
        *specs: MarketSpec,
        config: PaperConfig | None = None,
        store: PaperStore | None = None,
        tier: LighterAccountTier = LighterAccountTier.STANDARD,
        start: datetime = T0,
        subscribe: bool = True,
        hold: bool = True,
        rest_budget: RateLimitBudget | None = None,
    ) -> PaperHarness:
        """A started harness. ``hold``: the markets are followed from the start (as a running
        grid does with ``ensure_market``); without it the paper venue only listens to markets
        where it has orders."""
        settings = Settings(_env_file=None, lighter_account_tier=tier)
        harness = cls(
            specs=specs or (LIGHTER_SOL,),
            config=config or PaperConfig(),
            store=store or MemoryPaperStore(),
            settings=settings,
            start=start,
            rest_budget=rest_budget,
        )
        await harness.broker.start()
        if hold:
            for spec in harness.specs:
                await harness.broker.ensure_market(spec.venue, spec.symbol, "test")
        if subscribe:
            for spec in harness.specs:
                await harness.subscribe(spec.venue)
        return harness

    async def close(self) -> None:
        await self.broker.stop()

    def adapter(self, venue: VenueId | None = None, account: str = "main") -> PaperVenueAdapter:
        return self.broker.adapter(venue or self.spec.venue, account, trading_permit=allow())

    async def subscribe(self, venue: VenueId, account: str = "main") -> AccountEvents:
        events = self.events.setdefault((venue, account), AccountEvents())
        await self.adapter(venue, account).subscribe_account(events.on_order, events.on_fill)
        await self.settle()
        return events

    def account_events(self, venue: VenueId | None = None) -> AccountEvents:
        return self.events.setdefault((venue or self.spec.venue, "main"), AccountEvents())

    def fills(self, venue: VenueId | None = None) -> list[Fill]:
        return self.account_events(venue).fills()

    def orders(self, venue: VenueId | None = None) -> list[Order]:
        return self.account_events(venue).orders()

    @property
    def now(self) -> datetime:
        return self.scheduler.now()

    async def settle(self) -> None:
        await self.scheduler.settle()

    async def advance(self, seconds: float) -> None:
        await self.scheduler.advance(seconds)

    async def play(
        self,
        events: Sequence[ReplayEvent],
        actions: Sequence[tuple[datetime, Callable[[PaperHarness], Awaitable[Any]]]] = (),
    ) -> None:
        """Play a tape on virtual time, running each action (e.g. placing an order with
        ``start_place``) at its time, between the events."""
        pending = sorted(actions, key=lambda action: action[0])
        index = 0
        for event in events:
            while index < len(pending) and pending[index][0] <= event.t:
                when, action = pending[index]
                await self.scheduler.run_until(when)
                await action(self)
                await self.settle()
                index += 1
            await self.feed(event)
        for when, action in pending[index:]:
            await self.scheduler.run_until(when)
            await action(self)
            await self.settle()

    async def feed(self, *events: ReplayEvent) -> None:
        """Deliver events at their times (moving virtual time to each first)."""
        for event in events:
            await self.scheduler.run_until(event.t)
            await self.market.feed(event)
            await self.scheduler.settle()

    # --- event builders at the current time (or ``at``) -------------------------------

    def book(
        self,
        *,
        bids: Iterable[tuple[str, str]] = (),
        asks: Iterable[tuple[str, str]] = (),
        at: datetime | None = None,
        ts: datetime | None = None,
        spec: MarketSpec | None = None,
    ) -> ReplayEvent:
        t = at or self.now
        return book_event(spec or self.spec, t, bids=bids, asks=asks, ts=ts)

    def trade(
        self,
        trade_id: str | None,
        *,
        price: str,
        size: str,
        side: Side,
        at: datetime | None = None,
        ts: datetime | None = None,
        spec: MarketSpec | None = None,
    ) -> ReplayEvent:
        t = at or self.now
        return trade_event(spec or self.spec, t, trade_id, price=price, size=size, side=side, ts=ts)

    # --- orders ---------------------------------------------------------------------------

    def request(
        self,
        *,
        side: Side,
        price: str,
        size: str,
        tif: TimeInForce = TimeInForce.POST_ONLY,
        reduce_only: bool = False,
        client_id: str | None = None,
        spec: MarketSpec | None = None,
    ) -> OrderRequest:
        spec = spec or self.spec
        self._seq += 1
        return OrderRequest(
            client_id=client_id or str(self._seq),
            venue=spec.venue,
            account="main",
            symbol=spec.symbol,
            side=side,
            price=Decimal(price),
            size=Decimal(size),
            time_in_force=tif,
            post_only=tif == TimeInForce.POST_ONLY,
            reduce_only=reduce_only,
        )

    def start_place(self, request: OrderRequest) -> asyncio.Task[Order]:
        """Start a place call (it answers after the simulated latency, on virtual time)."""
        adapter = self.adapter(request.venue)
        return asyncio.get_running_loop().create_task(adapter.place_order(request))

    async def place(self, *, wait_s: float = 2.0, **kwargs: Any) -> Order:
        """Place an order and run virtual time until the call answers."""
        task = self.start_place(self.request(**kwargs))
        return await self.finish(task, wait_s=wait_s)

    async def finish(self, task: asyncio.Future[Any], *, wait_s: float = 2.0) -> Any:
        """Run virtual time (in small steps) until ``task`` is done.

        With ``real_waits`` > 0, that many short real sleeps come before each virtual step:
        a database write the paper workers do not track (the order manager's client ids, say)
        runs in a thread and needs real time, not virtual time, to finish."""
        await self.settle()
        steps = 0
        while not task.done() and steps < int(wait_s / 0.01):
            for _ in range(self.real_waits):  # real time for database threads only
                if task.done():
                    break
                await asyncio.sleep(0.001)
                await self.settle()
            if task.done():
                break
            await self.advance(0.01)
            steps += 1
        if not task.done():
            raise TimeoutError("the paper call did not answer in virtual time")
        return task.result()
