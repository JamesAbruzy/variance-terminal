"""BASE-USDC-PERP (D-055): six allowlisted bases, never an alias of a venue's BASE-PERP."""

from __future__ import annotations

import pytest

from app.domain.enums import MarketType, VenueId
from app.domain.symbols import (
    EXPLICIT_SETTLE_COINS,
    PERP_SETTLE_COIN,
    USDC_PERP_BASES,
    Symbol,
    check_venue_symbol,
    format_symbol,
    normalize_symbol,
    parse_symbol,
    perp_settle_coin,
    perp_symbol,
)

SETTLE_FORM_MESSAGE = (
    "Unrecognised symbol '{text}': use BASE-PERP, BASE-USDC-PERP or BASE/QUOTE "
    "(BASE-PERP is already the venue's default perp; DECISIONS D-055)"
)
GENERIC_MESSAGE = "Unrecognised symbol '{text}': use BASE-PERP, BASE-USDC-PERP or BASE/QUOTE"
ALLOWLIST_MESSAGE = (
    "USDC-margined perps are only representable for BTC, ETH, SOL, HYPE, LIT, PRL "
    "(DECISIONS D-055), not '{text}'"
)


def _message(text: str) -> str:
    with pytest.raises(ValueError) as exc:
        parse_symbol(text)
    return str(exc.value)


def test_the_allowlist_and_settle_coins() -> None:
    assert frozenset({"BTC", "ETH", "SOL", "HYPE", "LIT", "PRL"}) == USDC_PERP_BASES
    assert frozenset({"USDC"}) == EXPLICIT_SETTLE_COINS


@pytest.mark.parametrize("base", sorted(USDC_PERP_BASES))
def test_every_allowlisted_base_parses_and_round_trips(base: str) -> None:
    sym = parse_symbol(f"{base.lower()}-usdc-perp")
    assert sym == Symbol(base, None, MarketType.PERP, settle="USDC")
    assert format_symbol(sym) == f"{base}-USDC-PERP"
    assert normalize_symbol(f" {base}-usdc-PERP ") == f"{base}-USDC-PERP"
    assert perp_symbol(base, "USDC") == f"{base}-USDC-PERP"
    assert perp_symbol(base.lower(), "usdc") == f"{base}-USDC-PERP"


def test_plain_perps_and_spot_are_unchanged() -> None:
    assert parse_symbol("SOL-PERP") == Symbol("SOL", None, MarketType.PERP)
    assert parse_symbol("SOL-PERP").settle is None
    assert parse_symbol("lit/usdc") == Symbol("LIT", "USDC", MarketType.SPOT)
    assert perp_symbol("SOL") == "SOL-PERP"


@pytest.mark.parametrize(
    "text", ["SOL-USDT-PERP", "SOL-BTC-PERP", "SOL-USDC-USDC-PERP", "SOL--PERP"]
)
def test_other_settle_forms_get_the_settle_form_message(text: str) -> None:
    assert _message(text) == SETTLE_FORM_MESSAGE.format(text=text)


def test_messages_show_the_input_as_typed() -> None:
    assert _message("sol-usdt-perp") == SETTLE_FORM_MESSAGE.format(text="sol-usdt-perp")
    assert _message("xrp-usdc-perp") == ALLOWLIST_MESSAGE.format(text="xrp-usdc-perp")


@pytest.mark.parametrize("text", ["XRP-USDC-PERP", "DOGE-USDC-PERP", "1000PEPE-USDC-PERP"])
def test_usdc_perps_outside_the_allowlist_are_refused(text: str) -> None:
    assert _message(text) == ALLOWLIST_MESSAGE.format(text=text)


@pytest.mark.parametrize("text", ["", "SOL", "SOL-USDT", "-PERP", "SOL-PERP/USDC", "LIT/"])
def test_anything_else_gets_the_generic_message(text: str) -> None:
    assert _message(text) == GENERIC_MESSAGE.format(text=text)


def test_non_ascii_is_refused_before_uppercasing() -> None:
    # 'ſ' uppercases to 'S': "ſol-usdc-perp".upper() would be a valid, different symbol.
    assert _message("ſol-usdc-perp") == GENERIC_MESSAGE.format(text="ſol-usdc-perp")
    with pytest.raises(ValueError):
        perp_symbol("ſol", "USDC")


def test_symbol_invariants() -> None:
    with pytest.raises(ValueError, match="no settle coin"):
        Symbol("LIT", "USDC", MarketType.SPOT, settle="USDC")
    with pytest.raises(ValueError, match="only USDC"):
        Symbol("SOL", None, MarketType.PERP, settle="USDT")
    with pytest.raises(ValueError, match="only representable for"):
        Symbol("XRP", None, MarketType.PERP, settle="USDC")
    with pytest.raises(ValueError):
        perp_symbol("XRP", "USDC")
    with pytest.raises(ValueError):
        perp_symbol("SOL", "USDT")


# --------------------------------------------------------------------------- settle coins


@pytest.mark.parametrize("venue", list(VenueId))
def test_perp_settle_coin_of_a_plain_perp_is_the_venue_default(venue: VenueId) -> None:
    assert perp_settle_coin(venue, "SOL-PERP") == PERP_SETTLE_COIN[venue]
    assert perp_settle_coin(venue, parse_symbol("sol-perp")) == PERP_SETTLE_COIN[venue]


@pytest.mark.parametrize("venue", list(VenueId))
def test_usdc_perp_on_every_venue(venue: VenueId) -> None:
    if PERP_SETTLE_COIN[venue] == "USDT":  # Binance, OKX, Bybit: a real, different contract
        assert perp_settle_coin(venue, "SOL-USDC-PERP") == "USDC"
        check_venue_symbol(venue, "SOL-USDC-PERP")  # no error
        return
    with pytest.raises(ValueError) as exc:
        perp_settle_coin(venue, "SOL-USDC-PERP")
    assert str(exc.value) == (
        f"SOL-USDC-PERP is not a {venue.value} market: its default perp already settles in "
        "USDC, so it is SOL-PERP there (one contract, one name; DECISIONS D-055)"
    )
    with pytest.raises(ValueError, match="one contract, one name"):
        check_venue_symbol(venue, "SOL-USDC-PERP")


def test_the_alias_message_matches_the_contract() -> None:
    with pytest.raises(ValueError) as exc:
        perp_settle_coin(VenueId.HYPERLIQUID, "SOL-USDC-PERP")
    assert str(exc.value) == (
        "SOL-USDC-PERP is not a hyperliquid market: its default perp already settles in USDC, "
        "so it is SOL-PERP there (one contract, one name; DECISIONS D-055)"
    )


def test_perp_settle_coin_refuses_spot_and_check_venue_symbol_ignores_it() -> None:
    with pytest.raises(ValueError, match="spot market"):
        perp_settle_coin(VenueId.BINANCE, "SOL/USDC")
    for venue in VenueId:
        check_venue_symbol(venue, "SOL/USDC")  # spot is a no-op
        check_venue_symbol(venue, "SOL-PERP")
