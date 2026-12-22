"""Venue limits that depend on the owner's account, not on the market (Phase 3 contract §2.4).

Today these come from Lighter's account tier (``LIGHTER_ACCOUNT_TIER``, D-078):

- the open-order cap per market. The grid preview caps "can rest now" at it and warns when a
  grid's max open orders is unset or higher;
- the maker fee. The grid preview checks that a take-profit covers it on the buy and on the
  sell, and refuses to save a grid whose every cycle would lose money.

Other venues' caps and fees need the account's API keys (Phases 5-6, D-060); until then they
are None, which the preview shows as "not known", never as zero.

Phase 4 (contract §10.14, D-108): in PAPER mode the account's fee IS the paper fee
(``app.paper.fees.paper_fee``: the venue's base tier, Lighter by tier, ``PAPER_FEES``
overrides), so the grid Save check and the arm check test every take-profit against exactly
what a paper fill will be charged. In LIVE mode nothing changes: Lighter by tier, every other
venue unknown (None) until Phase 5 reads the account's fee with its keys.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType

from app.core.config import LighterAccountTier, Settings
from app.domain.enums import MarketType, TradingMode, VenueId
from app.paper.config import PAPER_VENUES
from app.paper.fees import FeeRate, paper_fee, parse_paper_fees

__all__ = [
    "LIGHTER_MAKER_FEE",
    "LIGHTER_MAX_OPEN_ORDERS_PER_MARKET",
    "LIGHTER_TAKER_FEE",
    "account_fees",
    "account_tier",
    "maker_fee",
    "max_open_orders_per_market",
]

# Lighter's active orders per market (docs/venues/lighter.md, "Rate limits", open-order caps).
# Read-only.
LIGHTER_MAX_OPEN_ORDERS_PER_MARKET: Mapping[LighterAccountTier, int] = MappingProxyType(
    {LighterAccountTier.STANDARD: 30, LighterAccountTier.PREMIUM: 1000}
)

# Lighter's maker fee by account tier, as a fraction of the order value (docs/venues/lighter.md,
# "Fees"; checked against docs.lighter.xyz/trading/trading-fees on 2026-10-11): Standard 0 %;
# Premium 0.0040 % with no LIT staked, down to 0.0028 % with 500k staked. Premium uses the
# undiscounted 0.0040 % (0.4 bps), so the take-profit check never counts on a staking discount
# the account may not have. The per-market maker_fee Lighter publishes is not used: it reads 0
# for every tier. Read-only.
LIGHTER_MAKER_FEE: Mapping[LighterAccountTier, Decimal] = MappingProxyType(
    {LighterAccountTier.STANDARD: Decimal("0"), LighterAccountTier.PREMIUM: Decimal("0.00004")}
)


# Lighter's taker fee by tier (same source): Standard 0, Premium 0.028 % undiscounted. Only the
# LIVE-mode ``account_fees`` uses it (PAPER mode takes the paper fee table). Read-only.
LIGHTER_TAKER_FEE: Mapping[LighterAccountTier, Decimal] = MappingProxyType(
    {LighterAccountTier.STANDARD: Decimal("0"), LighterAccountTier.PREMIUM: Decimal("0.00028")}
)


def account_tier(settings: Settings, venue: VenueId) -> LighterAccountTier | None:
    """The configured account tier of ``venue``: Lighter's setting, None for the others."""
    if VenueId(venue) == VenueId.LIGHTER:
        return settings.lighter_account_tier
    return None


def max_open_orders_per_market(settings: Settings, venue: VenueId) -> int | None:
    """How many orders may be open at once on one market of ``venue`` for this account.

    Lighter: from the tier (30 on Standard, 1,000 on Premium). Every other venue: None (venue
    caps arrive with trading, Phases 5-6)."""
    tier = account_tier(settings, venue)
    if tier is None:
        return None
    return LIGHTER_MAX_OPEN_ORDERS_PER_MARKET[tier]


def account_fees(settings: Settings, venue: VenueId, market_type: MarketType) -> FeeRate | None:
    """The maker and taker fee this account pays on ``venue`` for ``market_type`` (fractions).

    PAPER mode: the paper fee (``paper_fee``: the base tier, Lighter by tier, a ``PAPER_FEES``
    override when there is one); None for a venue without a paper venue. LIVE mode: Lighter by
    tier (maker 0 / 0.00004, taker 0 / 0.00028); every other venue None. Their public metadata
    has no account fee, and a fee page's base tier would be wrong for many accounts (D-060);
    the real rate arrives with API keys (Phase 5). None is never zero."""
    venue = VenueId(venue)
    market_type = MarketType(market_type)
    if settings.trading_mode == TradingMode.PAPER:
        if venue not in PAPER_VENUES:
            return None
        # PAPER_FEES was validated when the settings were read, so this cannot fail here.
        overrides = parse_paper_fees(settings.paper_fees)
        return paper_fee(
            venue,
            market_type,
            lighter_tier=settings.lighter_account_tier,
            overrides=overrides,
        )
    tier = account_tier(settings, venue)
    if tier is None:
        return None
    return FeeRate(maker=LIGHTER_MAKER_FEE[tier], taker=LIGHTER_TAKER_FEE[tier])


def maker_fee(
    settings: Settings, venue: VenueId, market_type: MarketType = MarketType.PERP
) -> Decimal | None:
    """The maker fee this account pays on ``venue`` for ``market_type``, as a fraction
    (0.00004 = 0.4 bps), from ``account_fees``. None is never zero: the grid preview warns that
    it cannot check the take-profit against the fee."""
    fees = account_fees(settings, venue, market_type)
    return None if fees is None else fees.maker
