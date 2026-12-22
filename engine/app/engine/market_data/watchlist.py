"""The owner's default watchlist (D-055): six bases, their perps on every market-data venue.

Entries, in this order: for each base, for each market-data venue in registry order, the
venue's ``BASE-PERP`` if it lists it, then ``BASE-USDC-PERP`` if it lists that. A base a venue
does not list is simply absent (Hyperliquid has no PRL perp; Binance has USDC perps for BTC,
ETH and SOL only, observed 2026-10-10). Spot is not in the watchlist.

A shared base is NOT a shared asset: Lighter's PRL and Binance's PRL are different coins
(about 12.5x apart, 2026-10-10). The watchlist lists the asset its base NAMES: a market joins
only when ``asset_id(venue, base) == base`` (D-075). The owner's PRL is Lighter's, so Binance's
PRL (``PRL@binance``) stays out, and so does any market of a known ticker clash. The hub labels
every entry with its cross-venue asset id (``app.domain.assets``); the live 10 % price check
can still give an entry an id of its own.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence

from app.domain.assets import asset_id
from app.domain.enums import VenueId
from app.domain.models import MarketMeta
from app.domain.symbols import perp_symbol

# The owner's default watchlist. Equal to symbols.USDC_PERP_BASES today, but a separate
# decision: the watchlist may grow without allowing more USDC perps.
WATCHLIST_BASES: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE", "LIT", "PRL")


def _candidates(base: str) -> list[str]:
    candidates = [perp_symbol(base)]
    # Not an allowlisted USDC base: no USDC variant (none today; WATCHLIST_BASES may grow).
    with contextlib.suppress(ValueError):
        candidates.append(perp_symbol(base, "USDC"))
    return candidates


def watchlist_symbols() -> list[str]:
    """Every symbol the watchlist can hold on one venue (``BASE-PERP``, ``BASE-USDC-PERP``)."""
    return [symbol for base in WATCHLIST_BASES for symbol in _candidates(base)]


# At most this many watchlist books are pinned on one venue (it counts symbols, so leaving a
# clashing venue's market out never raises it). While a venue's markets are still
# loading, client book subscriptions leave this much room under the 50-stream cap, so pinning
# the watchlist afterwards never takes a venue past 50 book streams.
MAX_WATCHLIST_PINS: int = len(watchlist_symbols())


def watchlist_markets(
    venues: Sequence[VenueId], markets: Mapping[VenueId, Mapping[str, MarketMeta]]
) -> list[MarketMeta]:
    """The watchlist's markets that the given venues (in this order) currently list.

    Only markets whose asset id is their base: a venue's ticker that names a DIFFERENT coin
    (``DISTINCT_ASSETS``, such as Binance's PRL) is left out, whatever its symbol."""
    entries: list[MarketMeta] = []
    for base in WATCHLIST_BASES:
        candidates = _candidates(base)
        for venue in venues:
            listed = markets.get(venue, {})
            entries.extend(
                listed[symbol]
                for symbol in candidates
                if symbol in listed and asset_id(venue, listed[symbol].base) == listed[symbol].base
            )
    return entries
