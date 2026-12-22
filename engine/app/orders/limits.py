"""Rate-limit specifications and open-order caps per venue (Phase 4 contract §5.8, D-119).

A venue counts more than order placements: cancels, cancel-alls, account reads and single
order lookups all use its budget, and some venues share that budget with market data. Each
venue's limits are modelled as sliding windows, and each request kind has a cost (units) in
each window it uses. The order manager's rate gate (``app.orders.rate``) keeps the engine
inside its SHARE of every window; the paper venue enforces the venue's FULL limit as a
backstop (minus what market data used, for shared windows).

These are planning values from the venue docs (docs/venues/*.md, "Rate limits"); Phase 5
re-checks them against the live venues. "Half" means the other half belongs to market data
(D-064).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from app.core.config import LighterAccountTier, Settings
from app.domain.enums import VenueId
from app.orders.types import RequestKind

__all__ = [
    "MIN_RECONCILE_INTERVAL_S",
    "RateLimitSpec",
    "RateWindow",
    "VenueOrderCaps",
    "min_reconcile_interval_s",
    "rate_limit_spec",
    "venue_order_caps",
]


@dataclass(frozen=True)
class RateWindow:
    name: str  # unique within a spec
    window_s: float  # sliding window length
    engine_limit: int  # the engine's share: ENTRY and EXIT never go beyond it
    venue_limit: int  # the venue's own limit for this account: nothing goes beyond it
    shared_with_market_data: bool  # the venue counts market data in the same budget


@dataclass(frozen=True)
class RateLimitSpec:
    windows: tuple[RateWindow, ...]
    # kind -> {window name: units}; a missing kind or window costs 0.
    costs: Mapping[RequestKind, Mapping[str, int]]

    def cost(self, kind: RequestKind, window: str) -> int:
        return int(self.costs.get(RequestKind(kind), {}).get(window, 0))


def _frozen(costs: dict[RequestKind, dict[str, int]]) -> Mapping[RequestKind, Mapping[str, int]]:
    return MappingProxyType({kind: MappingProxyType(dict(c)) for kind, c in costs.items()})


_EVERY_KIND_ONE = {kind: {"requests": 1} for kind in RequestKind}

# Lighter Standard (lighter.md "Rate limits"): 60 requests a minute in total, sendTx included,
# shared with market data; single cancels are capped at 40 a minute (the inferred "Default
# 40/min", UNVERIFIED).
_LIGHTER_STANDARD = RateLimitSpec(
    windows=(
        RateWindow("requests", 60.0, 30, 60, True),
        RateWindow("single_cancels", 60.0, 40, 40, False),
    ),
    costs=_frozen(
        {
            **_EVERY_KIND_ONE,
            RequestKind.CANCEL: {"requests": 1, "single_cancels": 1},
        }
    ),
)

# Lighter Premium: sendTx counted separately (4,000 a minute), REST reads weighted (24,000).
_LIGHTER_PREMIUM = RateLimitSpec(
    windows=(
        RateWindow("send_tx", 60.0, 2000, 4000, False),
        RateWindow("single_cancels", 60.0, 40, 40, False),
        RateWindow("rest_weight", 60.0, 12000, 24000, True),
    ),
    costs=_frozen(
        {
            RequestKind.PLACE: {"send_tx": 1},
            RequestKind.CANCEL_ALL: {"send_tx": 1},
            RequestKind.CANCEL: {"single_cancels": 1},
            RequestKind.READ_OPEN_ORDERS: {"rest_weight": 100},
            RequestKind.LOOKUP: {"rest_weight": 100},
            RequestKind.READ_POSITIONS: {"rest_weight": 300},
            RequestKind.READ_BALANCES: {"rest_weight": 300},
            RequestKind.READ_FILLS: {"rest_weight": 200},
        }
    ),
)

# Hyperliquid (hyperliquid.md "Rate limits"): 1,200 weight a minute per IP, shared with market
# data. A cancel-all is emulated as openOrders (20) plus one batch cancel (1).
_HYPERLIQUID = RateLimitSpec(
    windows=(RateWindow("ip_weight", 60.0, 600, 1200, True),),
    costs=_frozen(
        {
            RequestKind.PLACE: {"ip_weight": 1},
            RequestKind.CANCEL: {"ip_weight": 1},
            RequestKind.CANCEL_ALL: {"ip_weight": 21},
            RequestKind.READ_OPEN_ORDERS: {"ip_weight": 20},
            RequestKind.READ_FILLS: {"ip_weight": 20},
            RequestKind.READ_POSITIONS: {"ip_weight": 2},
            RequestKind.READ_BALANCES: {"ip_weight": 2},
            RequestKind.LOOKUP: {"ip_weight": 2},
        }
    ),
)

# Binance (binance.md "Rate limits"): orders per 10 s (spot's 100 unfilled per 10 s, the
# stricter of the two products) and per minute; request weight per minute, shared with market
# data.
_BINANCE = RateLimitSpec(
    windows=(
        RateWindow("orders_10s", 10.0, 50, 100, False),
        RateWindow("orders_1m", 60.0, 600, 1200, False),
        RateWindow("ip_weight", 60.0, 1200, 2400, True),
    ),
    costs=_frozen(
        {
            RequestKind.PLACE: {"orders_10s": 1, "orders_1m": 1},
            RequestKind.CANCEL: {"ip_weight": 1},
            RequestKind.CANCEL_ALL: {"ip_weight": 41},
            RequestKind.READ_OPEN_ORDERS: {"ip_weight": 40},
            RequestKind.READ_POSITIONS: {"ip_weight": 5},
            RequestKind.READ_BALANCES: {"ip_weight": 5},
            RequestKind.READ_FILLS: {"ip_weight": 5},
            RequestKind.LOOKUP: {"ip_weight": 1},
        }
    ),
)


def rate_limit_spec(venue: VenueId, tier: LighterAccountTier | None) -> RateLimitSpec:
    """The rate windows and costs of ``venue`` (Lighter by ``tier``). ValueError for a venue
    that does not trade in this phase, or for Lighter without a tier."""
    venue = VenueId(venue)
    if venue == VenueId.LIGHTER:
        if tier is None:
            raise ValueError("Lighter's rate limits depend on the account tier")
        return (
            _LIGHTER_PREMIUM
            if LighterAccountTier(tier) == LighterAccountTier.PREMIUM
            else _LIGHTER_STANDARD
        )
    if venue == VenueId.HYPERLIQUID:
        return _HYPERLIQUID
    if venue == VenueId.BINANCE:
        return _BINANCE
    raise ValueError(f"{venue} has no rate-limit specification in this version")


@dataclass(frozen=True)
class VenueOrderCaps:
    per_market: int | None  # open orders on one market of the account (None = no cap known)
    per_account: int | None  # open orders on the whole account


_LIGHTER_CAPS: Mapping[LighterAccountTier, VenueOrderCaps] = MappingProxyType(
    {
        LighterAccountTier.STANDARD: VenueOrderCaps(per_market=30, per_account=250),
        LighterAccountTier.PREMIUM: VenueOrderCaps(per_market=1000, per_account=1500),
    }
)
_OTHER_CAPS: Mapping[VenueId, VenueOrderCaps] = MappingProxyType(
    {
        VenueId.HYPERLIQUID: VenueOrderCaps(per_market=None, per_account=1000),
        VenueId.BINANCE: VenueOrderCaps(per_market=200, per_account=None),
    }
)


def venue_order_caps(settings: Settings, venue: VenueId) -> VenueOrderCaps:
    """The venue's open-order caps for this account: Lighter by tier, Hyperliquid 1,000 per
    account, Binance 200 per market; no known cap elsewhere."""
    venue = VenueId(venue)
    if venue == VenueId.LIGHTER:
        return _LIGHTER_CAPS[settings.lighter_account_tier]
    return _OTHER_CAPS.get(venue, VenueOrderCaps(per_market=None, per_account=None))


# The shortest reconciliation interval per (venue, tier). Lighter Standard's 60 requests a
# minute are shared by market data, orders and reads, so it reconciles at most once a minute.
MIN_RECONCILE_INTERVAL_S: Mapping[tuple[VenueId, LighterAccountTier | None], float] = (
    MappingProxyType(
        {
            (VenueId.LIGHTER, LighterAccountTier.STANDARD): 60.0,
            (VenueId.LIGHTER, LighterAccountTier.PREMIUM): 0.0,
            **{(venue, None): 0.0 for venue in VenueId},
        }
    )
)


def min_reconcile_interval_s(venue: VenueId, tier: LighterAccountTier | None) -> float:
    """``MIN_RECONCILE_INTERVAL_S`` with 0.0 for any other combination."""
    key = (VenueId(venue), tier if VenueId(venue) == VenueId.LIGHTER else None)
    return MIN_RECONCILE_INTERVAL_S.get(key, 0.0)
