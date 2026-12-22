"""Cross-venue asset identity: when do two venues' markets trade the SAME underlying?

The canonical symbols (D-027, D-055) name a market by the VENUE'S base ticker. A shared
ticker is not proof of a shared asset. Observed on 2026-10-10 (recorded fixtures and the live
public endpoints):

- Lighter's PRL perp (market 4097) traded near 1.40, Binance's PRLUSDT (an "Alpha" listing)
  near 0.112: about 12.5x apart, two unrelated tokens that are both ``PRL-PERP``.
- Lighter's BB perp traded near 8.8, Binance's BBUSDT near 0.0094 (about 930x).

A cross-venue strategy that paired markets on the base ticker would read a 1000 % "spread"
and buy one coin against a different one: not a hedge, a way to lose money. So identity has
two layers, both fail closed:

1. ``asset_id(venue, base)``: the asset a venue's base ticker stands for. It is the base
   itself, EXCEPT for the venue tickers listed in ``DISTINCT_ASSETS``, which get an id of
   their own (``"PRL@binance"``) and therefore never pair with anything. The owner decided on
   2026-10-11 that "PRL" means Lighter's PRL-PERP (D-075), so Lighter's PRL is the asset
   ``PRL`` and Binance's ``PRLUSDT`` is the different coin ``PRL@binance``. BB is not traded
   (D-076): both BB tickers keep ids of their own.
2. A price sanity check (``agreeing_prices``, ``require_same_asset``): markets with the same
   id whose prices differ by more than ``MAX_SAME_ASSET_DIVERGENCE`` (10 %) are not treated
   as one asset, so a clash that is not in the table yet is still caught. 10 % is far above
   any real cross-venue spread of one asset, and far below every clash seen (12x, 930x).

Rules:
- Display code may show any market.
- Code that GROUPS markets of different venues as one asset (the Market Overview watchlist)
  uses ``asset_id`` and ``agreeing_prices``.
- Code that COMPARES or PAIRS two venues' markets (price and funding arbitrage in Phase 7,
  latency arbitrage in Phase 8) must call ``require_same_asset`` first, with live prices of
  both markets. It raises ``AssetMismatch``; there is no way around it.

Contract multipliers (``1000PEPE`` on Binance, ``kPEPE`` on Hyperliquid) have different base
tickers, so they get different ids and are never paired either (D-060 leaves multipliers to
Phase 7). Pure functions, no I/O; ``Decimal`` only.
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from decimal import Decimal, localcontext
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar

from app.domain.enums import VenueId
from app.domain.symbols import normalize_asset
from app.domain.types import MAX_DIGITS

if TYPE_CHECKING:  # only for the type hint; the models import nothing from here
    from app.domain.models import MarketMeta

K = TypeVar("K", bound=Hashable)

# Venue base tickers that name a DIFFERENT underlying than the same ticker on another venue.
# Each gets an id of its own, so it never pairs with anything. Read-only. Evidence (2026-10-10):
#   PRL  Lighter mark 1.4037 vs Binance PRLUSDT mark 0.11245 (recorded fixtures, 12.5x)
#   BB   Lighter 8.8176 vs Binance BBUSDT mark 0.00944191 (live public endpoints, 934x)
# PRL: the owner's PRL is Lighter's PRL-PERP (D-075), so only Binance's PRL is listed: a
# Binance PRL market, including a future PRL-USDC-PERP (identity is keyed by venue and base),
# is the coin PRL@binance and never pairs with Lighter's. Lighter's PRL is the asset "PRL",
# still behind the price check below.
# BB: not traded (D-076); both venues stay listed, so neither BB is paired (fail closed).
DISTINCT_ASSETS: Mapping[tuple[VenueId, str], str] = MappingProxyType(
    {
        (VenueId.BINANCE, "PRL"): "PRL@binance",
        (VenueId.LIGHTER, "BB"): "BB@lighter",
        (VenueId.BINANCE, "BB"): "BB@binance",
    }
)

# Two prices of one asset may differ by at most this fraction of the lower one (10 %).
MAX_SAME_ASSET_DIVERGENCE = Decimal("0.10")


class AssetMismatch(ValueError):
    """Two markets must not be compared or paired: they are not known to be one asset."""


def asset_id(venue: VenueId, base: str) -> str:
    """The cross-venue identity of ``venue``'s ``base`` ticker: the base itself, or its own
    id when the venue's ticker names a different underlying (``DISTINCT_ASSETS``)."""
    code = normalize_asset(base)
    return DISTINCT_ASSETS.get((VenueId(venue), code), code)


def venue_scoped_asset_id(venue: VenueId, base: str) -> str:
    """An id that pairs with nothing: what a market gets when its price disagrees."""
    return f"{normalize_asset(base)}@{VenueId(venue).value}"


def price_divergence(a: Decimal, b: Decimal) -> Decimal:
    """``|a - b| / min(a, b)``: how far apart two prices are, as a fraction of the lower one
    (symmetric). Both must be positive (ValueError otherwise)."""
    if not (a.is_finite() and b.is_finite()) or a <= 0 or b <= 0:
        raise ValueError(f"prices must be positive numbers, not {a} and {b}")
    with localcontext() as ctx:
        ctx.prec = MAX_DIGITS
        return abs(a - b) / min(a, b)


def prices_agree(a: Decimal, b: Decimal, tolerance: Decimal = MAX_SAME_ASSET_DIVERGENCE) -> bool:
    """True when two positive prices are within ``tolerance`` of each other."""
    return price_divergence(a, b) <= tolerance


def agreeing_prices(
    prices: Mapping[K, Decimal], tolerance: Decimal = MAX_SAME_ASSET_DIVERGENCE
) -> set[K]:
    """The keys whose price agrees with a STRICT MAJORITY of all the prices (itself included).

    For markets that claim one asset id: the ones left out must not be grouped with the rest.
    With two prices that disagree, neither has a majority, so both are left out (nobody can
    tell which one is right). With three, one outlier is left out and the other two stay. A
    price that is not positive agrees with nothing.
    """
    keys = list(prices)
    usable = {k for k in keys if _positive(prices[k])}
    agreeing: set[K] = set()
    for key in usable:
        votes = sum(1 for other in usable if prices_agree(prices[key], prices[other], tolerance))
        if votes * 2 > len(keys):
            agreeing.add(key)
    return agreeing


def require_same_asset(
    a: MarketMeta,
    b: MarketMeta,
    *,
    price_a: Decimal | None,
    price_b: Decimal | None,
    tolerance: Decimal = MAX_SAME_ASSET_DIVERGENCE,
) -> str:
    """The shared asset id of two markets, or ``AssetMismatch``. The gate cross-venue
    strategy code must pass before it compares or pairs two markets.

    Refuses when the two asset ids differ, when either live price is missing or not positive
    (identity cannot be checked: fail closed), or when the prices differ by more than
    ``tolerance``. Pass each market's own live price (mark, or mid), never one derived from
    the other."""
    id_a, id_b = asset_id(a.venue, a.base), asset_id(b.venue, b.base)
    label = f"{VenueId(a.venue).value} {a.symbol} and {VenueId(b.venue).value} {b.symbol}"
    if id_a != id_b:
        raise AssetMismatch(f"{label} are different assets ({id_a} vs {id_b})")
    if price_a is None or price_b is None or not (_positive(price_a) and _positive(price_b)):
        raise AssetMismatch(f"{label}: no live price for both, so identity cannot be checked")
    if not prices_agree(price_a, price_b, tolerance):
        raise AssetMismatch(
            f"{label} differ by more than {(tolerance * 100).normalize():f} % "
            f"({price_a} vs {price_b}): "
            "not treated as one asset"
        )
    return id_a


def _positive(price: Decimal | None) -> bool:
    return price is not None and price.is_finite() and price > 0
