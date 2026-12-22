"""Which venues' funding-rate units are confirmed, and the one gate strategy code must use.

``FundingRate.rate`` is a signed fraction per ``interval_hours`` on every venue (D-040). The
adapters convert each venue's own unit into that, but for some venues the unit is only
INFERRED (Lighter looks like percent per hour; Hyperliquid's per-hour reading comes from a docs
example). A wrong guess is a 100x error that funding-rate arbitrage would happily trade.

So (DECISIONS D-059):
- ``FUNDING_UNIT_CONFIRMED`` says, per venue, whether the unit is confirmed (on testnet or in
  writing by the venue). Flipping a venue to True is a one-line change here plus a decision
  entry.
- Every ``FundingRate`` carries ``unit_confirmed``, and the model refuses a value that
  disagrees with this table, so an adapter cannot "confirm" its own guess.
- Display code may show any rate (the UI labels unconfirmed ones ``unverified``).
- Strategy code (funding arbitrage in Phase 7, signals in Phase 9) reads a rate ONLY through
  ``require_confirmed_funding``, which refuses unconfirmed venues.

This module must not import ``app.domain.models`` at runtime: the models import this table.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING

from app.domain.enums import VenueId

if TYPE_CHECKING:  # only for the type hint; a runtime import would be circular
    from app.domain.models import FundingRate

# Read-only, every venue listed (a missing venue would be a KeyError, i.e. fail closed).
FUNDING_UNIT_CONFIRMED: Mapping[VenueId, bool] = MappingProxyType(
    {
        VenueId.HYPERLIQUID: False,  # per-hour reading inferred from a docs example (D-059)
        VenueId.LIGHTER: False,  # percent per hour, inferred from observed values (D-040)
        VenueId.VARIATIONAL: False,  # period unknown, possibly annualised (D-040)
        VenueId.RISEX: False,  # checked with its Phase 6 adapter
        VenueId.BINANCE: True,  # lastFundingRate is a documented fraction per interval
        VenueId.OKX: False,  # checked with its Phase 6 adapter
        VenueId.BYBIT: False,  # checked with its Phase 6 adapter
    }
)


class FundingUnitUnverified(ValueError):
    """A strategy asked for a funding rate whose unit is not confirmed (display-only)."""


def funding_unit_confirmed(venue: VenueId) -> bool:
    """What adapters pass as ``FundingRate.unit_confirmed`` for ``venue``."""
    return FUNDING_UNIT_CONFIRMED[VenueId(venue)]


def require_confirmed_funding(rate: FundingRate) -> Decimal:
    """``rate.rate`` for strategy code, or ``FundingUnitUnverified`` when it is display-only.

    Checks the table too, not only the flag: a model built with ``model_construct`` (which
    skips the validators) cannot sneak an unconfirmed venue through. Fails closed.
    """
    if rate.unit_confirmed is not True or not funding_unit_confirmed(rate.venue):
        raise FundingUnitUnverified(
            f"{VenueId(rate.venue).value} funding is display-only: its unit is not confirmed "
            "yet (DECISIONS D-040, D-059)"
        )
    return rate.rate
