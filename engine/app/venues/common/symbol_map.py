"""Canonical market names <-> the venue's own names (Phase 2 contract §7.4, D-027, D-061).

Adapters build the map from the venue's live market metadata, never from a hard-coded table
and never by changing the case of our name (``KPEPE-PERP`` must map back to Hyperliquid's
``kPEPE``, not ``KPEPE``):

    refs = [MarketRef(symbol=perp_symbol("kPEPE"), venue_symbol="kPEPE",
                      market_type=MarketType.PERP, venue_key="kPEPE"), ...]
    symbols = SymbolMap.build(VenueId.HYPERLIQUID, refs)
    symbols.ref("KPEPE-PERP").venue_symbol         # "kPEPE"
    symbols.from_venue("kPEPE", MarketType.PERP)   # "KPEPE-PERP"
    symbols.by_key("kPEPE")                        # what the venue's stream messages carry

Two markets that claim the same canonical name (or the same venue name and type, or the same
stream key and type) are BOTH dropped and listed in ``collisions``: picking one silently could
show, or later trade, the wrong contract (D-061). A ref whose symbol is not canonical, does not
match its market type, or is an alias on this venue (``SOL-USDC-PERP`` on Hyperliquid, D-055)
is dropped and listed in ``invalid``.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from app.domain.enums import MarketType, VenueId
from app.domain.symbols import check_venue_symbol, normalize_symbol, parse_symbol
from app.venues.errors import UnknownSymbolError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MarketRef:
    symbol: str  # canonical ("SOL-USDC-PERP")
    venue_symbol: str  # the venue's own name ("SOLUSDC", "@107", "SOL", "LIT/USDC")
    market_type: MarketType
    venue_key: str | int  # what the venue's streams use (Hyperliquid coin, Lighter market_id, ...)


class SymbolMap:
    def __init__(
        self,
        venue_id: VenueId,
        refs: tuple[MarketRef, ...],
        collisions: tuple[str, ...],
        invalid: tuple[str, ...],
    ) -> None:
        self.venue_id = VenueId(venue_id)
        self._by_symbol = {ref.symbol: ref for ref in refs}
        self._by_venue = {(ref.venue_symbol, ref.market_type): ref for ref in refs}
        self._by_key: dict[str | int, list[MarketRef]] = {}
        for ref in refs:
            self._by_key.setdefault(ref.venue_key, []).append(ref)
        self.symbols: tuple[str, ...] = tuple(ref.symbol for ref in refs)
        self.collisions = collisions
        self.invalid = invalid

    @classmethod
    def build(
        cls,
        venue_id: VenueId,
        refs: Iterable[MarketRef],
        *,
        bases: Collection[str] = (),
    ) -> SymbolMap:
        """``bases`` (MARKET_DATA_BASES, D-151): when not empty, only markets of these base
        assets are kept. Collisions are still found among ALL the venue's markets first."""
        venue = VenueId(venue_id)
        valid: list[MarketRef] = []
        invalid: list[str] = []
        for ref in refs:
            try:
                canonical = normalize_symbol(ref.symbol)
                check_venue_symbol(venue, canonical)  # no aliases (D-055)
                ok = canonical == ref.symbol and (
                    parse_symbol(canonical).market_type == MarketType(ref.market_type)
                )
            except ValueError:
                ok = False
            if ok:
                valid.append(ref)
            else:
                invalid.append(str(ref.symbol))
        # Count every claim, then drop EVERY claimant of a name claimed more than once.
        claims: dict[tuple[object, ...], int] = {}
        for ref in valid:
            for name in _claims(ref):
                claims[name] = claims.get(name, 0) + 1
        kept: list[MarketRef] = []
        dropped: list[str] = []
        for ref in valid:
            if any(claims[name] > 1 for name in _claims(ref)):
                dropped.append(f"{ref.symbol} ({ref.venue_symbol})")
            elif not bases or parse_symbol(ref.symbol).base in bases:
                kept.append(ref)
        if dropped:
            logger.warning(
                "%s: %d markets dropped because two venue markets claim the same name: %s",
                venue.value,
                len(dropped),
                ", ".join(dropped[:20]),
            )
        return cls(venue, tuple(kept), tuple(dropped), tuple(invalid))

    def __len__(self) -> int:
        return len(self._by_symbol)

    def __contains__(self, symbol: object) -> bool:
        return symbol in self._by_symbol

    def ref(self, symbol: str) -> MarketRef:
        """The market for a canonical symbol; ``UnknownSymbolError`` if absent."""
        try:
            canonical = normalize_symbol(symbol)
        except ValueError:
            raise UnknownSymbolError(self.venue_id, symbol) from None
        found = self._by_symbol.get(canonical)
        if found is None:
            raise UnknownSymbolError(self.venue_id, canonical)
        return found

    def from_venue(self, venue_symbol: str, market_type: MarketType) -> str:
        """The canonical symbol for a venue name and type; ``UnknownSymbolError`` if absent."""
        found = self._by_venue.get((venue_symbol, MarketType(market_type)))
        if found is None:
            raise UnknownSymbolError(self.venue_id, venue_symbol)
        return found.symbol

    def by_key(self, venue_key: str | int, market_type: MarketType | None = None) -> MarketRef:
        """The market a stream message's key refers to.

        ``market_type`` is needed only where one key names two markets (Binance ``SOLUSDC`` is
        both a perp and a spot market); without it such a key is ``UnknownSymbolError``."""
        matches = self._by_key.get(venue_key, [])
        if market_type is not None:
            matches = [ref for ref in matches if ref.market_type == MarketType(market_type)]
        if len(matches) != 1:
            raise UnknownSymbolError(self.venue_id, venue_key)
        return matches[0]


def _claims(ref: MarketRef) -> tuple[tuple[object, ...], ...]:
    return (
        ("symbol", ref.symbol),
        ("venue", ref.venue_symbol, ref.market_type),
        ("key", ref.venue_key, ref.market_type),
    )
