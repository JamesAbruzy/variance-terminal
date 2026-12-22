"""Order lifecycle as an explicit transition table.

    pending          -> resting | partially_filled | filled | cancelled | rejected
    resting          -> partially_filled | filled | cancelled
    partially_filled -> partially_filled | filled | cancelled
                        (the self-transition is another partial fill)
    filled, cancelled, rejected -> nothing (terminal)

Where ``ensure_transition`` applies (Phase 4 order manager): it guards the updates the engine
makes itself, from its own actions (place, cancel, amend) and from the own-order stream
(``subscribe_account``), so an impossible jump there (say ``filled -> resting``) is caught
loudly instead of corrupting state.

Where it does NOT apply: reconciliation. There the venue is the truth (spec: "the venue's open
orders/positions are the truth; local state is corrected to match"), so reconciliation
REPLACES the local record with the venue's version without calling ``ensure_transition``, and
logs and surfaces every disagreement as a mismatch (D-031), including a terminal-to-open
correction (local ``cancelled`` or ``filled``, but the venue shows the order resting).
Refusing that correction would leave a live order unmanaged.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from app.domain.enums import OrderState

ALLOWED_TRANSITIONS: Mapping[OrderState, frozenset[OrderState]] = MappingProxyType(
    {
        OrderState.PENDING: frozenset(
            {
                OrderState.RESTING,
                OrderState.PARTIALLY_FILLED,
                OrderState.FILLED,
                OrderState.CANCELLED,
                OrderState.REJECTED,
            }
        ),
        OrderState.RESTING: frozenset(
            {OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELLED}
        ),
        OrderState.PARTIALLY_FILLED: frozenset(
            {OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELLED}
        ),
        OrderState.FILLED: frozenset(),
        OrderState.CANCELLED: frozenset(),
        OrderState.REJECTED: frozenset(),
    }
)

TERMINAL_STATES: frozenset[OrderState] = frozenset(
    {OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED}
)


class InvalidOrderTransition(ValueError):
    """Raised when code tries to move an order to a state it cannot reach."""


def can_transition(current: OrderState, new: OrderState) -> bool:
    return OrderState(new) in ALLOWED_TRANSITIONS[OrderState(current)]


def ensure_transition(current: OrderState, new: OrderState) -> None:
    if not can_transition(current, new):
        raise InvalidOrderTransition(f"{OrderState(current)} -> {OrderState(new)}")
