"""MARKET_DATA_ENABLED and MARKET_DATA_VENUES (Phase 2 contract §5)."""

from __future__ import annotations

import pytest

from app.core.config import MARKET_DATA_VENUE_IDS, Settings, load_settings
from app.domain.enums import VenueId

DEFAULT = (VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE)


@pytest.fixture(autouse=True)
def _no_test_override(monkeypatch: pytest.MonkeyPatch) -> None:
    # conftest switches market data off for every test; these tests check the real defaults.
    monkeypatch.delenv("MARKET_DATA_ENABLED", raising=False)


def test_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.market_data_enabled is True
    assert settings.market_data_venues == DEFAULT
    assert MARKET_DATA_VENUE_IDS == DEFAULT


def test_the_test_suite_switches_market_data_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKET_DATA_ENABLED", "false")
    assert Settings(_env_file=None).market_data_enabled is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("binance", (VenueId.BINANCE,)),
        (" Binance , ,HYPERLIQUID,", (VenueId.HYPERLIQUID, VenueId.BINANCE)),  # registry order
        ("lighter,lighter", (VenueId.LIGHTER,)),
        (",", DEFAULT),  # nothing but commas: the default list
        ("hyperliquid,lighter,binance", DEFAULT),
    ],
)
def test_comma_list(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: tuple[VenueId, ...]
) -> None:
    monkeypatch.setenv("MARKET_DATA_VENUES", value)
    assert Settings(_env_file=None).market_data_venues == expected


def test_blank_means_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKET_DATA_VENUES", "")
    assert Settings(_env_file=None).market_data_venues == DEFAULT
    assert Settings(_env_file=None, market_data_venues="").market_data_venues == DEFAULT
    assert Settings(_env_file=None, market_data_venues=["binance"]).market_data_venues == (
        VenueId.BINANCE,
    )


def test_a_venue_without_market_data_is_a_settings_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKET_DATA_VENUES", "binance,okx")
    with pytest.raises(SystemExit) as exc:
        load_settings(_env_file=None)
    text = str(exc.value.code)
    assert text.splitlines()[0] == "Invalid setting(s) in .env or the environment:"
    assert (
        "  MARKET_DATA_VENUES: okx has no market data in this version; use a comma list of "
        "hyperliquid, lighter, binance" in text.splitlines()
    )


def test_an_unknown_item_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    # A settings error never repeats arbitrary input (it could be a secret on the wrong line).
    monkeypatch.setenv("MARKET_DATA_VENUES", "binance,SENTINEL-SECRET-1")
    with pytest.raises(SystemExit) as exc:
        load_settings(_env_file=None)
    text = str(exc.value.code)
    assert "SENTINEL-SECRET-1" not in text and "sentinel-secret-1" not in text
    assert "MARKET_DATA_VENUES: use a comma list of hyperliquid, lighter, binance" in text


@pytest.mark.parametrize(("value", "expected"), [("false", False), ("0", False), ("TRUE", True)])
def test_enabled_flag(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv("MARKET_DATA_ENABLED", value)
    assert Settings(_env_file=None).market_data_enabled is expected


# --------------------------------------------------------------------------- MARKET_DATA_BASES


def test_bases_default_to_every_market() -> None:
    assert Settings(_env_file=None).market_data_bases == ()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("BTC", ("BTC",)),
        (" btc , ,ETH,btc,", ("BTC", "ETH")),  # upper case, blanks and repeats dropped
        ("", ()),
        (",", ()),
    ],
)
def test_bases_comma_list(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: tuple[str, ...]
) -> None:
    monkeypatch.setenv("MARKET_DATA_BASES", value)
    assert Settings(_env_file=None).market_data_bases == expected


@pytest.mark.parametrize("value", ["BTC-PERP", "BTC/USDT", "A" * 21, "bt c"])
def test_a_bad_base_is_a_settings_error(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("MARKET_DATA_BASES", value)
    with pytest.raises(SystemExit) as exc:
        load_settings(_env_file=None)
    assert value not in str(exc.value)  # never echoed
