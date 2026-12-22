"""Paper venue settings (Phase 4 contract §8.1) and the per-venue constants they use.

``PaperConfig`` holds the knobs of the simulation. ``from_settings`` reads the engine settings
``PAPER_STARTING_BALANCE``, ``PAPER_LATENCY_MS`` and ``PAPER_FEES`` (contract §10.1). Tests pass
shorter timings directly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal

from app.core.config import Settings
from app.domain.enums import MarketType, VenueId
from app.paper.fees import FeeRate, parse_paper_fees

__all__ = [
    "DEFAULT_LATENCY_MS",
    "PAPER_COLLATERAL",
    "PAPER_VENUES",
    "PER_KEY_QUEUE_VENUES",
    "SNAPSHOT_ONLY_BOOK_VENUES",
    "PaperConfig",
]

# The venues that have a paper venue in Phase 4.
PAPER_VENUES: tuple[VenueId, ...] = (VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE)

# Venues whose order book is a periodic SNAPSHOT, not a live diff stream: Hyperliquid's
# 20-level l2Book arrives about every 5 s (D-077). An IOC there walks the first book received
# after its effective time, never the stale one (§8.7, D-137).
SNAPSHOT_ONLY_BOOK_VENUES: frozenset[VenueId] = frozenset({VenueId.HYPERLIQUID})

# Venues that execute an API key's transactions strictly in the order they were sent: Lighter
# ("Queues are per API key, so a slow tx delays later ones on the same key", docs/venues/
# lighter.md "Speed bumps"; apidocs core-concepts). The plan is one API key per account, so a
# post-only sent right after a cancel or an IOC cannot take effect before that cancel or IOC
# (300 ms speed bump each on Standard), and paper must not let it.
PER_KEY_QUEUE_VENUES: frozenset[VenueId] = frozenset({VenueId.LIGHTER})

# PAPER_LATENCY_MS's default. A lower value is allowed but logged as a warning at start: paper
# cancels and maker activations would then look faster than live (latency.py).
DEFAULT_LATENCY_MS = 50

# The collateral assets every paper account starts with (PAPER_STARTING_BALANCE of each).
# Binance's spot and USD-M wallets share these balances here (on the venue they are separate;
# documented). USDC and USDT count 1:1 in equity (documented).
PAPER_COLLATERAL: Mapping[VenueId, tuple[str, ...]] = MappingProxyType(
    {
        VenueId.HYPERLIQUID: ("USDC",),
        VenueId.LIGHTER: ("USDC", "USDT"),
        VenueId.BINANCE: ("USDT", "USDC"),
    }
)

MIN_STARTING_BALANCE = Decimal("1")
MAX_STARTING_BALANCE = Decimal("10000000")


@dataclass(frozen=True)
class PaperConfig:
    starting_balance: Decimal = Decimal("10000")  # of each collateral asset
    latency_ms: int = DEFAULT_LATENCY_MS  # one-way latency of every action (PAPER_LATENCY_MS)
    fee_overrides: Mapping[tuple[VenueId, MarketType], FeeRate] = field(
        default_factory=lambda: MappingProxyType({})
    )
    print_margin_ms: int = 100  # §8.6: a print counts only this long after the order went live
    fresh_book_s: float = 1.0  # §8.6: an initial queue needs a book at most this old
    # §8.7: what a taker walk took stays taken while books show its level; a level beyond the
    # books' depth is forgotten this long after a book last showed it (impact.py).
    impact_memory_s: float = 10.0
    snapshot_wait_s: float = 8.0  # §8.7: snapshot-only venues wait this long for a fresh book
    prints_kept: int = 500  # prints remembered since the latest book, per market
    queue_capacity: int = 10_000  # §8.3: the worker's input queue; an overflow halts the venue
    reload_after_halt_s: float = 5.0  # §8.3: first reload attempt after a halt
    reload_retry_s: float = 30.0  # then every this long until it works
    funding_job_s: float = 5.0  # §8.11: how often funding times are checked
    match_mode: Literal["queue", "touch"] = "queue"  # "touch" only for the honesty comparison

    def __post_init__(self) -> None:
        if not isinstance(self.starting_balance, Decimal) or not self.starting_balance.is_finite():
            raise TypeError("starting_balance must be a finite Decimal")
        if not MIN_STARTING_BALANCE <= self.starting_balance <= MAX_STARTING_BALANCE:
            raise ValueError("starting_balance must be 1 to 10,000,000")
        if isinstance(self.latency_ms, bool) or not 0 <= self.latency_ms <= 5000:
            raise ValueError("latency_ms must be 0 to 5000")
        if self.match_mode not in ("queue", "touch"):
            raise ValueError("match_mode must be 'queue' or 'touch'")
        for name in ("queue_capacity", "prints_kept"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")
        # A plain dict passed in is frozen too, so a shared config can never change under us.
        object.__setattr__(self, "fee_overrides", MappingProxyType(dict(self.fee_overrides)))

    @classmethod
    def from_settings(cls, settings: Settings) -> PaperConfig:
        """The configuration from the engine settings.

        ``PAPER_STARTING_BALANCE``, ``PAPER_LATENCY_MS`` and ``PAPER_FEES`` are added to the
        settings by the control layer (contract §10.1); a settings object without them gets
        the defaults (10000, 50 ms, no override)."""
        balance: Any = getattr(settings, "paper_starting_balance", None)
        latency: Any = getattr(settings, "paper_latency_ms", None)
        fees: Any = getattr(settings, "paper_fees", None)
        overrides: Mapping[tuple[VenueId, MarketType], FeeRate] = (
            dict(fees) if isinstance(fees, Mapping) else parse_paper_fees(str(fees or ""))
        )
        return cls(
            starting_balance=Decimal(str(balance)) if balance is not None else Decimal("10000"),
            latency_ms=int(latency) if latency is not None else DEFAULT_LATENCY_MS,
            fee_overrides=overrides,
        )
