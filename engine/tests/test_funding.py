"""The funding-unit table and the gate strategy code must use (D-040, D-059)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import VenueId
from app.domain.funding import (
    FUNDING_UNIT_CONFIRMED,
    FundingUnitUnverified,
    funding_unit_confirmed,
    require_confirmed_funding,
)
from app.domain.models import FundingRate

TS = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)


def _rate(venue: VenueId) -> FundingRate:
    return FundingRate(
        venue=venue,
        symbol="SOL-PERP",
        rate=Decimal("0.0000125"),
        interval_hours=1,
        ts=TS,
        unit_confirmed=funding_unit_confirmed(venue),
    )


def test_the_table_covers_every_venue_and_is_read_only() -> None:
    assert isinstance(FUNDING_UNIT_CONFIRMED, Mapping)
    assert set(FUNDING_UNIT_CONFIRMED) == set(VenueId)
    assert dict(FUNDING_UNIT_CONFIRMED) == {
        VenueId.HYPERLIQUID: False,
        VenueId.LIGHTER: False,
        VenueId.VARIATIONAL: False,
        VenueId.RISEX: False,
        VenueId.BINANCE: True,
        VenueId.OKX: False,
        VenueId.BYBIT: False,
    }
    with pytest.raises(TypeError):
        FUNDING_UNIT_CONFIRMED[VenueId.LIGHTER] = True  # type: ignore[index]


@pytest.mark.parametrize("venue", list(VenueId))
def test_require_confirmed_funding(venue: VenueId) -> None:
    rate = _rate(venue)
    if FUNDING_UNIT_CONFIRMED[venue]:
        assert require_confirmed_funding(rate) == Decimal("0.0000125")
        return
    with pytest.raises(FundingUnitUnverified) as exc:
        require_confirmed_funding(rate)
    assert str(exc.value) == (
        f"{venue.value} funding is display-only: its unit is not confirmed yet "
        "(DECISIONS D-040, D-059)"
    )
    assert isinstance(exc.value, ValueError)


def test_a_model_built_without_validation_cannot_pass_the_gate() -> None:
    # model_construct skips the validators: the gate re-checks the table itself.
    forged = FundingRate.model_construct(
        venue=VenueId.LIGHTER,
        symbol="SOL-PERP",
        rate=Decimal("0.0001"),
        interval_hours=1,
        ts=TS,
        unit_confirmed=True,
    )
    with pytest.raises(FundingUnitUnverified):
        require_confirmed_funding(forged)
    truthy = FundingRate.model_construct(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        rate=Decimal("0.0001"),
        interval_hours=8,
        ts=TS,
        unit_confirmed=1,
    )
    with pytest.raises(FundingUnitUnverified):
        require_confirmed_funding(truthy)
