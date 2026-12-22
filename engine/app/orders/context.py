"""The order context: "this code runs inside one order-manager call to an adapter" (D-104).

The order manager sets it around exactly one ``adapter.place_order`` / ``amend_order`` call,
with a call id it keeps in its set of active calls. The paper trading permit refuses unless
the context is set AND its call id is still active, so a stray timer or background task that
happened to copy the context cannot send an order: scheduler callbacks and worker tasks run
in a fresh context (``app.core.scheduler``), and a finished call is no longer active.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from app.orders.types import OrderOwner

__all__ = ["CURRENT_ORDER_CONTEXT", "OrderContext", "order_context"]


@dataclass(frozen=True)
class OrderContext:
    owner: OrderOwner
    call_id: int  # the order manager's id for this one adapter call


CURRENT_ORDER_CONTEXT: ContextVar[OrderContext | None] = ContextVar(
    "CURRENT_ORDER_CONTEXT", default=None
)


@contextmanager
def order_context(owner: OrderOwner, call_id: int) -> Iterator[None]:
    """Set the order context for the ``with`` block, and reset it afterwards (with the token,
    so nesting and exceptions restore the previous value exactly).

    A task created inside the block (``asyncio.create_task``) copies the context, which is how
    the adapter call it runs still sees it after the block has ended.
    """
    token = CURRENT_ORDER_CONTEXT.set(OrderContext(owner=owner, call_id=call_id))
    try:
        yield
    finally:
        CURRENT_ORDER_CONTEXT.reset(token)
