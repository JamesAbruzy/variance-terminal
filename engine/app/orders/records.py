"""The order manager's records: ``ManagedOrder`` and ``FillRecord`` (Phase 4 contract §6.1).

Records are frozen: a change makes a NEW record (``dataclasses.replace``), so a listener or a
runner holding an old one can never see it change under its feet. Every record lives in the
``orders`` / ``fills`` tables and, while it matters, in memory: every live order plus the last
500 closed ones per (venue, account). Only the account's worker (``app.orders.worker``) makes
new versions (one writer per record, D-129).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.db.models import FillRow, OrderRow
from app.domain.enums import (
    Liquidity,
    OrderState,
    OrderType,
    Side,
    TimeInForce,
    TradingMode,
    VenueId,
)
from app.domain.models import Order
from app.domain.order_state import TERMINAL_STATES
from app.orders.types import CancelReason, OrderOwner, OrderPurpose

__all__ = [
    "LIVE_STATES",
    "FillRecord",
    "ManagedOrder",
    "fill_from_row",
    "fill_row_values",
    "order_from_row",
    "order_row_values",
]

LIVE_STATES: frozenset[OrderState] = frozenset(
    {OrderState.PENDING, OrderState.RESTING, OrderState.PARTIALLY_FILLED}
)


@dataclass(frozen=True)
class ManagedOrder:
    """One order as the order manager knows it.

    ``state``, ``filled_size`` and ``avg_fill_price`` come from the venue's own ``Order``
    (stream, place answer, lookup or reconciliation), never from summing fills; fills feed
    inventory and PnL (the grid runner).
    """

    row_id: int
    mode: TradingMode
    venue: VenueId
    account: str
    symbol: str
    client_id: str
    side: Side
    price: Decimal | None
    size: Decimal
    time_in_force: TimeInForce
    post_only: bool
    reduce_only: bool
    owner: OrderOwner
    state: OrderState
    filled_size: Decimal
    avg_fill_price: Decimal | None
    venue_order_id: str | None
    venue_client_id: str | None
    reject_reason: str | None
    created_at: datetime
    sent_at: datetime
    acked_at: datetime | None
    closed_at: datetime | None
    updated_at: datetime
    venue_updated_at: datetime | None  # Order.updated_at of the last venue update applied
    unknown_since: datetime | None  # set while a pending order's outcome is unknown
    # sent_at + the adapter's absent_grace_s; None = never resolved as "absent" (§6.8)
    resolve_absent_after: datetime | None
    cancel_requested_at: datetime | None  # a persisted cancel request (§6.5)
    cancel_reason: CancelReason | None
    cancel_attempts: int
    last_cancel_at: datetime | None
    amend_unconfirmed: bool
    event_seq: int  # in memory: the account's event sequence when this record last changed

    @property
    def live(self) -> bool:
        """pending, resting or partially filled: the order may be (or become) on the book."""
        return self.state in LIVE_STATES

    @property
    def remaining(self) -> Decimal:
        return self.size - self.filled_size

    @property
    def cancel_wanted(self) -> bool:
        """A cancel was requested and the order is not terminal yet (the order manager keeps
        sending it). Runners read "already requested" here, never from their own memory."""
        return self.live and self.cancel_requested_at is not None

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def replace(self, **changes: Any) -> ManagedOrder:
        """A new record with ``changes`` (records are never mutated)."""
        return dataclasses.replace(self, **changes)

    def as_order(self) -> Order:
        """This record as the shared ``Order`` model (for ``amend_order``, which takes one)."""
        return Order(
            client_id=self.client_id,
            venue=self.venue,
            account=self.account,
            symbol=self.symbol,
            side=self.side,
            order_type=OrderType.LIMIT,
            time_in_force=self.time_in_force,
            price=self.price,
            size=self.size,
            filled_size=self.filled_size,
            avg_fill_price=self.avg_fill_price,
            state=self.state,
            post_only=self.post_only,
            reduce_only=self.reduce_only,
            venue_order_id=self.venue_order_id,
            venue_client_id=self.venue_client_id,
            reject_reason=self.reject_reason,
            created_at=self.created_at,
            updated_at=self.venue_updated_at or self.updated_at,
        )


@dataclass(frozen=True)
class FillRecord:
    """One fill of an account. ``owner`` is None until the fill is attributed to one of our
    orders (§6.7); an owner-less fill older than 30 s is reported as ``foreign_fill``."""

    row_id: int
    mode: TradingMode
    venue: VenueId
    account: str
    symbol: str
    fill_id: str
    order_row_id: int | None
    client_id: str | None
    venue_order_id: str | None
    side: Side
    price: Decimal
    size: Decimal
    fee: Decimal
    fee_asset: str
    liquidity: Liquidity
    ts: datetime  # venue time
    received_at: datetime
    owner: OrderOwner | None
    attributed_at: datetime | None

    def replace(self, **changes: Any) -> FillRecord:
        return dataclasses.replace(self, **changes)


# --------------------------------------------------------------------------- rows


def _owner_from_columns(
    grid_id: int | None, purpose: str | None, ladder_epoch: int | None, rung_index: int | None
) -> OrderOwner | None:
    if purpose is None:
        return None
    return OrderOwner(
        grid_id=grid_id,
        purpose=OrderPurpose(purpose),
        ladder_epoch=ladder_epoch,
        rung_index=rung_index,
    )


def order_from_row(row: OrderRow, *, event_seq: int = 0) -> ManagedOrder:
    owner = _owner_from_columns(row.grid_id, row.purpose, row.ladder_epoch, row.rung_index)
    if owner is None:  # purpose is NOT NULL; a row without it is corrupt
        raise ValueError(f"order row {row.id} has no purpose")
    return ManagedOrder(
        row_id=row.id,
        mode=TradingMode(row.mode),
        venue=VenueId(row.venue),
        account=row.account,
        symbol=row.symbol,
        client_id=row.client_id,
        side=Side(row.side),
        price=row.price,
        size=row.size,
        time_in_force=TimeInForce(row.time_in_force),
        post_only=bool(row.post_only),
        reduce_only=bool(row.reduce_only),
        owner=owner,
        state=OrderState(row.state),
        filled_size=row.filled_size,
        avg_fill_price=row.avg_fill_price,
        venue_order_id=row.venue_order_id,
        venue_client_id=row.venue_client_id,
        reject_reason=row.reject_reason,
        created_at=row.created_at,
        sent_at=row.sent_at,
        acked_at=row.acked_at,
        closed_at=row.closed_at,
        updated_at=row.updated_at,
        venue_updated_at=row.venue_updated_at,
        unknown_since=row.unknown_since,
        resolve_absent_after=row.resolve_absent_after,
        cancel_requested_at=row.cancel_requested_at,
        cancel_reason=CancelReason(row.cancel_reason) if row.cancel_reason else None,
        cancel_attempts=int(row.cancel_attempts or 0),
        last_cancel_at=row.last_cancel_at,
        amend_unconfirmed=bool(row.amend_unconfirmed),
        event_seq=event_seq,
    )


def order_row_values(order: ManagedOrder) -> dict[str, Any]:
    """Every column of ``orders`` (except ``id``) for ``order``."""
    return {
        "mode": order.mode.value,
        "venue": order.venue.value,
        "account": order.account,
        "symbol": order.symbol,
        "client_id": order.client_id,
        "venue_order_id": order.venue_order_id,
        "venue_client_id": order.venue_client_id,
        "side": order.side.value,
        "order_type": OrderType.LIMIT.value,
        "time_in_force": order.time_in_force.value,
        "post_only": order.post_only,
        "reduce_only": order.reduce_only,
        "price": order.price,
        "size": order.size,
        "filled_size": order.filled_size,
        "avg_fill_price": order.avg_fill_price,
        "state": order.state.value,
        "reject_reason": order.reject_reason,
        "grid_id": order.owner.grid_id,
        "purpose": order.owner.purpose.value,
        "ladder_epoch": order.owner.ladder_epoch,
        "rung_index": order.owner.rung_index,
        "created_at": order.created_at,
        "sent_at": order.sent_at,
        "acked_at": order.acked_at,
        "closed_at": order.closed_at,
        "updated_at": order.updated_at,
        "venue_updated_at": order.venue_updated_at,
        "unknown_since": order.unknown_since,
        "resolve_absent_after": order.resolve_absent_after,
        "cancel_requested_at": order.cancel_requested_at,
        "cancel_reason": order.cancel_reason.value if order.cancel_reason else None,
        "cancel_attempts": order.cancel_attempts,
        "last_cancel_at": order.last_cancel_at,
        "amend_unconfirmed": order.amend_unconfirmed,
    }


def fill_from_row(row: FillRow) -> FillRecord:
    return FillRecord(
        row_id=row.id,
        mode=TradingMode(row.mode),
        venue=VenueId(row.venue),
        account=row.account,
        symbol=row.symbol,
        fill_id=row.fill_id,
        order_row_id=row.order_row_id,
        client_id=row.client_id,
        venue_order_id=row.venue_order_id,
        side=Side(row.side),
        price=row.price,
        size=row.size,
        fee=row.fee,
        fee_asset=row.fee_asset,
        liquidity=Liquidity(row.liquidity),
        ts=row.ts,
        received_at=row.received_at,
        owner=_owner_from_columns(row.grid_id, row.purpose, row.ladder_epoch, row.rung_index),
        attributed_at=row.attributed_at,
    )


def fill_row_values(fill: FillRecord) -> dict[str, Any]:
    """Every column of ``fills`` (except ``id``) for ``fill``."""
    owner = fill.owner
    return {
        "mode": fill.mode.value,
        "venue": fill.venue.value,
        "account": fill.account,
        "symbol": fill.symbol,
        "fill_id": fill.fill_id,
        "order_row_id": fill.order_row_id,
        "client_id": fill.client_id,
        "venue_order_id": fill.venue_order_id,
        "side": fill.side.value,
        "price": fill.price,
        "size": fill.size,
        "fee": fill.fee,
        "fee_asset": fill.fee_asset,
        "liquidity": fill.liquidity.value,
        "grid_id": owner.grid_id if owner else None,
        "purpose": owner.purpose.value if owner else None,
        "ladder_epoch": owner.ladder_epoch if owner else None,
        "rung_index": owner.rung_index if owner else None,
        "ts": fill.ts,
        "received_at": fill.received_at,
        "attributed_at": fill.attributed_at,
    }
