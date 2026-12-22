"""Every trading and account method of a read-only (market data only) adapter.

Phase 2 adapters only read public market data. They get their trading and account methods
from this mixin, which refuses them all with ``NotImplementedError``. List it BEFORE
``VenueAdapter`` so its methods win over the abstract ones:

    class HyperliquidAdapter(ReadOnlyTradingMixin, VenueAdapter): ...

It deliberately does NOT define ``place_order`` / ``amend_order``: those stay the base class's
gated methods (the Phase 1 MRO check refuses any class that supplies them), which refuse every
order before anything else runs because the factory gives no trading permit. The mixin
implements the ``_submit_*`` hooks behind them instead, named after the public method.
``get_rate_limit_budget`` is not here: each adapter reports its own REST budget.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import NoReturn

from app.domain.enums import VenueId
from app.domain.models import Balance, Fill, MarketMeta, Order, OrderRequest, Position
from app.venues.registry import get_venue


def read_only_error(venue_id: VenueId, method: str) -> NotImplementedError:
    spec = get_venue(venue_id)
    when = (
        f"trading arrives in Phase {spec.trading_phase}"
        if spec.trading_phase is not None
        else "the venue has no public trading API"
    )
    return NotImplementedError(
        f"{spec.name}: {method} is not implemented yet (read-only market data adapter; {when})."
    )


class ReadOnlyTradingMixin:
    venue_id: VenueId  # supplied by the adapter class

    def _read_only(self, method: str) -> NoReturn:
        raise read_only_error(self.venue_id, method)

    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        self._read_only("place_order")  # named after the public method

    async def _submit_amend(
        self,
        order: Order,
        *,
        price: Decimal | None,
        size: Decimal | None,
        meta: MarketMeta,
    ) -> Order:
        self._read_only("amend_order")  # named after the public method

    async def cancel_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> None:
        self._read_only("cancel_order")

    async def cancel_all(self, symbol: str | None = None) -> int:
        self._read_only("cancel_all")

    async def get_balances(self) -> list[Balance]:
        self._read_only("get_balances")

    async def get_positions(self) -> list[Position]:
        self._read_only("get_positions")

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        self._read_only("get_open_orders")

    async def get_fills(
        self, symbol: str | None = None, since: datetime | None = None
    ) -> list[Fill]:
        self._read_only("get_fills")

    async def get_order(
        self, symbol: str, *, client_id: str | None = None, venue_order_id: str | None = None
    ) -> Order | None:
        self._read_only("get_order")

    async def subscribe_account(self, on_order: object, on_fill: object) -> None:
        self._read_only("subscribe_account")

    async def unsubscribe_account(self) -> None:
        self._read_only("unsubscribe_account")
