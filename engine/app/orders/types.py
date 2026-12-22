"""Shared vocabulary of the order manager (Phase 4 contract §5.7, §6.12).

Every other Phase 4 component (the paper venue, the grid runner, the risk engine, the control
layer) imports these names from here, so they are pinned and kept small:

- ``OrderPurpose``: what an order is for on its grid rung (bid, take-profit, stop exit).
- ``Priority``: who waits for the rate budget first (cancels before exits before bids).
- ``RequestKind``: every request kind a venue counts against its rate limits (D-119).
- ``CancelReason``: why a cancel was asked for (stored on the order, shown in the event log).
- ``OrderOwner`` / ``PlaceIntent``: who an order belongs to, and what a runner asks to place.
- ``AlertSink``: where alerts go (implemented by the control layer).
- ``RiskVerdict`` / ``RiskCheck``: the risk engine's interface (implemented by the control
  layer; the order manager calls it on every place).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import TYPE_CHECKING, Literal, Protocol

from app.domain.enums import Side, TimeInForce, VenueId

if TYPE_CHECKING:  # only for type hints: records.py imports this module
    from app.orders.records import ManagedOrder

__all__ = [
    "AlertSeverity",
    "AlertSink",
    "CancelReason",
    "OrderOwner",
    "OrderPurpose",
    "PlaceIntent",
    "Priority",
    "RequestKind",
    "RiskCheck",
    "RiskVerdict",
]


class OrderPurpose(StrEnum):
    BID = "bid"  # a rung's buy
    TAKE_PROFIT = "take_profit"  # the sell of what a rung holds
    STOP_EXIT = "stop_exit"  # an IOC sell of the whole grid after its stop loss fired


class Priority(IntEnum):
    """Lower value = served first by the rate gate (§6.10)."""

    # Cancels, cancel-alls, stop exits, the kill switch's reads: never wait for the engine's
    # share (they still respect the venue's own limit).
    URGENT = 0
    # Take-profits (new or unparked), unknown-outcome lookups, reconciliation reads.
    EXIT = 1
    # Bids.
    ENTRY = 2


class RequestKind(StrEnum):
    PLACE = "place"
    CANCEL = "cancel"
    CANCEL_ALL = "cancel_all"
    READ_OPEN_ORDERS = "read_open_orders"
    READ_POSITIONS = "read_positions"
    READ_BALANCES = "read_balances"
    READ_FILLS = "read_fills"
    LOOKUP = "lookup"


class CancelReason(StrEnum):
    DROP = "drop"  # the bid left the plan (range, band, cap, paused by a mismatch)
    PARK = "park"  # a far take-profit gives its slot to a bid near the market
    MOVE = "move"  # a dynamic grid moves its range
    RELOAD = "reload"  # a running grid's settings were saved
    STOPPING = "stopping"  # the grid was switched off
    STOP_LOSS = "stop_loss"
    DISARM = "disarm"
    KILL = "kill"
    DUPLICATE = "duplicate"  # a rung had two live orders
    ERROR = "error"  # the grid went to ERROR (its bids are cancelled)
    UNMANAGED = "unmanaged"
    MANUAL = "manual"


@dataclass(frozen=True)
class OrderOwner:
    """Who an order belongs to: a grid rung of one ladder epoch, and what the order is for.

    ``grid_id`` None is only possible for orders the engine did not place for a grid (none in
    Phase 4: the permit refuses them). Rungs are keyed by (ladder epoch, rung index) everywhere,
    so a bid of an old ladder can never be matched to a new ladder's rung (D-116).
    """

    grid_id: int | None
    purpose: OrderPurpose
    ladder_epoch: int | None
    rung_index: int | None


@dataclass(frozen=True)
class PlaceIntent:
    """What a runner asks the order manager to place. The client id is added by the order
    manager (from a reserved block), never by the caller."""

    venue: VenueId
    account: str
    symbol: str
    side: Side
    price: Decimal
    size: Decimal
    time_in_force: TimeInForce
    post_only: bool
    reduce_only: bool
    owner: OrderOwner
    priority: Priority


AlertSeverity = Literal["info", "warning", "error"]


class AlertSink(Protocol):
    """Where every component sends alerts (event log, and Discord when configured)."""

    def alert(
        self,
        kind: str,
        severity: AlertSeverity,
        title: str,
        detail: str,
        *,
        key: str | None = None,
        grid_id: int | None = None,
    ) -> None:
        """Must return at once and never raise (it queues)."""
        ...


@dataclass(frozen=True)
class RiskVerdict:
    ok: bool
    reasons: tuple[str, ...]
    reservation_id: int | None = None


class RiskCheck(Protocol):
    """The risk engine as the order manager sees it (§6.12, D-120).

    ``check_place`` is read-only. ``reserve`` runs the same checks AGAIN and, when they pass,
    records a reservation in the SAME synchronous call (no await in between), so concurrent
    places cannot pass a limit together. The order manager releases the reservation once the
    order's row is visible (a moment where both count is allowed; one where neither counts is
    not).
    """

    def check_place(self, intent: PlaceIntent) -> RiskVerdict: ...

    def reserve(self, intent: PlaceIntent) -> RiskVerdict: ...

    def release(self, reservation_id: int) -> None:
        """Idempotent."""
        ...

    def check_amend(
        self, order: ManagedOrder, price: Decimal | None, size: Decimal | None
    ) -> RiskVerdict: ...
