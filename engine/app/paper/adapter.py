"""The paper venue adapters: ``VenueAdapter``s whose orders never leave the process (§8.1).

One adapter per (venue, account), built by ``PaperBroker.adapter(...)``: Hyperliquid, Lighter
and Binance. Each one is a thin front for its venue's serial worker (``worker.py``): every
trading and account call becomes a job in that worker's queue, so the simulated venue sees
calls, books, prints and timers in one well-defined order.

Safety (D-104): these are the ONLY adapters that ever receive a trading permit in Phase 4,
and it must be a ``PaperPermit``. ``simulated = True`` is what lets the base class accept such a
permit at all; on any real adapter the constructor and the order gate refuse it. The base
class still runs the whole order gate (``place_order``: the permit twice, then
``validate_order``) before ``_submit_order`` is reached.

Market data never comes from here: ``connect``, ``subscribe_*``, ``unsubscribe``,
``get_candles``, ``get_funding`` and ``get_tickers`` raise ``NotSupportedError``; the market
data hub owns every venue connection. ``get_markets`` and ``get_market_meta`` read the hub.

Test hooks (``simulate_*``, test-only): a reconnect of the account stream, unclear cancel and
place answers, and Binance futures' EXPIRED outcome for a crossing post-only order.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import ClassVar

from app.core.config import Settings
from app.domain.enums import AdapterStatus, MarketType, Timeframe, VenueId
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
from app.domain.symbols import normalize_symbol, parse_symbol
from app.engine.market_data.listeners import MarketView
from app.paper.worker import (
    CancelAllJob,
    CancelJob,
    PaperVenueWorker,
    PlaceJob,
    ReadJob,
    SubscribeJob,
)
from app.venues.base import (
    MAIN_ACCOUNT,
    BookHandler,
    CandleHandler,
    FillHandler,
    NotSupportedError,
    OrderHandler,
    PaperPermit,
    StreamChannel,
    TradeHandler,
    VenueAdapter,
)
from app.venues.errors import UnknownSymbolError
from app.venues.registry import get_venue

__all__ = [
    "PaperBinanceAdapter",
    "PaperHyperliquidAdapter",
    "PaperLighterAdapter",
    "PaperVenueAdapter",
    "paper_adapter_class",
]

MSG_MARKET_DATA = "{name} paper venue: market data comes from the market data hub."
MSG_NOT_A_PAPER_PERMIT = "a paper adapter takes a PaperPermit (or no permit at all)"


class PaperVenueAdapter(VenueAdapter):
    """A paper (simulated) venue for one account. Abstract: use ``paper_adapter_class``."""

    status: ClassVar[AdapterStatus] = AdapterStatus.TRADING
    supports_amend: ClassVar[bool] = False
    simulated: ClassVar[bool] = True
    # The order manager may mark a never-seen order "absent" this long after sending it:
    # the paper venue answers every place within its latency, so 30 s is generous (§6.8).
    absent_grace_s: ClassVar[float | None] = 30.0

    def __init__(
        self,
        settings: Settings,
        account: str = MAIN_ACCOUNT,
        *,
        trading_permit: PaperPermit | None,
        worker: PaperVenueWorker,
        market: MarketView,
    ) -> None:
        # Fail closed: only a PaperPermit (or none at all, which refuses every order).
        if trading_permit is not None and not isinstance(trading_permit, PaperPermit):
            raise TypeError(MSG_NOT_A_PAPER_PERMIT)
        super().__init__(settings, account, trading_permit=trading_permit)
        if worker.venue != self.venue_id:
            raise ValueError("the worker belongs to another venue")
        self._worker = worker
        self._market = market

    @property
    def worker(self) -> PaperVenueWorker:
        return self._worker

    def _not_market_data(self) -> NotSupportedError:
        return NotSupportedError(MSG_MARKET_DATA.format(name=get_venue(self.venue_id).name))

    # --- market data: never from here ---------------------------------------------------

    async def connect(self) -> None:
        raise self._not_market_data()

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        raise self._not_market_data()

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        raise self._not_market_data()

    async def subscribe_candles(
        self, symbol: str, timeframe: Timeframe, on_candle: CandleHandler
    ) -> None:
        raise self._not_market_data()

    async def unsubscribe(
        self, symbol: str, channel: StreamChannel, *, timeframe: Timeframe | None = None
    ) -> None:
        raise self._not_market_data()

    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        raise self._not_market_data()

    async def get_funding(self, symbol: str) -> FundingRate:
        raise self._not_market_data()

    async def get_tickers(self) -> list[Ticker]:
        raise self._not_market_data()

    # --- metadata: from the hub ---------------------------------------------------------

    async def get_markets(self) -> list[MarketMeta]:
        return self._market.markets(self.venue_id)

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        """The hub's rules for ``symbol``; every hub refusal becomes ``UnknownSymbolError``
        (keeping the hub's reason), which the order gate turns into a local refusal."""
        try:
            return self._market.market_meta(self.venue_id, symbol)
        except Exception as exc:
            error = UnknownSymbolError(self.venue_id, symbol)
            error.args = (f"{error.args[0]} {exc}".strip(),)
            raise error from exc

    def to_venue_symbol(self, symbol: str) -> str:
        return normalize_symbol(symbol)  # the paper venue speaks canonical symbols

    def from_venue_symbol(self, venue_symbol: str, market_type: MarketType) -> str:
        symbol = normalize_symbol(venue_symbol)
        if parse_symbol(symbol).market_type != MarketType(market_type):
            raise UnknownSymbolError(self.venue_id, venue_symbol)
        return symbol

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        result: RateLimitBudget = await self._worker.submit(ReadJob(self.account, "budget"))
        return result

    # --- trading ------------------------------------------------------------------------

    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        # submit() queues the job before it returns (no await in between): nothing can run
        # between the gate's last permit check and the job entering the venue's queue.
        future = self._worker.submit(PlaceJob(self.account, request, meta))
        order: Order = await future
        return order

    async def _submit_amend(
        self,
        order: Order,
        *,
        price: Decimal | None,
        size: Decimal | None,
        meta: MarketMeta,
    ) -> Order:
        raise NotSupportedError(
            f"{get_venue(self.venue_id).name} paper venue: amends are not simulated."
        )

    async def cancel_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> None:
        """Returns on the acknowledgement (after the one-way latency); the cancel takes
        effect after the venue's cancel delay. ``OrderNotOpen`` for an order that is not open
        (unknown, filled, cancelled, rejected); ``VenueRateLimited`` over the venue's limit."""
        if client_id is None and venue_order_id is None:
            raise ValueError("cancel_order needs client_id or venue_order_id")
        job = CancelJob(self.account, normalize_symbol(symbol), client_id, venue_order_id)
        await self._worker.submit(job)

    async def cancel_all(self, symbol: str | None = None) -> int:
        """Cancel every open or accepted order of the account (of ``symbol``): the number of
        cancels accepted (0 for none, never an error for an empty set)."""
        target = normalize_symbol(symbol) if symbol is not None else None
        count: int = await self._worker.submit(CancelAllJob(self.account, target))
        return count

    # --- account ------------------------------------------------------------------------

    async def get_balances(self) -> list[Balance]:
        result: list[Balance] = await self._worker.submit(ReadJob(self.account, "balances"))
        return result

    async def get_positions(self) -> list[Position]:
        result: list[Position] = await self._worker.submit(ReadJob(self.account, "positions"))
        return result

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        target = normalize_symbol(symbol) if symbol is not None else None
        result: list[Order] = await self._worker.submit(
            ReadJob(self.account, "open_orders", symbol=target)
        )
        return result

    async def get_fills(
        self, symbol: str | None = None, since: datetime | None = None
    ) -> list[Fill]:
        target = normalize_symbol(symbol) if symbol is not None else None
        result: list[Fill] = await self._worker.submit(
            ReadJob(self.account, "fills", symbol=target, since=since)
        )
        return result

    async def get_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> Order | None:
        """Any order of the account ever stored (closed ones included); None when unknown."""
        if client_id is None and venue_order_id is None:
            raise ValueError("get_order needs client_id or venue_order_id")
        job = ReadJob(
            self.account,
            "order",
            symbol=normalize_symbol(symbol),
            client_id=client_id,
            venue_order_id=venue_order_id,
        )
        result: Order | None = await self._worker.submit(job)
        return result

    async def subscribe_account(self, on_order: OrderHandler, on_fill: FillHandler) -> None:
        """One handler pair per account (calling again replaces it). Events produced before
        the first subscription were buffered and are delivered now, in order."""
        await self._worker.submit(SubscribeJob(self.account, on_order, on_fill))

    async def unsubscribe_account(self) -> None:
        await self._worker.submit(SubscribeJob(self.account, None, None))

    # --- test hooks (test-only) ---------------------------------------------------------

    def simulate_reconnect(self) -> None:
        """TEST ONLY: as if the account stream had reconnected (the order manager reconciles)."""
        self.account_reconnected()

    def simulate_cancel_unknown(self, count: int = 1) -> None:
        """TEST ONLY: the next ``count`` cancel calls raise CancelOutcomeUnknown and change
        nothing."""
        self._worker.cancel_unknown_left += count

    def simulate_place_unknown(self, count: int = 1) -> None:
        """TEST ONLY: the next ``count`` placements are accepted, but the call answers
        ``state=pending`` at once (an unclear answer); the order still activates later."""
        self._worker.place_unknown_left += count


class PaperHyperliquidAdapter(PaperVenueAdapter):
    venue_id: ClassVar[VenueId] = VenueId.HYPERLIQUID


class PaperLighterAdapter(PaperVenueAdapter):
    venue_id: ClassVar[VenueId] = VenueId.LIGHTER


class PaperBinanceAdapter(PaperVenueAdapter):
    venue_id: ClassVar[VenueId] = VenueId.BINANCE

    def simulate_post_only_expired(self, count: int = 1) -> None:
        """TEST ONLY: the next ``count`` crossing post-only orders on a Binance FUTURES market
        end ``cancelled`` with ``EXPIRED`` instead of the usual -5022 rejection (a GTX order can
        end either way). A spot crossing (``LIMIT_MAKER``) is always rejected with -2010 and does
        not use one up."""
        self._worker.add_post_only_expired(count)


_CLASSES: dict[VenueId, type[PaperVenueAdapter]] = {
    VenueId.HYPERLIQUID: PaperHyperliquidAdapter,
    VenueId.LIGHTER: PaperLighterAdapter,
    VenueId.BINANCE: PaperBinanceAdapter,
}


def paper_adapter_class(venue: VenueId) -> type[PaperVenueAdapter]:
    """The paper adapter class of ``venue``; ValueError for a venue without a paper venue."""
    try:
        return _CLASSES[VenueId(venue)]
    except (KeyError, ValueError):
        raise ValueError(f"{venue} has no paper venue in this version") from None
