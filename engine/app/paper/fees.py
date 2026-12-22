"""Paper fees per venue and account tier (Phase 4 contract §8.9, D-108).

A paper fill pays the venue's BASE-TIER fee, never zero: a zero fee would hide exactly the
cost the take-profit check (D-095) protects against. The defaults:

| Venue        | Market      | Maker    | Taker    | Source                                       |
|--------------|-------------|----------|----------|----------------------------------------------|
| Hyperliquid  | perp        | 0.00015  | 0.00045  | base tier, docs/venues/hyperliquid.md "Fees"  |
| Hyperliquid  | spot        | 0.0004   | 0.0007   | same                                         |
| Lighter Std  | perp, spot  | 0        | 0        | docs/venues/lighter.md "Fees"                |
| Lighter Prem | perp, spot  | 0.00004  | 0.00028  | undiscounted (no LIT staking assumed)        |
| Binance      | perp        | 0.0002   | 0.0005   | planning default, docs/venues/binance.md     |
| Binance      | spot        | 0.001    | 0.001    | Regular User                                 |

``PAPER_FEES`` overrides them: a comma list of ``venue:market_type=maker_bps/taker_bps``, e.g.
``hyperliquid:perp=1.2/4.0,binance:spot=7.5/7.5``. An override BELOW the default is flagged
(``below_default``) and logged once at startup, because it makes paper PnL look better than
live. Fees are charged in the market's quote asset only (spot quote, perp settle coin); Binance
spot's default base-asset fee is a Phase 6 concern (documented).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from app.core.config import LighterAccountTier, Settings
from app.domain.enums import MarketType, VenueId
from app.domain.models import MAX_FEE, MIN_MAKER_FEE, MIN_TAKER_FEE
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_PAPER_FEES",
    "LIGHTER_PAPER_FEES",
    "PAPER_FEE_VENUES",
    "FeeRate",
    "PaperFeeRow",
    "default_paper_fee",
    "log_fee_overrides",
    "paper_fee",
    "paper_fee_table",
    "parse_paper_fees",
]

BPS = Decimal("10000")


@dataclass(frozen=True)
class FeeRate:
    """Fee rates as FRACTIONS of the order value (0.00015 = 1.5 bps); a negative maker rate is
    a rebate. Bounded like ``MarketMeta`` fees: maker -0.001..0.005, taker 0..0.005."""

    maker: Decimal
    taker: Decimal

    def __post_init__(self) -> None:
        for name, value in (("maker", self.maker), ("taker", self.taker)):
            if not isinstance(value, Decimal) or not value.is_finite():
                raise TypeError(f"{name} fee must be a finite Decimal")
        if not MIN_MAKER_FEE <= self.maker <= MAX_FEE:
            raise ValueError(f"maker fee {self.maker} is outside {MIN_MAKER_FEE}..{MAX_FEE}")
        if not MIN_TAKER_FEE <= self.taker <= MAX_FEE:
            raise ValueError(f"taker fee {self.taker} is outside {MIN_TAKER_FEE}..{MAX_FEE}")


# The venues that have a paper venue in Phase 4.
PAPER_FEE_VENUES: tuple[VenueId, ...] = (VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE)

# Lighter's fee depends on the account tier (docs/venues/lighter.md "Fees"; D-078): the same
# for perps and spot.
LIGHTER_PAPER_FEES: Mapping[LighterAccountTier, FeeRate] = MappingProxyType(
    {
        LighterAccountTier.STANDARD: FeeRate(maker=Decimal("0"), taker=Decimal("0")),
        LighterAccountTier.PREMIUM: FeeRate(maker=Decimal("0.00004"), taker=Decimal("0.00028")),
    }
)

# Base-tier defaults by (venue, market type). Lighter's entries are the Standard tier; use
# ``paper_fee`` / ``default_paper_fee``, which pick Lighter's row by the configured tier.
DEFAULT_PAPER_FEES: Mapping[tuple[VenueId, MarketType], FeeRate] = MappingProxyType(
    {
        (VenueId.HYPERLIQUID, MarketType.PERP): FeeRate(Decimal("0.00015"), Decimal("0.00045")),
        (VenueId.HYPERLIQUID, MarketType.SPOT): FeeRate(Decimal("0.0004"), Decimal("0.0007")),
        (VenueId.LIGHTER, MarketType.PERP): LIGHTER_PAPER_FEES[LighterAccountTier.STANDARD],
        (VenueId.LIGHTER, MarketType.SPOT): LIGHTER_PAPER_FEES[LighterAccountTier.STANDARD],
        (VenueId.BINANCE, MarketType.PERP): FeeRate(Decimal("0.0002"), Decimal("0.0005")),
        (VenueId.BINANCE, MarketType.SPOT): FeeRate(Decimal("0.001"), Decimal("0.001")),
    }
)


def default_paper_fee(
    venue: VenueId, market_type: MarketType, *, lighter_tier: LighterAccountTier
) -> FeeRate:
    """The base-tier fee of (venue, market type), before any override. ValueError for a
    venue without a paper venue."""
    venue, market_type = VenueId(venue), MarketType(market_type)
    if venue == VenueId.LIGHTER:
        return LIGHTER_PAPER_FEES[LighterAccountTier(lighter_tier)]
    try:
        return DEFAULT_PAPER_FEES[(venue, market_type)]
    except KeyError:
        raise ValueError(f"{venue.value} has no paper fees") from None


def paper_fee(
    venue: VenueId,
    market_type: MarketType,
    *,
    lighter_tier: LighterAccountTier,
    overrides: Mapping[tuple[VenueId, MarketType], FeeRate],
) -> FeeRate:
    """The fee a paper fill pays: the ``PAPER_FEES`` override when there is one (Lighter's
    applies whatever the tier), else the base-tier default."""
    key = (VenueId(venue), MarketType(market_type))
    override = overrides.get(key)
    if override is not None:
        return override
    return default_paper_fee(key[0], key[1], lighter_tier=lighter_tier)


# --------------------------------------------------------------------------- PAPER_FEES

MSG_FORMAT = "use venue:market_type=maker/taker in bps, e.g. hyperliquid:perp=1.5/4.5"
MSG_UNKNOWN_VENUE = (
    "PAPER_FEES names a venue without a paper venue: use hyperliquid, lighter or binance"
)
MSG_UNKNOWN_MARKET_TYPE = "PAPER_FEES names an unknown market type: use perp or spot"
MSG_OUT_OF_BOUNDS = "PAPER_FEES has a fee out of bounds: maker -10 to 50 bps, taker 0 to 50 bps"
MSG_DUPLICATE = "PAPER_FEES lists the same venue and market type twice"

# One entry: venue:market_type=maker/taker, bps with at most 4 decimals. A sign is read here and
# judged by the bounds (a maker rebate is allowed, a negative taker fee is not).
_ENTRY_RE = re.compile(
    r"([a-z]+):([a-z]+)=(-?[0-9]{1,4}(?:\.[0-9]{1,4})?)/(-?[0-9]{1,4}(?:\.[0-9]{1,4})?)",
    re.ASCII,
)


def parse_paper_fees(text: str) -> dict[tuple[VenueId, MarketType], FeeRate]:
    """Parse ``PAPER_FEES``. Blank means no override.

    Raises ValueError with a fixed message that never echoes the text (settings errors never
    echo values): a malformed entry, a venue without a paper venue, an unknown market type, a
    fee out of bounds, or the same (venue, market type) twice."""
    if not isinstance(text, str):
        raise ValueError(MSG_FORMAT)
    result: dict[tuple[VenueId, MarketType], FeeRate] = {}
    stripped = text.strip()
    if not stripped:
        return result
    for raw in stripped.split(","):
        entry = raw.strip().lower()
        match = _ENTRY_RE.fullmatch(entry)
        if match is None:
            raise ValueError(MSG_FORMAT)
        venue_text, type_text, maker_text, taker_text = match.groups()
        try:
            venue = VenueId(venue_text)
        except ValueError:
            raise ValueError(MSG_UNKNOWN_VENUE) from None
        if venue not in PAPER_FEE_VENUES:
            raise ValueError(MSG_UNKNOWN_VENUE)
        try:
            market_type = MarketType(type_text)
        except ValueError:
            raise ValueError(MSG_UNKNOWN_MARKET_TYPE) from None
        if (venue, market_type) in result:
            raise ValueError(MSG_DUPLICATE)
        try:
            rate = FeeRate(maker=Decimal(maker_text) / BPS, taker=Decimal(taker_text) / BPS)
        except ValueError:
            raise ValueError(MSG_OUT_OF_BOUNDS) from None
        result[(venue, market_type)] = rate
    return result


# --------------------------------------------------------------------------- the fee table


@dataclass(frozen=True)
class PaperFeeRow:
    """One row of the paper fee table shown in ``/api/engine`` and on the dashboard."""

    venue: VenueId
    market_type: MarketType
    maker: Decimal  # fractions
    taker: Decimal
    overridden: bool
    below_default: bool


def _settings_overrides(settings: Settings) -> dict[tuple[VenueId, MarketType], FeeRate]:
    """``PAPER_FEES`` from the settings. The setting arrives with CONTROL's settings change
    (§10.1); until then (or when blank) there is no override."""
    raw: Any = getattr(settings, "paper_fees", "") or ""
    if isinstance(raw, Mapping):  # a settings object that already parsed it
        return dict(raw)
    return parse_paper_fees(str(raw))


def paper_fee_table(settings: Settings) -> list[PaperFeeRow]:
    """Every (venue, market type) the paper venues trade, with the fee they pay and whether
    it is an override (and below the base tier)."""
    tier = settings.lighter_account_tier
    overrides = _settings_overrides(settings)
    rows: list[PaperFeeRow] = []
    for venue in PAPER_FEE_VENUES:
        for market_type in (MarketType.PERP, MarketType.SPOT):
            default = default_paper_fee(venue, market_type, lighter_tier=tier)
            rate = overrides.get((venue, market_type), default)
            overridden = (venue, market_type) in overrides
            rows.append(
                PaperFeeRow(
                    venue=venue,
                    market_type=market_type,
                    maker=rate.maker,
                    taker=rate.taker,
                    overridden=overridden,
                    below_default=overridden
                    and (rate.maker < default.maker or rate.taker < default.taker),
                )
            )
    return rows


def _bps(value: Decimal) -> str:
    return format((value * BPS).normalize(), "f")


def log_fee_overrides(settings: Settings, log: logging.Logger = logger) -> list[str]:
    """Log one warning per override below its base tier (once, at startup). Returns the
    messages (for tests)."""
    tier = settings.lighter_account_tier
    messages: list[str] = []
    for row in paper_fee_table(settings):
        if not row.below_default:
            continue
        default = default_paper_fee(row.venue, row.market_type, lighter_tier=tier)
        message = (
            f"PAPER_FEES sets {get_venue(row.venue).name} {row.market_type.value} below its "
            f"base tier ({_bps(row.maker)}/{_bps(row.taker)} bps against "
            f"{_bps(default.maker)}/{_bps(default.taker)} bps): paper PnL will look better "
            "than live."
        )
        log.warning(message)
        messages.append(message)
    return messages
