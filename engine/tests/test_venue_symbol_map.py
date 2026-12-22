"""SymbolMap: canonical <-> venue names; collisions drop every claimant (D-027, D-061)."""

from __future__ import annotations

import logging

import pytest

from app.domain.enums import MarketType, VenueId
from app.domain.symbols import perp_symbol, spot_symbol
from app.venues.common.symbol_map import MarketRef, SymbolMap
from app.venues.errors import UnknownSymbolError

PERP, SPOT = MarketType.PERP, MarketType.SPOT


def _hl_refs() -> list[MarketRef]:
    return [
        MarketRef(perp_symbol("SOL"), "SOL", PERP, "SOL"),
        MarketRef(perp_symbol("kPEPE"), "kPEPE", PERP, "kPEPE"),
        MarketRef(spot_symbol("HYPE", "USDC"), "@107", SPOT, "@107"),
    ]


def test_lookups_both_ways() -> None:
    symbols = SymbolMap.build(VenueId.HYPERLIQUID, _hl_refs())
    assert symbols.symbols == ("SOL-PERP", "KPEPE-PERP", "HYPE/USDC")
    assert symbols.ref("KPEPE-PERP").venue_symbol == "kPEPE"  # never "KPEPE"
    assert symbols.ref("kpepe-perp").venue_key == "kPEPE"  # input is normalised
    assert symbols.from_venue("kPEPE", PERP) == "KPEPE-PERP"
    assert symbols.from_venue("@107", SPOT) == "HYPE/USDC"
    assert symbols.by_key("@107").symbol == "HYPE/USDC"
    assert "SOL-PERP" in symbols and len(symbols) == 3
    assert symbols.collisions == () and symbols.invalid == ()


def test_unknown_names_raise_unknown_symbol() -> None:
    symbols = SymbolMap.build(VenueId.HYPERLIQUID, _hl_refs())
    with pytest.raises(UnknownSymbolError) as exc:
        symbols.ref("BTC-PERP")
    assert str(exc.value) == "Unknown market BTC-PERP on hyperliquid."
    assert (exc.value.venue, exc.value.symbol) == (VenueId.HYPERLIQUID, "BTC-PERP")
    with pytest.raises(UnknownSymbolError):
        symbols.ref("not a symbol")
    with pytest.raises(UnknownSymbolError):
        symbols.from_venue("kPEPE", SPOT)  # right name, wrong market type
    with pytest.raises(UnknownSymbolError):
        symbols.by_key("BTC")


def test_binance_names_one_symbol_as_perp_and_spot() -> None:
    refs = [
        MarketRef(perp_symbol("SOL", "USDC"), "SOLUSDC", PERP, "SOLUSDC"),
        MarketRef(spot_symbol("SOL", "USDC"), "SOLUSDC", SPOT, "SOLUSDC"),
        MarketRef(perp_symbol("SOL"), "SOLUSDT", PERP, "SOLUSDT"),
    ]
    symbols = SymbolMap.build(VenueId.BINANCE, refs)
    assert symbols.from_venue("SOLUSDC", PERP) == "SOL-USDC-PERP"
    assert symbols.from_venue("SOLUSDC", SPOT) == "SOL/USDC"
    assert symbols.by_key("SOLUSDC", PERP).symbol == "SOL-USDC-PERP"
    assert symbols.by_key("SOLUSDC", SPOT).symbol == "SOL/USDC"
    with pytest.raises(UnknownSymbolError):
        symbols.by_key("SOLUSDC")  # ambiguous without the market type
    assert symbols.by_key("SOLUSDT").symbol == "SOL-PERP"


def test_integer_keys(caplog: pytest.LogCaptureFixture) -> None:
    refs = [MarketRef("PRL-PERP", "PRL", PERP, 4097), MarketRef("SOL-PERP", "SOL", PERP, 2)]
    symbols = SymbolMap.build(VenueId.LIGHTER, refs)
    assert symbols.by_key(4097).symbol == "PRL-PERP"
    with pytest.raises(UnknownSymbolError):
        symbols.by_key("4097")  # a string is not the int key


@pytest.mark.parametrize(
    "duplicate",
    [
        MarketRef("SOL-PERP", "SOL2", PERP, "SOL2"),  # the same canonical name
        MarketRef("SOLX-PERP", "SOL", PERP, "SOLX"),  # the same venue name and type
        MarketRef("SOLY-PERP", "SOLY", PERP, "SOL"),  # the same stream key and type
    ],
)
def test_a_collision_drops_every_claimant(
    duplicate: MarketRef, caplog: pytest.LogCaptureFixture
) -> None:
    refs = [
        MarketRef("SOL-PERP", "SOL", PERP, "SOL"),
        duplicate,
        MarketRef("BTC-PERP", "BTC", PERP, "BTC"),
    ]
    with caplog.at_level(logging.WARNING):
        symbols = SymbolMap.build(VenueId.HYPERLIQUID, refs)
    assert symbols.symbols == ("BTC-PERP",)
    assert len(symbols.collisions) == 2
    assert caplog.text.count("dropped because two venue markets claim the same name") == 1
    with pytest.raises(UnknownSymbolError):
        symbols.ref("SOL-PERP")


def test_invalid_refs_are_skipped_not_repaired() -> None:
    refs = [
        MarketRef("sol-perp", "SOL", PERP, "SOL"),  # not canonical
        MarketRef("SOL/USDC", "SOLUSDC", PERP, "SOLUSDC"),  # type does not match
        MarketRef("SOL-USDC-PERP", "SOL", PERP, "SOL2"),  # an alias on Hyperliquid (D-055)
        MarketRef("BAD SYMBOL", "X", PERP, "X"),
        MarketRef("BTC-PERP", "BTC", PERP, "BTC"),
    ]
    symbols = SymbolMap.build(VenueId.HYPERLIQUID, refs)
    assert symbols.symbols == ("BTC-PERP",)
    assert len(symbols.invalid) == 4
