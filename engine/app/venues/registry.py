"""The 7 supported venues, in registry order (the order of every venue list in the API and WS).

Each entry names the environment variables that hold that venue's credentials. Variable
names follow each venue's actual auth model (see docs/venues/<venue>.md). If one changes,
update ``.env.example``, ``Settings`` and this table together.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import SecretStr

from app.core.config import Settings
from app.domain.enums import MarketType, VenueId, VenueKind


@dataclass(frozen=True)
class VenueSpec:
    id: VenueId
    name: str
    kind: VenueKind
    products: tuple[MarketType, ...]
    key_env_vars: tuple[str, ...]
    market_data_phase: int
    # The phase in which trading arrives, or None when the venue has NO public trading API
    # (DECISIONS D-043): its adapter's trading and account methods raise NotSupportedError,
    # and the kill switch and reconciliation skip it.
    trading_phase: int | None

    @property
    def docs_path(self) -> str:
        return f"docs/venues/{self.id}.md"

    @property
    def has_trading_api(self) -> bool:
        return self.trading_phase is not None

    @property
    def keys_required(self) -> bool:
        return len(self.key_env_vars) > 0


_PERP_SPOT = (MarketType.PERP, MarketType.SPOT)
_PERP_ONLY = (MarketType.PERP,)

VENUES: tuple[VenueSpec, ...] = (
    VenueSpec(
        id=VenueId.HYPERLIQUID,
        name="Hyperliquid",
        kind=VenueKind.PERP_DEX,
        products=_PERP_SPOT,
        key_env_vars=("HYPERLIQUID_ACCOUNT_ADDRESS", "HYPERLIQUID_API_WALLET_PRIVATE_KEY"),
        market_data_phase=2,
        trading_phase=5,
    ),
    VenueSpec(
        id=VenueId.LIGHTER,
        name="Lighter",
        kind=VenueKind.PERP_DEX,
        products=_PERP_SPOT,
        key_env_vars=("LIGHTER_ACCOUNT_INDEX", "LIGHTER_API_KEY_INDEX", "LIGHTER_API_PRIVATE_KEY"),
        market_data_phase=2,
        trading_phase=5,
    ),
    VenueSpec(
        id=VenueId.VARIATIONAL,
        name="Variational",
        kind=VenueKind.PERP_DEX,
        products=_PERP_ONLY,
        # No public trading API as of 2026-10-09 (docs/venues/variational.md), so no keys and
        # no trading phase; revisit only when Variational publishes one.
        key_env_vars=(),
        market_data_phase=6,
        trading_phase=None,
    ),
    VenueSpec(
        id=VenueId.RISEX,
        name="RISEx",
        kind=VenueKind.PERP_DEX,
        products=_PERP_ONLY,
        # The signer (session) key, never the account wallet's own private key.
        key_env_vars=("RISEX_ACCOUNT_ADDRESS", "RISEX_SIGNER_PRIVATE_KEY"),
        market_data_phase=6,
        trading_phase=6,
    ),
    VenueSpec(
        id=VenueId.BINANCE,
        name="Binance",
        kind=VenueKind.CEX,
        products=_PERP_SPOT,
        key_env_vars=("BINANCE_API_KEY", "BINANCE_API_SECRET"),
        market_data_phase=2,
        trading_phase=6,
    ),
    VenueSpec(
        id=VenueId.OKX,
        name="OKX",
        kind=VenueKind.CEX,
        products=_PERP_SPOT,
        key_env_vars=("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"),
        market_data_phase=6,
        trading_phase=6,
    ),
    VenueSpec(
        id=VenueId.BYBIT,
        name="Bybit",
        kind=VenueKind.CEX,
        products=_PERP_SPOT,
        key_env_vars=("BYBIT_API_KEY", "BYBIT_API_SECRET"),
        market_data_phase=6,
        trading_phase=6,
    ),
)

_BY_ID: dict[VenueId, VenueSpec] = {spec.id: spec for spec in VENUES}


def get_venue(venue_id: VenueId) -> VenueSpec:
    return _BY_ID[VenueId(venue_id)]


def keys_configured(spec: VenueSpec, settings: Settings) -> bool:
    """True only if the venue needs keys and *every* one of its variables is non-empty.

    Returns a plain bool on purpose: callers (and the API) never see which variables are set,
    let alone their values.
    """
    if not spec.keys_required:
        return False
    for env_name in spec.key_env_vars:
        value = getattr(settings, env_name.lower(), None)
        if value is None:
            return False
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        if not raw.strip():
            return False
    return True
