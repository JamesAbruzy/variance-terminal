"""The arm check: may this grid trade now? (Phase 4 contract §9.12, D-095, D-110)

It runs when a grid is switched on (whether or not the engine is armed) and again for every
switched-on grid when the engine is armed. A grid that fails it is refused (switching on) or
goes to ERROR (arming): it never trades on a check it did not pass.

Every reason is collected, in this order (the operator sees them all at once):

1. the engine is not in PAPER mode;
2. this engine does not hold the trading lease;
3. the market's rules cannot be read (the market data hub's own message);
4. there is no paper account for the grid's venue and account;
5. the account is not ``main`` (sub-accounts arrive in Phase 5);
6. another switched-on grid already trades this market (spot: this base asset) on this
   account (D-110): positions are per account, so two grids could not tell whose fill is whose;
7. the preview's ERROR issues, with the account's fee AT THIS MOMENT (this is where a
   take-profit that does not cover the maker fee refuses to arm, D-095), returned as
   ``issues``;
8. the maker fee is unknown (never in PAPER mode: the paper fee is the account's fee);
9. a rung's order would be larger than ``RISK_MAX_ORDER_NOTIONAL_USD``;
10. the paper account cannot pay for the bids (``total_usd`` minus what is already held),
    counting what the grid's own accepted bids already reserve as its own (they rest across
    a restart, D-103: arming again must not refuse a grid for money its own bids hold).

Warnings never refuse: leverage above 1 on a perp (paper reserves margin at 1x and never
liquidates), and a ``PAPER_FEES`` override below the venue's base tier for this market.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from app.core.config import LighterAccountTier
from app.domain.enums import MarketType, TradingMode, VenueId
from app.domain.models import MarketMeta
from app.domain.symbols import parse_symbol
from app.grid.config import GridConfig
from app.grid.maths import Issue, blocking_issues, build_ladder, preview_from_ladder
from app.grid.numeric import canon, fixed2
from app.paper.fees import PaperFeeRow, default_paper_fee
from app.strategies.grid.status import RunnerMode
from app.venues.registry import get_venue

__all__ = [
    "MSG_LEASE",
    "MSG_LIVE_MODE",
    "MSG_MAIN_ONLY",
    "ArmCheckInputs",
    "EnableResult",
    "arm_check",
]

MSG_LIVE_MODE = "Grids run on paper only in this version (TRADING_MODE=paper)."
MSG_LEASE = (
    "This engine does not hold the trading lease (another engine is running on this database)."
)
MSG_MAIN_ONLY = "Only the main account exists until Phase 5."
BPS = Decimal(10000)


@dataclass(frozen=True)
class EnableResult:
    """The answer of ``enable`` / ``arm_check`` / an activation (§9.2)."""

    ok: bool
    mode: RunnerMode | None
    reasons: tuple[str, ...] = ()
    issues: tuple[Issue, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ArmCheckInputs:
    grid_id: int
    config: GridConfig  # the grid's config as it trades (a dynamic grid: its moved range)
    trading_mode: TradingMode
    lease_held: bool
    meta: MarketMeta | None  # None when the hub refused (meta_error says why)
    meta_error: str | None
    has_paper_adapter: bool
    # Every OTHER switched-on grid: (id, its config).
    other_enabled: Sequence[tuple[int, GridConfig]]
    venue_order_cap: int | None
    maker_fee: Decimal | None
    max_order_notional: Decimal  # RISK_MAX_ORDER_NOTIONAL_USD
    held_cost: Decimal  # what the grid's open lots cost (the bids need total_usd minus this)
    available: Decimal | None  # the paper account's available quote asset; None = unknown
    fee_rows: Sequence[PaperFeeRow] = field(default_factory=tuple)
    lighter_tier: LighterAccountTier = LighterAccountTier.STANDARD
    # What the grid's OWN bids the venue has accepted already hold (price x remaining): money
    # the bids need that is no longer "available", because the grid's own bids reserved it.
    own_bids_reserved: Decimal = Decimal(0)


def _venue(venue: VenueId) -> str:
    return get_venue(VenueId(venue)).name


def _base(config: GridConfig) -> str:
    return parse_symbol(config.symbol).base


def _clashes(inputs: ArmCheckInputs) -> list[str]:
    """D-110: one switched-on grid per (venue, account, market), and for spot per (venue,
    account, base asset) across every spot market of that base."""
    config = inputs.config
    reasons: list[str] = []
    for other_id, other in inputs.other_enabled:
        if other.venue != config.venue or other.account != config.account:
            continue
        if config.market_type == MarketType.SPOT:
            same = other.market_type == MarketType.SPOT and _base(other) == _base(config)
            if same:
                reasons.append(
                    f"Grid {other_id} already trades {_base(config)} spot on "
                    f"{_venue(config.venue)} with account {config.account}: one switched-on grid "
                    "per market and account until per-grid sub-accounts (Phase 5)."
                )
        elif other.symbol == config.symbol:
            reasons.append(
                f"Grid {other_id} already trades {config.symbol} on {_venue(config.venue)} with "
                f"account {config.account}: one switched-on grid per market and account until "
                "per-grid sub-accounts (Phase 5)."
            )
    return reasons


def _bps(value: Decimal) -> str:
    return canon(value * BPS)


def _fee_warning(inputs: ArmCheckInputs) -> str | None:
    config = inputs.config
    for row in inputs.fee_rows:
        if row.venue != config.venue or row.market_type != config.market_type:
            continue
        if not row.below_default:
            return None
        default = default_paper_fee(row.venue, row.market_type, lighter_tier=inputs.lighter_tier)
        return (
            f"PAPER_FEES sets {_venue(row.venue)} {row.market_type.value} below its base tier "
            f"({_bps(row.maker)}/{_bps(row.taker)} bps against {_bps(default.maker)}/"
            f"{_bps(default.taker)} bps): paper PnL will look better than live."
        )
    return None


def arm_check(inputs: ArmCheckInputs) -> EnableResult:
    """Every reason this grid may not trade now, its preview's error issues and its warnings
    (see the module docstring). ``ok`` only when there is no reason and no error issue."""
    config = inputs.config
    venue_name = _venue(config.venue)
    reasons: list[str] = []
    issues: tuple[Issue, ...] = ()
    warnings: list[str] = []

    if inputs.trading_mode != TradingMode.PAPER:  # 1
        reasons.append(MSG_LIVE_MODE)
    if not inputs.lease_held:  # 2
        reasons.append(MSG_LEASE)
    meta = inputs.meta
    if meta is None:  # 3
        reasons.append(inputs.meta_error or f"{config.symbol} on {venue_name} is not available.")
    if not inputs.has_paper_adapter:  # 4
        reasons.append(f"No paper account for {venue_name} {config.account}.")
    if config.account != "main":  # 5
        reasons.append(MSG_MAIN_ONLY)
    reasons.extend(_clashes(inputs))  # 6

    if meta is not None:
        ladder = build_ladder(config, meta, inputs.venue_order_cap, inputs.maker_fee)
        preview = preview_from_ladder(ladder, None, None)
        issues = tuple(blocking_issues(preview))  # 7
        if inputs.maker_fee is None:  # 8
            reasons.append(
                f"{venue_name}'s maker fee for this account is unknown, so the take-profit "
                "cannot be checked."
            )
        for rung in ladder.rungs:  # 9
            if rung.notional > inputs.max_order_notional:
                reasons.append(
                    f"Rung {rung.index + 1} is a ${fixed2(rung.notional)} order, above "
                    f"RISK_MAX_ORDER_NOTIONAL_USD (${canon(inputs.max_order_notional)})."
                )
        needed = config.total_usd - inputs.held_cost  # 10
        if needed > 0:
            own = inputs.own_bids_reserved if inputs.own_bids_reserved > 0 else Decimal(0)
            if inputs.available is None:
                reasons.append(
                    f"Grid {inputs.grid_id} needs ${fixed2(needed)} of {meta.quote} for its "
                    f"bids, but the paper account's available {meta.quote} is unknown."
                )
            elif needed > inputs.available + own:
                held_by_bids = (
                    f" (plus ${fixed2(own)} its own resting bids already hold)" if own > 0 else ""
                )
                reasons.append(
                    f"Grid {inputs.grid_id} needs ${fixed2(needed)} of {meta.quote} for its "
                    f"bids, but the paper account has ${fixed2(inputs.available)} available"
                    f"{held_by_bids}."
                )
    elif inputs.maker_fee is None:
        reasons.append(
            f"{venue_name}'s maker fee for this account is unknown, so the take-profit "
            "cannot be checked."
        )

    if config.market_type == MarketType.PERP and config.leverage > 1:
        warnings.append(
            f"Paper reserves margin at 1x and never liquidates: the {config.leverage}x leverage "
            "is stored but not simulated."
        )
    fee_warning = _fee_warning(inputs)
    if fee_warning is not None:
        warnings.append(fee_warning)
    ok = not reasons and not issues
    return EnableResult(
        ok=ok, mode=None, reasons=tuple(reasons), issues=issues, warnings=tuple(warnings)
    )
