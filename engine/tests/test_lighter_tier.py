"""LIGHTER_ACCOUNT_TIER (D-078, Phase 3 contract §2.4): the setting, Lighter's market-data REST
budget per tier, the open-order cap per market, the maker fee, and the budget unit."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from helpers import AppFactory
from market_fakes import FakeWsConnector, fixture_text, mock_http

from app.core.config import LighterAccountTier, Settings, load_settings
from app.domain.enums import VenueId
from app.venues.base import VenueAdapter
from app.venues.common.transport import Transport
from app.venues.lighter.adapter import LighterAdapter
from app.venues.lighter.constants import REST_BUDGETS
from app.venues.limits import (
    LIGHTER_MAKER_FEE,
    LIGHTER_MAX_OPEN_ORDERS_PER_MARKET,
    account_tier,
    maker_fee,
    max_open_orders_per_market,
)

# --------------------------------------------------------------------------- the setting


def test_the_default_is_standard() -> None:
    assert Settings(_env_file=None).lighter_account_tier == LighterAccountTier.STANDARD


@pytest.mark.parametrize(
    ("value", "tier"),
    [
        ("standard", LighterAccountTier.STANDARD),
        ("PREMIUM", LighterAccountTier.PREMIUM),
        (" Premium ", LighterAccountTier.PREMIUM),
        ("", LighterAccountTier.STANDARD),  # blank means the default
        ("   ", LighterAccountTier.STANDARD),
    ],
)
def test_the_tier_is_case_insensitive(
    monkeypatch: pytest.MonkeyPatch, value: str, tier: LighterAccountTier
) -> None:
    monkeypatch.setenv("LIGHTER_ACCOUNT_TIER", value)
    assert Settings(_env_file=None).lighter_account_tier == tier
    assert Settings(_env_file=None, lighter_account_tier=value).lighter_account_tier == tier


@pytest.mark.parametrize("value", ["plus", "free", "standard,premium"])
def test_anything_else_is_a_settings_error(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("LIGHTER_ACCOUNT_TIER", value)
    with pytest.raises(SystemExit) as exc:
        load_settings(_env_file=None)
    lines = str(exc.value.code).splitlines()
    assert lines[0] == "Invalid setting(s) in .env or the environment:"
    assert lines[1].startswith("  LIGHTER_ACCOUNT_TIER: ")
    assert "'standard'" in lines[1] and "'premium'" in lines[1]
    assert lines[-1] == "Fix the line (blank means the default), then start the engine again."


def test_the_startup_line_names_the_tier(
    make_client: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="app"):
        make_client(lighter_account_tier="premium")
    assert "lighter_tier=premium" in caplog.text


# --------------------------------------------------------------------------- the order cap


def test_open_orders_per_market() -> None:
    assert dict(LIGHTER_MAX_OPEN_ORDERS_PER_MARKET) == {
        LighterAccountTier.STANDARD: 30,
        LighterAccountTier.PREMIUM: 1000,
    }
    standard = Settings(_env_file=None)
    premium = Settings(_env_file=None, lighter_account_tier="premium")
    assert max_open_orders_per_market(standard, VenueId.LIGHTER) == 30
    assert max_open_orders_per_market(premium, VenueId.LIGHTER) == 1000
    assert account_tier(premium, VenueId.LIGHTER) == LighterAccountTier.PREMIUM
    for venue in VenueId:
        if venue != VenueId.LIGHTER:
            # Other venues' caps arrive with their trading (Phases 5-6).
            assert max_open_orders_per_market(premium, venue) is None
            assert account_tier(premium, venue) is None
    with pytest.raises(TypeError):
        LIGHTER_MAX_OPEN_ORDERS_PER_MARKET[LighterAccountTier.STANDARD] = 5  # type: ignore[index]


# --------------------------------------------------------------------------- the maker fee


def test_the_maker_fee_comes_from_the_tier() -> None:
    # docs/venues/lighter.md "Fees": Standard 0 %; Premium 0.0040 % (no LIT staked) down to
    # 0.0028 %. The check uses the undiscounted fee, never a discount the account may lack.
    assert dict(LIGHTER_MAKER_FEE) == {
        LighterAccountTier.STANDARD: Decimal("0"),
        LighterAccountTier.PREMIUM: Decimal("0.00004"),
    }
    standard = Settings(_env_file=None)
    premium = Settings(_env_file=None, lighter_account_tier="premium")
    assert maker_fee(standard, VenueId.LIGHTER) == 0
    assert maker_fee(premium, VenueId.LIGHTER) == Decimal("0.00004")
    # Phase 4 (§10.14): in PAPER mode a venue with a paper venue charges its paper fee (the
    # base tier); in LIVE mode every other venue stays unknown until Phase 5 reads the account.
    live_standard = Settings(_env_file=None, trading_mode="live")
    live_premium = Settings(_env_file=None, trading_mode="live", lighter_account_tier="premium")
    assert maker_fee(live_standard, VenueId.LIGHTER) == 0
    assert maker_fee(live_premium, VenueId.LIGHTER) == Decimal("0.00004")
    assert maker_fee(standard, VenueId.HYPERLIQUID) == Decimal("0.00015")
    assert maker_fee(standard, VenueId.BINANCE) == Decimal("0.0002")
    for venue in VenueId:
        if venue != VenueId.LIGHTER:
            # Unknown without the account's keys (D-060): None, never a made-up zero.
            assert maker_fee(live_premium, venue) is None
            assert maker_fee(live_standard, venue) is None
            if venue not in (VenueId.HYPERLIQUID, VenueId.BINANCE):
                assert maker_fee(standard, venue) is None
    with pytest.raises(TypeError):
        LIGHTER_MAKER_FEE[LighterAccountTier.STANDARD] = Decimal(1)  # type: ignore[index]


# --------------------------------------------------------------------------- the REST budget


def test_the_budget_table() -> None:
    standard = REST_BUDGETS[LighterAccountTier.STANDARD]
    premium = REST_BUDGETS[LighterAccountTier.PREMIUM]
    # Half of each tier's limit (D-064): 30 of 60 requests; 12,000 of 24,000 weight, where
    # every market-data endpoint weighs 300 (40 requests a minute).
    assert (standard.limit, standard.request_weight, standard.unit) == (30, 1, "requests")
    assert (premium.limit, premium.request_weight, premium.unit) == (12000, 300, "weight")
    assert premium.limit // premium.request_weight == 40


def test_adapters_count_weight_by_default() -> None:
    assert VenueAdapter.rest_budget_unit == "weight"


@pytest.fixture
async def lighter() -> AsyncIterator[Any]:
    built: list[LighterAdapter] = []

    def _make(tier: str) -> LighterAdapter:
        transport = Transport(
            http=mock_http(
                {"GET /api/v1/orderBookDetails": fixture_text("lighter", "orderBookDetails.json")}
            ),
            ws_connect=FakeWsConnector(),
        )
        adapter = LighterAdapter(
            Settings(_env_file=None, lighter_account_tier=tier), transport=transport
        )
        built.append(adapter)
        return adapter

    yield _make
    for adapter in built:
        await adapter.close()


@pytest.mark.parametrize(
    ("tier", "limit", "after_one_call", "unit"),
    [("standard", 30, 29, "requests"), ("premium", 12000, 11700, "weight")],
)
async def test_lighters_budget_follows_the_tier(
    lighter: Any, tier: str, limit: int, after_one_call: int, unit: str
) -> None:
    adapter = lighter(tier)
    assert adapter.rest_budget_unit == unit
    budget = await adapter.get_rate_limit_budget()
    assert (budget.limit, budget.remaining, budget.window_seconds) == (limit, limit, 60)
    await adapter.get_markets()  # one market-data request (orderBookDetails)
    assert (await adapter.get_rate_limit_budget()).remaining == after_one_call
    # The unit is per instance: another tier's adapter is not affected.
    assert type(adapter).rest_budget_unit == "weight"
