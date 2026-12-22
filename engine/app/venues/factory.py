"""The adapter factory: which class serves each venue, and building one per (venue, account).

Phase 2: Hyperliquid, Lighter and Binance get their read-only market data adapters; the other
four venues keep their stubs until Phase 6. Building does no I/O, and NO adapter built here gets
a trading permit, so every ``place_order`` is refused with
``OrderRejectedLocally([MSG_TRADING_NOT_ENABLED])`` before anything else runs. Phase 4 trades
on paper only: the engine's ``PaperPermit`` goes to the simulated adapters of ``app.paper``
(never to these), and the base-class gate refuses it on any adapter that is not simulated.

    adapters = build_adapters(settings)                       # the real network
    adapters = build_adapters(settings, transport=fakes)      # tests: recorded responses
    adapters[(VenueId.LIGHTER, "main")].health()
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from app.core.config import Settings
from app.domain.enums import VenueId
from app.venues.base import MAIN_ACCOUNT, AdapterKey, VenueAdapter
from app.venues.binance import BinanceAdapter
from app.venues.common.transport import Transport
from app.venues.hyperliquid import HyperliquidAdapter
from app.venues.lighter import LighterAdapter
from app.venues.registry import VENUES
from app.venues.stubs import BybitStub, OkxStub, RisexStub, VariationalStub

ADAPTER_CLASSES: Mapping[VenueId, type[VenueAdapter]] = MappingProxyType(
    {
        VenueId.HYPERLIQUID: HyperliquidAdapter,
        VenueId.LIGHTER: LighterAdapter,
        VenueId.VARIATIONAL: VariationalStub,
        VenueId.RISEX: RisexStub,
        VenueId.BINANCE: BinanceAdapter,
        VenueId.OKX: OkxStub,
        VenueId.BYBIT: BybitStub,
    }
)


def build_adapters(
    settings: Settings, *, transport: Transport | None = None
) -> dict[AdapterKey, VenueAdapter]:
    """One adapter per venue for the ``main`` account, in registry order, with no trading
    permit and no I/O.

    Settings hold one credential set per venue, which is the ``main`` account's; more
    accounts per venue arrive in Phase 5 (D-025). Market data runs on these ``main`` adapters
    only (D-057).
    """
    return {
        (spec.id, MAIN_ACCOUNT): ADAPTER_CLASSES[spec.id](
            settings, MAIN_ACCOUNT, transport=transport
        )
        for spec in VENUES
    }
