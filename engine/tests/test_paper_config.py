"""Paper fees (§8.9, D-108), latency (§8.4, D-137) and ``PaperConfig``."""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.config import LighterAccountTier, Settings
from app.domain.enums import MarketType, TimeInForce, VenueId
from app.paper.config import PAPER_COLLATERAL, SNAPSHOT_ONLY_BOOK_VENUES, PaperConfig
from app.paper.fees import (
    DEFAULT_PAPER_FEES,
    MSG_DUPLICATE,
    MSG_FORMAT,
    MSG_OUT_OF_BOUNDS,
    MSG_UNKNOWN_MARKET_TYPE,
    MSG_UNKNOWN_VENUE,
    FeeRate,
    log_fee_overrides,
    paper_fee,
    paper_fee_table,
    parse_paper_fees,
)
from app.paper.latency import paper_latency

D = Decimal
HL, LI, BN = VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE
STD, PREM = LighterAccountTier.STANDARD, LighterAccountTier.PREMIUM
PERP, SPOT = MarketType.PERP, MarketType.SPOT


# --------------------------------------------------------------------------- fees


@pytest.mark.parametrize(
    ("venue", "market_type", "tier", "maker", "taker"),
    [
        (HL, PERP, STD, "0.00015", "0.00045"),
        (HL, SPOT, STD, "0.0004", "0.0007"),
        (LI, PERP, STD, "0", "0"),
        (LI, SPOT, STD, "0", "0"),
        (LI, PERP, PREM, "0.00004", "0.00028"),
        (LI, SPOT, PREM, "0.00004", "0.00028"),
        (BN, PERP, STD, "0.0002", "0.0005"),
        (BN, SPOT, STD, "0.001", "0.001"),
    ],
)
def test_default_fees(
    venue: VenueId, market_type: MarketType, tier: LighterAccountTier, maker: str, taker: str
) -> None:
    assert paper_fee(venue, market_type, lighter_tier=tier, overrides={}) == FeeRate(
        D(maker), D(taker)
    )


def test_parse_paper_fees() -> None:
    assert parse_paper_fees("") == {}
    assert parse_paper_fees("  ") == {}
    parsed = parse_paper_fees("hyperliquid:perp=1.2/4.0, binance:spot=7.5/7.5")
    assert parsed == {
        (HL, PERP): FeeRate(D("0.00012"), D("0.0004")),
        (BN, SPOT): FeeRate(D("0.00075"), D("0.00075")),
    }
    assert parse_paper_fees("lighter:perp=-1.5/0")[(LI, PERP)] == FeeRate(D("-0.00015"), D("0"))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("hyperliquid:perp=1.2", MSG_FORMAT),
        ("hyperliquid perp=1/2", MSG_FORMAT),
        ("hyperliquid:perp=1.23456/2", MSG_FORMAT),  # at most 4 decimals
        ("okx:perp=1/2", MSG_UNKNOWN_VENUE),
        ("nowhere:perp=1/2", MSG_UNKNOWN_VENUE),
        ("binance:futures=1/2", MSG_UNKNOWN_MARKET_TYPE),
        ("binance:perp=60/2", MSG_OUT_OF_BOUNDS),
        ("binance:perp=-11/2", MSG_OUT_OF_BOUNDS),
        ("binance:perp=1/-1", MSG_OUT_OF_BOUNDS),
        ("binance:perp=1/2,binance:perp=1/3", MSG_DUPLICATE),
    ],
)
def test_parse_paper_fees_errors_never_echo_the_text(text: str, message: str) -> None:
    with pytest.raises(ValueError) as refused:
        parse_paper_fees(text)
    assert str(refused.value) == message


def test_overrides_win_and_apply_to_lighter_whatever_the_tier() -> None:
    overrides = {(LI, PERP): FeeRate(D("0.0001"), D("0.0002"))}
    assert paper_fee(LI, PERP, lighter_tier=PREM, overrides=overrides) == FeeRate(
        D("0.0001"), D("0.0002")
    )
    assert paper_fee(LI, SPOT, lighter_tier=PREM, overrides=overrides) == FeeRate(
        D("0.00004"), D("0.00028")
    )


def test_the_fee_table_flags_overrides_below_the_default(caplog: pytest.LogCaptureFixture) -> None:
    settings = SimpleNamespace(
        lighter_account_tier=STD, paper_fees="hyperliquid:perp=1.2/4.0,binance:spot=12/12"
    )
    rows = {(row.venue, row.market_type): row for row in paper_fee_table(settings)}  # type: ignore[arg-type]
    assert len(rows) == 6
    assert rows[(HL, PERP)].overridden and rows[(HL, PERP)].below_default
    assert rows[(BN, SPOT)].overridden and not rows[(BN, SPOT)].below_default
    assert not rows[(LI, PERP)].overridden
    with caplog.at_level(logging.WARNING):
        messages = log_fee_overrides(settings)  # type: ignore[arg-type]
    assert messages == [
        "PAPER_FEES sets Hyperliquid perp below its base tier (1.2/4 bps against 1.5/4.5 bps): "
        "paper PnL will look better than live."
    ]


def test_the_fee_table_without_the_setting_uses_the_defaults() -> None:
    rows = paper_fee_table(Settings(_env_file=None))
    assert all(not row.overridden for row in rows)
    assert {(r.venue, r.market_type): (r.maker, r.taker) for r in rows}[(BN, PERP)] == (
        D("0.0002"),
        D("0.0005"),
    )


def test_fee_rates_are_bounded() -> None:
    with pytest.raises(ValueError):
        FeeRate(D("0.006"), D("0"))
    with pytest.raises(ValueError):
        FeeRate(D("0"), D("-0.0001"))
    with pytest.raises(TypeError):
        FeeRate(0.001, D("0"))  # type: ignore[arg-type]
    assert DEFAULT_PAPER_FEES[(HL, PERP)].maker == D("0.00015")


# --------------------------------------------------------------------------- latency


@pytest.mark.parametrize(
    ("venue", "tier", "maker", "taker", "cancel"),
    [
        (LI, STD, 50, 350, 350),
        (LI, PREM, 50, 190, 50),
        (HL, STD, 380, 200, 380),  # hyperliquid.md: ~380 ms ALO/cancel, 0.2 s median
        (BN, STD, 50, 50, 50),
    ],
)
def test_latency_per_venue(
    venue: VenueId, tier: LighterAccountTier, maker: int, taker: int, cancel: int
) -> None:
    latency = paper_latency(venue, base_ms=50, lighter_tier=tier)
    assert latency.place_delay(TimeInForce.POST_ONLY) == timedelta(milliseconds=maker)
    assert latency.place_delay(TimeInForce.GTC) == timedelta(milliseconds=maker)
    assert latency.place_delay(TimeInForce.IOC) == timedelta(milliseconds=taker)
    assert latency.cancel_delay == timedelta(milliseconds=cancel)
    assert latency.ack_delay == timedelta(milliseconds=50)


def test_latency_arguments() -> None:
    with pytest.raises(ValueError):
        paper_latency(VenueId.OKX, base_ms=50, lighter_tier=STD)
    with pytest.raises(ValueError):
        paper_latency(LI, base_ms=-1, lighter_tier=STD)
    assert paper_latency(BN, base_ms=0, lighter_tier=STD).cancel_delay == timedelta(0)


# --------------------------------------------------------------------------- config


def test_config_defaults_and_settings() -> None:
    config = PaperConfig()
    assert (config.starting_balance, config.latency_ms, config.print_margin_ms) == (
        D("10000"),
        50,
        100,
    )
    assert (config.fresh_book_s, config.impact_memory_s, config.snapshot_wait_s) == (1.0, 10.0, 8.0)
    assert config.match_mode == "queue"
    # The PAPER_* settings arrive with the control layer; without them, the defaults.
    assert PaperConfig.from_settings(Settings(_env_file=None)) == PaperConfig()
    custom = SimpleNamespace(
        paper_starting_balance=D("2500.50"), paper_latency_ms=120, paper_fees="binance:perp=1/3"
    )
    loaded = PaperConfig.from_settings(custom)  # type: ignore[arg-type]
    assert loaded.starting_balance == D("2500.50")
    assert loaded.latency_ms == 120
    assert loaded.fee_overrides[(BN, PERP)] == FeeRate(D("0.0001"), D("0.0003"))


def test_config_bounds() -> None:
    with pytest.raises(ValueError):
        PaperConfig(starting_balance=D("0.5"))
    with pytest.raises(ValueError):
        PaperConfig(latency_ms=5001)
    with pytest.raises(ValueError):
        PaperConfig(match_mode="fast")  # type: ignore[arg-type]
    overrides = {(BN, PERP): FeeRate(D("0"), D("0"))}
    config = PaperConfig(fee_overrides=overrides)
    overrides.clear()
    assert (BN, PERP) in config.fee_overrides  # frozen: a shared dict cannot change it


def test_venue_constants() -> None:
    assert PAPER_COLLATERAL[HL] == ("USDC",)
    assert PAPER_COLLATERAL[LI] == ("USDC", "USDT")
    assert PAPER_COLLATERAL[BN] == ("USDT", "USDC")
    assert frozenset({HL}) == SNAPSHOT_ONLY_BOOK_VENUES
