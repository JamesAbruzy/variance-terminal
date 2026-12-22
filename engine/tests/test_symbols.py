"""Canonical symbols: SOL-PERP and LIT/USDC."""

from __future__ import annotations

import pytest

from app.domain.enums import MarketType
from app.domain.symbols import (
    Symbol,
    format_symbol,
    normalize_asset,
    normalize_symbol,
    parse_symbol,
    perp_symbol,
    spot_symbol,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("SOL-PERP", Symbol("SOL", None, MarketType.PERP)),
        ("sol-perp", Symbol("SOL", None, MarketType.PERP)),
        ("  btc-Perp ", Symbol("BTC", None, MarketType.PERP)),
        ("1000PEPE-PERP", Symbol("1000PEPE", None, MarketType.PERP)),
        ("LIT/USDC", Symbol("LIT", "USDC", MarketType.SPOT)),
        ("lit/usdc", Symbol("LIT", "USDC", MarketType.SPOT)),
        (" eth/usdt ", Symbol("ETH", "USDT", MarketType.SPOT)),
    ],
)
def test_parse(text: str, expected: Symbol) -> None:
    assert parse_symbol(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [("sol-perp", "SOL-PERP"), ("lit/usdc", "LIT/USDC"), ("BTC-PERP", "BTC-PERP")],
)
def test_normalize(text: str, expected: str) -> None:
    assert normalize_symbol(text) == expected


def test_format() -> None:
    assert format_symbol(Symbol("SOL", None, MarketType.PERP)) == "SOL-PERP"
    assert format_symbol(Symbol("LIT", "USDC", MarketType.SPOT)) == "LIT/USDC"


def test_builders() -> None:
    assert perp_symbol("SOL") == "SOL-PERP"
    assert perp_symbol("sol") == "SOL-PERP"
    assert spot_symbol("LIT", "USDC") == "LIT/USDC"
    assert spot_symbol("lit", "usdc") == "LIT/USDC"
    with pytest.raises(ValueError):
        perp_symbol("SOL-PERP")
    with pytest.raises(ValueError):
        spot_symbol("LIT", "")
    # upper() maps these non-ASCII letters to ASCII ones; they must be refused, not "fixed".
    with pytest.raises(ValueError):
        perp_symbol("sı")  # dotless i -> "SI"
    with pytest.raises(ValueError):
        perp_symbol("ß")  # sharp s -> "SS"
    with pytest.raises(ValueError):
        spot_symbol("lıt", "USDC")
    with pytest.raises(ValueError):
        spot_symbol("LIT", "usdс")  # Cyrillic "s"


def test_normalize_asset() -> None:
    assert normalize_asset(" sol ") == "SOL"
    assert normalize_asset("1000pepe") == "1000PEPE"
    for bad in ("", "S-OL", "A" * 21, "ſol", "ﬀ", 5):
        with pytest.raises(ValueError):
            normalize_asset(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "SOL",
        "SOLUSDT",
        "SOL-USDT",
        "-PERP",
        "SOL-PERP/USDC",  # -PERP with a quote
        "LIT/USDC/ETH",  # two slashes
        "LIT/",
        "/USDC",
        "SO L-PERP",
        "SOL_PERP",
        "SÖL-PERP",
        "SOL.X/USDC",
        "A" * 21 + "-PERP",
        # Look-alikes that Python's upper() would turn into a different, VALID symbol:
        "straße-perp",  # sharp s -> STRASSE-PERP
        "ſol-perp",  # long s -> SOL-PERP
        "lıt/usdc",  # dotless i -> LIT/USDC
        "ﬀ/usdc",  # ff ligature -> FF/USDC
        "ﬁl-perp",  # fi ligature -> FIL-PERP
    ],
)
def test_invalid_symbols(text: str) -> None:
    with pytest.raises(
        ValueError, match=r"Unrecognised symbol .*: use BASE-PERP, BASE-USDC-PERP or BASE/QUOTE"
    ):
        parse_symbol(text)
    with pytest.raises(ValueError):
        normalize_symbol(text)


def test_non_string_rejected() -> None:
    with pytest.raises(ValueError):
        parse_symbol(123)  # type: ignore[arg-type]


def test_symbol_dataclass_invariants() -> None:
    with pytest.raises(ValueError):
        Symbol("SOL", "USDC", MarketType.PERP)
    with pytest.raises(ValueError):
        Symbol("LIT", None, MarketType.SPOT)
    with pytest.raises(ValueError):
        Symbol("sol", None, MarketType.PERP)
