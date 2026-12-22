"""Test doubles for the order manager (ARCHITECTURE Part 5 §14.1). Other builders import these;
only the ORDERS builder edits this file.

- ``FakeTradingAdapter``: a scriptable trading adapter. It keeps its own "venue truth" (orders,
  fills, positions, balances), and each place / cancel can be scripted: rest, accept, unknown,
  raise, reject, a blocked ``_submit_order``, stream events in any order, ``get_order`` answers.
  It is ``simulated`` (so a ``PaperPermit`` is accepted) and goes through the REAL base-class
  gate (permit, metadata, ``validate_order``) before ``_submit_order``.
- ``PermissiveRisk``: a ``RiskCheck`` that allows everything, with real reservations and an
  optional cap on live orders plus reservations (for the concurrency tests).
- ``RecordingAlerts`` / ``RecordingListener``: capture alerts and order events.
- ``build_order_manager``: a started ``OrderManager`` on a temporary SQLite file, a
  ``VirtualScheduler`` and fake adapters.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

from helpers import create_schema, sqlite_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.scheduler import VirtualScheduler
from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import (
    AdapterStatus,
    Liquidity,
    MarketType,
    OrderState,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
    TradingMode,
    VenueId,
)
from app.domain.models import (
    Balance,
    Candle,
    Fill,
    FundingRate,
    MarketMeta,
    Order,
    OrderRequest,
    Position,
    RateLimitBudget,
    Ticker,
)
from app.domain.order_state import TERMINAL_STATES
from app.orders.client_ids import encode_client_id
from app.orders.context import CURRENT_ORDER_CONTEXT, OrderContext
from app.orders.manager import OrderManager, OrderManagerConfig
from app.orders.reconcile import ReconcileReport
from app.orders.records import FillRecord, ManagedOrder
from app.orders.types import (
    OrderOwner,
    OrderPurpose,
    PlaceIntent,
    Priority,
    RiskVerdict,
)
from app.venues.base import (
    MAIN_ACCOUNT,
    BookHandler,
    CancelOutcomeUnknown,
    CandleHandler,
    FillHandler,
    NotSupportedError,
    OrderHandler,
    OrderNotOpen,
    OrderRejectedLocally,
    PaperPermit,
    StreamChannel,
    TradeHandler,
    TradingPermit,
    VenueAdapter,
)
from app.venues.errors import UnknownSymbolError, VenueRateLimited

D = Decimal
T0 = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)

# --------------------------------------------------------------------------- market metadata


def fake_meta(venue: VenueId = VenueId.LIGHTER, symbol: str = "SOL-PERP") -> MarketMeta:
    """A plausible market: tick 0.01, lot 0.001, minimum $10 (Hyperliquid: 5 significant
    figures; Binance perps settle in USDT)."""
    venue = VenueId(venue)
    quote = "USDT" if venue == VenueId.BINANCE else "USDC"
    spot = "/" in symbol
    base = symbol.split("/")[0] if spot else symbol.split("-")[0]
    return MarketMeta(
        venue=venue,
        symbol=symbol,
        market_type=MarketType.SPOT if spot else MarketType.PERP,
        base=base,
        quote=symbol.split("/")[1] if spot else quote,
        tick_size=D("0.01"),
        lot_size=D("0.001"),
        min_size=D("0.001"),
        min_notional=D("10"),
        maker_fee=D("0"),
        taker_fee=D("0"),
        max_price_sig_figs=5 if venue == VenueId.HYPERLIQUID else None,
    )


# --------------------------------------------------------------------------- the fake adapter

# What the next place does. "rests" variants say whether the venue really has the order.
PLACE_ACTIONS = frozenset(
    {
        "rest",  # resting, answered resting
        "accept",  # the venue has it (pending, with a venue order id); answered pending
        "pending_absent",  # answered pending (unknown); the venue never got it
        "pending_rests",  # answered pending (unknown); the venue has it resting
        "raise_absent",  # raises an unclear error; the venue never got it
        "raise_rests",  # raises an unclear error; the venue has it resting
        "reject",  # a definite venue rejection
        "local",  # OrderRejectedLocally (nothing sent)
        "rate_limited",  # VenueRateLimited (nothing sent)
        "fill",  # filled at once (one maker fill)
        "block",  # waits for ``release_block()``, then does ``after_block``
    }
)
CANCEL_ACTIONS = frozenset(
    {
        "ack",  # acknowledged; the venue cancels a live order (OrderNotOpen when not live)
        "ack_keep",  # acknowledged, but the order stays open (a lost cancel)
        "not_open",  # OrderNotOpen, whatever the venue has
        "unknown",  # CancelOutcomeUnknown; the order stays as it is
        "unknown_cancelled",  # CancelOutcomeUnknown, but the venue did cancel it
        "raise",  # any other exception
    }
)


class FakeTradingAdapter(VenueAdapter):
    """A scriptable trading adapter with its own venue truth. Build one per test with
    ``FakeTradingAdapter.for_venue(VenueId.LIGHTER)(clock=...)``."""

    venue_id: ClassVar[VenueId] = VenueId.LIGHTER
    status = AdapterStatus.TRADING
    simulated: ClassVar[bool] = True
    absent_grace_s: ClassVar[float | None] = 30.0
    supports_amend = False

    @classmethod
    def for_venue(
        cls, venue: VenueId, *, absent_grace_s: float | None = 30.0
    ) -> type[FakeTradingAdapter]:
        return type(
            f"Fake{VenueId(venue).value.capitalize()}TradingAdapter",
            (cls,),
            {"venue_id": VenueId(venue), "absent_grace_s": absent_grace_s},
        )

    def __init__(
        self,
        settings: Settings | None = None,
        account: str = MAIN_ACCOUNT,
        *,
        trading_permit: TradingPermit | None = None,
        clock: Callable[[], datetime] | None = None,
        metas: Iterable[MarketMeta] | None = None,
    ) -> None:
        super().__init__(
            settings or Settings(_env_file=None),
            account,
            trading_permit=trading_permit if trading_permit is not None else PaperPermit(_allow),
        )
        self.clock = clock or (lambda: datetime.now(UTC))
        metas = list(metas) if metas is not None else [fake_meta(self.venue_id)]
        self.metas: dict[str, MarketMeta] = {meta.symbol: meta for meta in metas}
        # The venue's truth.
        self.venue_orders: dict[str, Order] = {}  # by our client id
        self.foreign_orders: list[Order] = []  # open orders that are not ours
        self.venue_fills: list[Fill] = []
        self.positions: list[Position] = []
        self.balances: list[Balance] = []
        # Scripts.
        self.place_script: deque[str] = deque()
        self.default_place = "rest"
        self.after_block = "rest"
        self.cancel_script: deque[str] = deque()
        self.default_cancel = "ack"
        self.cancel_all_errors: deque[BaseException] = deque()
        self.lookup_overrides: dict[str, Order | BaseException | None] = {}
        self.read_errors: dict[str, BaseException] = {}  # method name -> raised (each time)
        self.auto_stream = False  # emit stream events for every venue change
        # Stream handlers.
        self.on_order: OrderHandler | None = None
        self.on_fill: FillHandler | None = None
        # What happened.
        self.submitted: list[OrderRequest] = []
        self.submit_contexts: list[OrderContext | None] = []
        self.cancel_calls: list[str] = []
        self.cancel_all_calls = 0
        self.lookups: list[str] = []
        self.reads: Counter[str] = Counter()
        self.submit_entered = asyncio.Event()
        self._release = asyncio.Event()
        self._seq = itertools.count(1)
        self._fill_seq = itertools.count(1)

    # --- scripting helpers -------------------------------------------------------------------

    def script_place(self, *actions: str) -> None:
        for action in actions:
            if action not in PLACE_ACTIONS:
                raise ValueError(f"unknown place action {action!r}")
            self.place_script.append(action)

    def script_cancel(self, *actions: str) -> None:
        for action in actions:
            if action not in CANCEL_ACTIONS:
                raise ValueError(f"unknown cancel action {action!r}")
            self.cancel_script.append(action)

    def release_block(self) -> None:
        self._release.set()

    def simulate_reconnect(self) -> None:
        self.account_reconnected()

    # --- the venue's truth -------------------------------------------------------------------

    def _venue_order(
        self,
        request: OrderRequest,
        state: OrderState,
        *,
        filled: Decimal | None = None,
        venue_order_id: str | None = None,
    ) -> Order:
        filled_size = filled if filled is not None else request.size - request.size
        return Order(
            client_id=request.client_id,
            venue=self.venue_id,
            account=self.account,
            symbol=request.symbol,
            side=request.side,
            order_type=OrderType.LIMIT,
            time_in_force=request.time_in_force,
            price=request.price,
            size=request.size,
            filled_size=filled_size,
            avg_fill_price=request.price if filled_size > 0 else None,
            state=state,
            post_only=request.post_only,
            reduce_only=request.reduce_only,
            venue_order_id=venue_order_id or f"v{next(self._seq)}",
            venue_client_id=encode_client_id(self.venue_id, request.client_id),
            created_at=self.clock(),
            updated_at=self.clock(),
        )

    def set_order(self, order: Order) -> None:
        if order.client_id is None:
            raise ValueError("venue orders of this fake are keyed by client id")
        self.venue_orders[order.client_id] = order

    def venue_state(self, client_id: str) -> OrderState | None:
        order = self.venue_orders.get(client_id)
        return order.state if order is not None else None

    async def change(self, client_id: str, **changes: Any) -> Order:
        """Change a venue order (``state``, ``filled_size``...) and stream it if auto."""
        order = self.venue_orders[client_id]
        changes.setdefault("updated_at", self.clock())
        updated = order.evolve(**changes)
        self.venue_orders[client_id] = updated
        if self.auto_stream:
            await self.emit_order(updated)
        return updated

    def make_fill(
        self,
        client_id: str,
        size: Decimal,
        *,
        price: Decimal | None = None,
        fee: Decimal = D("0"),
        liquidity: Liquidity = Liquidity.MAKER,
        with_client_id: bool = True,
        fill_id: str | None = None,
    ) -> Fill:
        order = self.venue_orders[client_id]
        return Fill(
            fill_id=fill_id or f"f{next(self._fill_seq)}",
            venue=self.venue_id,
            account=self.account,
            symbol=order.symbol,
            side=order.side,
            price=price if price is not None else order.price,
            size=size,
            fee=fee,
            fee_asset="USDT" if self.venue_id == VenueId.BINANCE else "USDC",
            liquidity=liquidity,
            client_id=client_id if with_client_id else None,
            venue_client_id=order.venue_client_id if with_client_id else None,
            venue_order_id=order.venue_order_id,
            ts=self.clock(),
        )

    async def fill(
        self, client_id: str, size: Decimal, *, emit: bool | None = None, **kwargs: Any
    ) -> tuple[Fill, Order]:
        """Fill ``size`` of a venue order: the fill, then the order update (emitted in that
        order when streaming)."""
        order = self.venue_orders[client_id]
        filled = order.filled_size + size
        state = OrderState.FILLED if filled == order.size else OrderState.PARTIALLY_FILLED
        fill = self.make_fill(client_id, size, **kwargs)
        self.venue_fills.append(fill)
        updated = order.evolve(
            filled_size=filled, state=state, avg_fill_price=order.price, updated_at=self.clock()
        )
        self.venue_orders[client_id] = updated
        if emit if emit is not None else self.auto_stream:
            await self.emit_fill(fill)
            await self.emit_order(updated)
        return fill, updated

    async def emit_order(self, order: Order) -> None:
        if self.on_order is not None:
            await self.on_order(order)

    async def emit_fill(self, fill: Fill) -> None:
        if self.on_fill is not None:
            await self.on_fill(fill)

    # --- trading -----------------------------------------------------------------------------

    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        self.submitted.append(request)
        self.submit_contexts.append(CURRENT_ORDER_CONTEXT.get())
        self.submit_entered.set()
        action = self.place_script.popleft() if self.place_script else self.default_place
        if action == "block":
            await self._release.wait()
            action = self.after_block
        return await self._do_place(request, action)

    async def _do_place(self, request: OrderRequest, action: str) -> Order:
        if action == "rest":
            order = self._venue_order(request, OrderState.RESTING)
            self.set_order(order)
            if self.auto_stream:
                await self.emit_order(order)
            return order
        if action == "accept":
            order = self._venue_order(request, OrderState.PENDING)
            self.set_order(order)
            return order
        if action in ("pending_absent", "pending_rests"):
            if action == "pending_rests":
                self.set_order(self._venue_order(request, OrderState.RESTING))
            return self._venue_order(request, OrderState.PENDING).evolve(venue_order_id=None)
        if action == "raise_absent":
            raise ConnectionError("connection reset by the venue")
        if action == "raise_rests":
            self.set_order(self._venue_order(request, OrderState.RESTING))
            raise TimeoutError("no answer within 5 s")
        if action == "reject":
            order = self._venue_order(request, OrderState.REJECTED).evolve(
                reject_reason="post-only order would cross"
            )
            self.set_order(order)
            return order
        if action == "local":
            raise OrderRejectedLocally(["Insufficient paper balance."])
        if action == "rate_limited":
            raise VenueRateLimited(1.0, venue=self.venue_id)
        if action == "fill":
            order = self._venue_order(request, OrderState.RESTING)
            self.set_order(order)
            _fill, updated = await self.fill(request.client_id, request.size)
            return updated
        raise AssertionError(f"unknown place action {action}")

    async def _submit_amend(
        self, order: Order, *, price: Decimal | None, size: Decimal | None, meta: MarketMeta
    ) -> Order:
        raise NotSupportedError("the fake adapter does not amend")

    async def cancel_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> None:
        self.cancel_calls.append(client_id or venue_order_id or "?")
        action = self.cancel_script.popleft() if self.cancel_script else self.default_cancel
        order = self.venue_orders.get(client_id or "")
        if action == "not_open":
            raise OrderNotOpen(self.venue_id, symbol, client_id=client_id)
        if action == "unknown":
            raise CancelOutcomeUnknown(self.venue_id, symbol, client_id=client_id, detail="timeout")
        if action == "raise":
            raise RuntimeError("venue error 500")
        if order is None or order.state in TERMINAL_STATES:
            raise OrderNotOpen(self.venue_id, symbol, client_id=client_id)
        if action == "ack_keep":
            return
        await self._cancel_venue_order(order)
        if action == "unknown_cancelled":
            raise CancelOutcomeUnknown(self.venue_id, symbol, client_id=client_id, detail="timeout")

    async def _cancel_venue_order(self, order: Order) -> None:
        assert order.client_id is not None
        state = OrderState.CANCELLED if order.filled_size < order.size else OrderState.FILLED
        updated = order.evolve(state=state, updated_at=self.clock())
        self.venue_orders[order.client_id] = updated
        if self.auto_stream:
            await self.emit_order(updated)

    async def cancel_all(self, symbol: str | None = None) -> int:
        self.cancel_all_calls += 1
        if self.cancel_all_errors:
            raise self.cancel_all_errors.popleft()
        count = 0
        for order in list(self.venue_orders.values()):
            if order.state in TERMINAL_STATES or (symbol and order.symbol != symbol):
                continue
            await self._cancel_venue_order(order)
            count += 1
        foreign = [o for o in self.foreign_orders if symbol and o.symbol != symbol]
        count += len(self.foreign_orders) - len(foreign)
        self.foreign_orders = foreign
        return count

    # --- account reads -------------------------------------------------------------------------

    def _maybe_raise(self, method: str) -> None:
        self.reads[method] += 1
        error = self.read_errors.get(method)
        if error is not None:
            raise error

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        self._maybe_raise("get_open_orders")
        live = [
            o
            for o in [*self.venue_orders.values(), *self.foreign_orders]
            if o.state not in TERMINAL_STATES and (symbol is None or o.symbol == symbol)
        ]
        return live

    async def get_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> Order | None:
        self.lookups.append(client_id or venue_order_id or "?")
        self._maybe_raise("get_order")
        if client_id is not None and client_id in self.lookup_overrides:
            answer = self.lookup_overrides[client_id]
            if isinstance(answer, BaseException):
                raise answer
            return answer
        if client_id is not None:
            return self.venue_orders.get(client_id)
        for order in self.venue_orders.values():
            if order.venue_order_id == venue_order_id:
                return order
        return None

    async def get_fills(
        self, symbol: str | None = None, since: datetime | None = None
    ) -> list[Fill]:
        self._maybe_raise("get_fills")
        return [
            f
            for f in self.venue_fills
            if (symbol is None or f.symbol == symbol) and (since is None or f.ts >= since)
        ]

    async def get_positions(self) -> list[Position]:
        self._maybe_raise("get_positions")
        return list(self.positions)

    async def get_balances(self) -> list[Balance]:
        self._maybe_raise("get_balances")
        return list(self.balances)

    async def subscribe_account(self, on_order: OrderHandler, on_fill: FillHandler) -> None:
        self.on_order, self.on_fill = on_order, on_fill

    async def unsubscribe_account(self) -> None:
        self.on_order = self.on_fill = None

    # --- metadata ------------------------------------------------------------------------------

    async def get_markets(self) -> list[MarketMeta]:
        return list(self.metas.values())

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        meta = self.metas.get(symbol)
        if meta is None:
            raise UnknownSymbolError(self.venue_id, symbol)
        return meta

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        return RateLimitBudget(
            venue=self.venue_id, limit=60, remaining=60, window_seconds=60, updated_at=self.clock()
        )

    def to_venue_symbol(self, symbol: str) -> str:
        return symbol

    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        return venue_symbol

    # --- market data: not this fake's job ---------------------------------------------------

    async def connect(self) -> None:
        raise NotSupportedError("fake trading adapter: no market data")

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        raise NotSupportedError("fake trading adapter: no market data")

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        raise NotSupportedError("fake trading adapter: no market data")

    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        raise NotSupportedError("fake trading adapter: no market data")

    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        raise NotSupportedError("fake trading adapter: no market data")

    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        raise NotSupportedError("fake trading adapter: no market data")

    async def get_funding(self, symbol: str) -> FundingRate:
        raise NotSupportedError("fake trading adapter: no market data")

    async def get_tickers(self) -> list[Ticker]:
        raise NotSupportedError("fake trading adapter: no market data")


def _allow() -> bool:
    return True


def context_permit() -> PaperPermit:
    """A paper permit that allows only inside an order-manager call (like the engine's)."""

    def check() -> bool | str:
        return True if CURRENT_ORDER_CONTEXT.get() is not None else "outside the order manager"

    return PaperPermit(check)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- risk


class PermissiveRisk:
    """A ``RiskCheck`` that allows everything, with real reservations.

    ``max_live`` (optional) refuses a place when the order manager's live orders plus the open
    reservations would exceed it: the concurrency tests use it to show that the
    check-and-reserve step lets exactly the allowed number through.
    """

    def __init__(self, *, max_live: int | None = None, refuse: str | None = None) -> None:
        self.max_live = max_live
        self.refuse = refuse
        self.om: OrderManager | None = None
        self.reservations: dict[int, PlaceIntent] = {}
        self._ids = itertools.count(1)
        self.checks = 0
        self.reserves = 0
        self.released: list[int] = []

    def bind(self, om: OrderManager) -> None:
        self.om = om

    def _verdict(self) -> RiskVerdict:
        if self.refuse is not None:
            return RiskVerdict(False, (self.refuse,))
        if self.max_live is not None:
            live = len(self.om.open_orders()) if self.om is not None else 0
            if live + len(self.reservations) + 1 > self.max_live:
                return RiskVerdict(False, (f"The engine already has {self.max_live} open orders.",))
        return RiskVerdict(True, ())

    def check_place(self, intent: PlaceIntent) -> RiskVerdict:
        self.checks += 1
        return self._verdict()

    def reserve(self, intent: PlaceIntent) -> RiskVerdict:
        self.reserves += 1
        verdict = self._verdict()  # checked again, then reserved: no await in between
        if not verdict.ok:
            return verdict
        reservation_id = next(self._ids)
        self.reservations[reservation_id] = intent
        return RiskVerdict(True, (), reservation_id)

    def release(self, reservation_id: int) -> None:
        if self.reservations.pop(reservation_id, None) is not None:
            self.released.append(reservation_id)

    def check_amend(
        self, order: ManagedOrder, price: Decimal | None, size: Decimal | None
    ) -> RiskVerdict:
        return RiskVerdict(True, ())


# --------------------------------------------------------------------------- alerts, listeners


@dataclass(frozen=True)
class RecordedAlert:
    kind: str
    severity: str
    title: str
    detail: str
    key: str | None
    grid_id: int | None


class RecordingAlerts:
    def __init__(self) -> None:
        self.alerts: list[RecordedAlert] = []

    def alert(
        self,
        kind: str,
        severity: Any,
        title: str,
        detail: str,
        *,
        key: str | None = None,
        grid_id: int | None = None,
    ) -> None:
        self.alerts.append(RecordedAlert(kind, str(severity), title, detail, key, grid_id))

    def kinds(self) -> list[str]:
        return [a.kind for a in self.alerts]


@dataclass
class RecordingListener:
    orders: list[tuple[ManagedOrder, OrderState | None]] = field(default_factory=list)
    fills: list[FillRecord] = field(default_factory=list)
    reports: list[ReconcileReport] = field(default_factory=list)
    events: list[str] = field(default_factory=list)  # "order:<cid>:<state>" / "fill:<id>"

    def on_order(self, order: ManagedOrder, previous: OrderState | None) -> None:
        self.orders.append((order, previous))
        self.events.append(f"order:{order.client_id}:{order.state.value}")

    def on_fill(self, fill: FillRecord) -> None:
        self.fills.append(fill)
        self.events.append(f"fill:{fill.fill_id}")

    def on_reconciled(self, report: ReconcileReport) -> None:
        self.reports.append(report)


# --------------------------------------------------------------------------- intents


def owner(
    grid_id: int | None = 1,
    purpose: OrderPurpose = OrderPurpose.BID,
    epoch: int | None = 0,
    rung: int | None = 0,
) -> OrderOwner:
    return OrderOwner(grid_id=grid_id, purpose=purpose, ladder_epoch=epoch, rung_index=rung)


def intent(
    *,
    venue: VenueId = VenueId.LIGHTER,
    account: str = MAIN_ACCOUNT,
    symbol: str = "SOL-PERP",
    side: Side = Side.BUY,
    price: str = "100.00",
    size: str = "0.200",
    rung: int = 0,
    grid_id: int | None = 1,
    purpose: OrderPurpose = OrderPurpose.BID,
    epoch: int = 0,
    priority: Priority = Priority.ENTRY,
    post_only: bool = True,
    reduce_only: bool = False,
) -> PlaceIntent:
    return PlaceIntent(
        venue=venue,
        account=account,
        symbol=symbol,
        side=side,
        price=D(price),
        size=D(size),
        time_in_force=TimeInForce.POST_ONLY if post_only else TimeInForce.IOC,
        post_only=post_only,
        reduce_only=reduce_only,
        owner=owner(grid_id, purpose, epoch, rung),
        priority=priority,
    )


# --------------------------------------------------------------------------- an environment


@dataclass
class OrderEnv:
    om: OrderManager
    adapters: dict[VenueId, FakeTradingAdapter]
    risk: PermissiveRisk
    alerts: RecordingAlerts
    listener: RecordingListener
    scheduler: VirtualScheduler
    sessionmaker: async_sessionmaker[AsyncSession]
    engine: AsyncEngine
    db_path: Path

    @property
    def adapter(self) -> FakeTradingAdapter:
        return next(iter(self.adapters.values()))

    async def settle(self) -> None:
        await self.scheduler.settle()

    async def advance(self, seconds: float) -> None:
        await self.scheduler.advance(seconds)

    async def close(self) -> None:
        await self.om.stop()
        await self.engine.dispose()


async def build_order_manager(
    db_path: Path,
    *,
    venues: Iterable[VenueId] = (VenueId.LIGHTER,),
    config: OrderManagerConfig | None = None,
    risk: PermissiveRisk | None = None,
    absent_grace_s: float | None = 30.0,
    start: datetime = T0,
    scheduler: VirtualScheduler | None = None,
    adapters: dict[VenueId, FakeTradingAdapter] | None = None,
    start_manager: bool = True,
    create: bool = True,
    market_usage: Callable[[VenueId, str], int | None] | None = None,
) -> OrderEnv:
    """A started order manager on a fresh (or existing, ``create=False``) SQLite file."""
    if create and not _exists(db_path):
        create_schema(db_path)
    engine = make_engine(sqlite_url(db_path))
    sessionmaker = make_sessionmaker(engine)
    scheduler = scheduler or VirtualScheduler(start)
    if adapters is None:
        adapters = {
            VenueId(venue): FakeTradingAdapter.for_venue(venue, absent_grace_s=absent_grace_s)(
                clock=scheduler.now
            )
            for venue in venues
        }
    risk = risk or PermissiveRisk()
    alerts = RecordingAlerts()
    om = OrderManager(
        adapters={(venue, adapter.account): adapter for venue, adapter in adapters.items()},
        sessionmaker=sessionmaker,
        clock=scheduler.now,
        scheduler=scheduler,
        mode=TradingMode.PAPER,
        risk=risk,
        alerts=alerts,
        config=config or OrderManagerConfig(),
        monotonic=lambda: scheduler.now().timestamp(),
        market_usage=market_usage or (lambda venue, window: None),
    )
    risk.bind(om)
    listener = RecordingListener()
    om.add_listener(listener)
    if start_manager:
        await om.start()
        await scheduler.settle()
    return OrderEnv(om, adapters, risk, alerts, listener, scheduler, sessionmaker, engine, db_path)


async def wait_for(predicate: Callable[[], bool], env: OrderEnv, *, rounds: int = 200) -> None:
    """Let the loop and the workers run until ``predicate()`` holds (no virtual time passes)."""
    for _ in range(rounds):
        if predicate():
            return
        await env.scheduler.settle()
        await asyncio.sleep(0.001)
    raise AssertionError("the condition never held")


def _exists(path: Path) -> bool:
    return path.exists()


def later(seconds: float) -> timedelta:
    return timedelta(seconds=seconds)


async def crash_order_manager(env: OrderEnv) -> None:
    """Drop the order manager as a crash would: no clean shutdown, no waiting for sends, no
    cancels. The database file stays; build a new environment on it to "restart"."""
    om = env.om
    om.resolver.stop()
    om.reconciler.stop()
    om.keeper.stop()
    for task in list(om._tasks):
        task.cancel()
    for task in list(om._send_tasks):
        task.cancel()
    for worker in om.workers().values():
        await worker.stop()
    om._started = False
    om._stopping = True
    for adapter in env.adapters.values():
        adapter.on_order = adapter.on_fill = None
        adapter.set_reconnect_listener(None)
    await env.engine.dispose()
