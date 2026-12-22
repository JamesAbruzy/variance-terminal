"""The paper trading permit (contract §10.3, DECISIONS D-042, D-104).

Every order an adapter sends passes the base class's gate (``app.venues.base``), which asks
the adapter's trading permit first. In Phase 4 only paper adapters get one, and it is a
``PaperPermit``: the base class refuses it on any adapter that is not simulated. The permit
itself answers, exactly in this order (the first failing rule is the reason):

1. the kill switch is running;
2. the engine is not ARMED;
3. TRADING_MODE=live (live trading arrives in Phase 5);
4. this process does not hold the trading lease;
5. the call is not inside an order-manager call (no order context);
6. that call is no longer active (a stray timer or task that copied the context);
7. the order has no grid owner;
8. the owning grid's gate refuses (switched off, wrong mode, an old ladder epoch, paused);
9. otherwise: allowed.

The order manager and the grid supervisor are built AFTER the permit (the paper adapters
need it first), so their callables are bound late through ``LateBound``. Until they are
bound the permit refuses: "Refused: the engine is still starting." Any error inside a check
refuses too (fail closed).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Generic, Literal, TypeVar

from app.domain.enums import TradingMode
from app.engine.state import ArmState, EngineState, KillState
from app.orders.context import CURRENT_ORDER_CONTEXT
from app.orders.types import OrderOwner
from app.venues.base import PaperPermit

logger = logging.getLogger(__name__)

__all__ = [
    "MSG_CALL_NOT_ACTIVE",
    "MSG_CHECK_FAILED",
    "MSG_DISARMED",
    "MSG_KILL_RUNNING",
    "MSG_LIVE_MODE",
    "MSG_NOT_GRID_ORDER",
    "MSG_NO_LEASE",
    "MSG_OUTSIDE_ORDER_MANAGER",
    "MSG_STARTING",
    "GridGate",
    "LateBound",
    "PermitNotReady",
    "make_paper_permit",
]

MSG_KILL_RUNNING = "The kill switch is running: orders are refused."
MSG_DISARMED = "Engine is DISARMED: orders are refused until you arm it."
MSG_LIVE_MODE = "TRADING_MODE=live: live trading arrives in Phase 5 (paper only in this version)."
MSG_NO_LEASE = "This engine does not hold the trading lease."
MSG_OUTSIDE_ORDER_MANAGER = "Refused: orders must be placed through the order manager."
MSG_CALL_NOT_ACTIVE = "Refused: this order's call is no longer active."
MSG_NOT_GRID_ORDER = "Refused: only grid orders exist in this version."
MSG_STARTING = "Refused: the engine is still starting."
MSG_CHECK_FAILED = "Refused: the trading permit could not be checked."

GridGate = Callable[[OrderOwner], str | None]

_T = TypeVar("_T")


class PermitNotReady(Exception):
    """A late-bound callable was called before it was bound."""


class LateBound(Generic[_T]):
    """A callable that forwards to a target set later with ``bind``. Before that, calling it
    raises ``PermitNotReady`` (the permit then refuses: the engine is still starting)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._target: Callable[..., _T] | None = None

    def bind(self, target: Callable[..., _T]) -> None:
        self._target = target

    @property
    def bound(self) -> bool:
        return self._target is not None

    def __call__(self, *args: object) -> _T:
        target = self._target
        if target is None:
            raise PermitNotReady(self.name)
        return target(*args)


def make_paper_permit(
    state: EngineState,
    *,
    lease_held: Callable[[], bool],
    active_call: Callable[[int], bool],
    grid_gate: GridGate,
) -> PaperPermit:
    """The engine's ``PaperPermit``. ``lease_held``, ``active_call`` and ``grid_gate`` may be
    ``LateBound`` (bound once the order manager and the supervisor exist)."""

    def check() -> Literal[True] | str:
        try:
            if state.kill_state == KillState.RUNNING:
                return MSG_KILL_RUNNING
            # Both flags: ``armed`` is True exactly when arm_state is ARMED; requiring both
            # means a half-applied state change can never read as armed.
            if not (state.armed and state.arm_state == ArmState.ARMED):
                return MSG_DISARMED
            if state.trading_mode == TradingMode.LIVE:
                return MSG_LIVE_MODE
            if lease_held() is not True or not state.lease_held:
                return MSG_NO_LEASE
            context = CURRENT_ORDER_CONTEXT.get()
            if context is None:
                return MSG_OUTSIDE_ORDER_MANAGER
            if active_call(context.call_id) is not True:
                return MSG_CALL_NOT_ACTIVE
            owner = context.owner
            if owner.grid_id is None:
                return MSG_NOT_GRID_ORDER
            reason = grid_gate(owner)
            if reason is not None:
                return str(reason) or MSG_CHECK_FAILED
            return True
        except PermitNotReady:
            return MSG_STARTING
        except Exception:
            logger.exception("The trading permit check raised: the order is refused")
            return MSG_CHECK_FAILED

    return PaperPermit(check)
