"""Placeholder adapters: one per venue, no network access at all.

Every venue method raises ``NotImplementedError`` with a message that says when the real
implementation arrives. Only ``health()`` (reports "not connected") and ``close()`` (does
nothing) work, because the heartbeat and shutdown paths call them on every adapter.

A venue with no public trading API (registry ``trading_phase`` None: Variational) raises
``NotSupportedError`` for its trading and account methods instead, because they will never
arrive; its market-data methods still say when market data arrives.

``place_order`` / ``amend_order`` are the base class's gated methods. The adapter factory
(``app.venues.factory.build_adapters``) passes no trading permit (there is no arm switch before
Phase 4), so on a venue with a trading API ``place_order`` is refused with
``OrderRejectedLocally`` before anything else runs.

Since Phase 2 the stubs serve the venues whose adapter does not exist yet (Variational, RISEx,
OKX, Bybit until Phase 6). A stub accepts the ``transport`` keyword like every adapter and
ignores it.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import NoReturn

from app.domain.enums import MarketType, Timeframe, VenueId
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
from app.venues.base import (
    BookHandler,
    CandleHandler,
    FillHandler,
    OrderHandler,
    StreamChannel,
    TradeHandler,
    VenueAdapter,
    no_trading_api_error,
)
from app.venues.registry import get_venue

# Methods that need a trading API (orders and the account's own data). On a venue without
# one they are "not supported", not "not implemented yet".
TRADING_METHODS = frozenset(
    {
        "place_order",
        "cancel_order",
        "cancel_all",
        "amend_order",
        "get_balances",
        "get_positions",
        "get_open_orders",
        "get_fills",
        "get_order",
        "subscribe_account",
        "unsubscribe_account",
    }
)


def not_implemented_error(venue_id: VenueId, method: str) -> NotImplementedError:
    """The stub's error for ``method``: "not implemented yet" with the phases it arrives in,
    or ``NotSupportedError`` for a trading method of a venue without a trading API."""
    spec = get_venue(venue_id)
    if not spec.has_trading_api:
        if method in TRADING_METHODS:
            return no_trading_api_error(venue_id, method)
        trading = "no public trading API"
    else:
        trading = f"trading in Phase {spec.trading_phase}"
    return NotImplementedError(
        f"{spec.name}: {method} is not implemented yet (market data arrives in "
        f"Phase {spec.market_data_phase}, {trading})."
    )


class StubAdapter(VenueAdapter):
    """Shared behaviour of all stubs; subclasses only set ``venue_id``."""

    def _not_implemented(self, method: str) -> NoReturn:
        raise not_implemented_error(self.venue_id, method)

    async def connect(self) -> None:
        self._not_implemented("connect")

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        self._not_implemented("subscribe_book")

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        self._not_implemented("subscribe_trades")

    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        self._not_implemented("subscribe_candles")

    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        self._not_implemented("unsubscribe")

    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        self._not_implemented("get_candles")

    async def get_funding(self, symbol: str) -> FundingRate:
        self._not_implemented("get_funding")

    async def get_tickers(self) -> list[Ticker]:
        self._not_implemented("get_tickers")

    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        self._not_implemented("place_order")  # named after the public method

    async def cancel_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> None:
        self._not_implemented("cancel_order")

    async def cancel_all(self, symbol: str | None = None) -> int:
        self._not_implemented("cancel_all")

    async def _submit_amend(
        self,
        order: Order,
        *,
        price: Decimal | None,
        size: Decimal | None,
        meta: MarketMeta,
    ) -> Order:
        self._not_implemented("amend_order")  # named after the public method

    async def get_balances(self) -> list[Balance]:
        self._not_implemented("get_balances")

    async def get_positions(self) -> list[Position]:
        self._not_implemented("get_positions")

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        self._not_implemented("get_open_orders")

    async def get_fills(
        self, symbol: str | None = None, since: datetime | None = None
    ) -> list[Fill]:
        self._not_implemented("get_fills")

    async def get_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> Order | None:
        self._not_implemented("get_order")

    async def subscribe_account(self, on_order: OrderHandler, on_fill: FillHandler) -> None:
        self._not_implemented("subscribe_account")

    async def unsubscribe_account(self) -> None:
        self._not_implemented("unsubscribe_account")

    async def get_markets(self) -> list[MarketMeta]:
        self._not_implemented("get_markets")

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        self._not_implemented("get_market_meta")

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        self._not_implemented("get_rate_limit_budget")

    def to_venue_symbol(self, symbol: str) -> str:
        self._not_implemented("to_venue_symbol")

    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        self._not_implemented("from_venue_symbol")


class HyperliquidStub(StubAdapter):
    venue_id = VenueId.HYPERLIQUID


class LighterStub(StubAdapter):
    venue_id = VenueId.LIGHTER


class VariationalStub(StubAdapter):
    venue_id = VenueId.VARIATIONAL


class RisexStub(StubAdapter):
    venue_id = VenueId.RISEX


class BinanceStub(StubAdapter):
    venue_id = VenueId.BINANCE


class OkxStub(StubAdapter):
    venue_id = VenueId.OKX


class BybitStub(StubAdapter):
    venue_id = VenueId.BYBIT


STUB_CLASSES: dict[VenueId, type[StubAdapter]] = {
    cls.venue_id: cls
    for cls in (
        HyperliquidStub,
        LighterStub,
        VariationalStub,
        RisexStub,
        BinanceStub,
        OkxStub,
        BybitStub,
    )
}
