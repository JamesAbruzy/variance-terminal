"""GET /api/venues: the 7 venues, what their adapter can do, and whether keys are set.

Only a yes/no ``keys_configured`` leaves the server: never key values, partial values or
the names of the variables that are set. ``account_tier``, ``max_open_orders_per_market`` and
``maker_fee`` come from settings (Lighter's tier, D-078), never from the venue. In PAPER mode
the maker fee is the paper fee of each market type (``maker_fee_by_type``, §10.14).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.api.schemas import ErrorEnvelope, MakerFeeByType, VenueInfo
from app.auth.deps import require_session
from app.core.config import LighterAccountTier
from app.domain.enums import MarketType
from app.venues.base import MAIN_ACCOUNT
from app.venues.limits import account_tier, maker_fee, max_open_orders_per_market
from app.venues.registry import VENUES, keys_configured

router = APIRouter(prefix="/api", tags=["venues"], dependencies=[Depends(require_session)])


@router.get("/venues", response_model=list[VenueInfo], responses={401: {"model": ErrorEnvelope}})
async def list_venues(request: Request) -> list[VenueInfo]:
    settings = request.app.state.settings
    adapters = request.app.state.adapters
    return [
        VenueInfo(
            id=spec.id,
            name=spec.name,
            kind=spec.kind,
            products=list(spec.products),
            adapter=adapters[(spec.id, MAIN_ACCOUNT)].status,
            keys_required=spec.keys_required,
            keys_configured=keys_configured(spec, settings),
            docs=spec.docs_path,
            market_data_phase=spec.market_data_phase,
            trading_phase=spec.trading_phase,
            account_tier=_tier_text(account_tier(settings, spec.id)),
            max_open_orders_per_market=max_open_orders_per_market(settings, spec.id),
            maker_fee=maker_fee(settings, spec.id, MarketType.PERP),
            maker_fee_by_type=MakerFeeByType(
                perp=maker_fee(settings, spec.id, MarketType.PERP),
                spot=maker_fee(settings, spec.id, MarketType.SPOT),
            ),
        )
        for spec in VENUES
    ]


def _tier_text(tier: LighterAccountTier | None) -> str | None:
    # The plain value ("standard"), so the response model gets a string, not the enum.
    return None if tier is None else tier.value
