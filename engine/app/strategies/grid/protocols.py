"""What the grid runner needs from the rest of the engine (Phase 4 contract §9.1).

The control layer implements these (``app/engine/``); the runner's tests use small fakes
(``tests/runner_fakes.py``). Keeping them as protocols means the runner never imports the
control layer, so the two can be built and tested apart.

``AlertSink`` (where alerts go) lives in ``app.orders.types`` and is shared by every component.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from app.domain.enums import MarketType, VenueId

__all__ = ["AccountFees", "EngineGate", "PaperAccounts"]


class EngineGate(Protocol):
    """The engine's global switches, read synchronously at the instant a runner changes mode.

    A runner enters ``ACTIVE`` or ``STOP_EXIT`` only when all three say so at that instant
    (D-133): a kill that lands while an arm is finishing therefore wins."""

    def is_armed(self) -> bool: ...

    def kill_running(self) -> bool: ...

    def lease_held(self) -> bool: ...


class AccountFees(Protocol):
    """The account's fee and order-cap facts, as the grid preview uses them."""

    def maker_fee(self, venue: VenueId, market_type: MarketType) -> Decimal | None:
        """The maker fee as a fraction (0.00015 = 1.5 bps); None when unknown (never in PAPER
        mode: the paper fee is the account's fee there, D-108)."""
        ...

    def venue_order_cap(self, venue: VenueId) -> int | None:
        """The per-market open-order cap the editor preview uses (Lighter by tier, else None)."""
        ...

    def park_far_exits_default_bps(self) -> Decimal:
        """The engine-wide park-far-exits setting (0 = off, D-115); a grid's own value wins."""
        ...


class PaperAccounts(Protocol):
    """Read-only balances of the paper accounts (the arm check's collateral test)."""

    def available(self, venue: VenueId, account: str, asset: str) -> Decimal | None:
        """``asset``'s available balance (total minus what open orders reserve); None when the
        account or the asset is unknown."""
        ...
