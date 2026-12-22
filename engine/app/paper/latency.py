"""Simulated latency of paper order actions (Phase 4 contract §8.4, D-137).

Every paper action takes effect after a delay: ``base_ms`` (one way, ``PAPER_LATENCY_MS``,
default 50) plus what the venue itself adds:

| Venue            | Maker extra | Taker extra | Cancel extra | Source                          |
|------------------|-------------|-------------|--------------|---------------------------------|
| Lighter Standard | 0           | 300         | 300          | lighter.md "Speed bumps"        |
| Lighter Premium  | 0           | 140         | 0            | same                            |
| Hyperliquid      | 330         | 150         | 330          | hyperliquid.md "Optimizing ..." |
| Binance          | 0           | 0           | 0            |                                 |

Sources:
- docs/venues/lighter.md, the "Speed bumps" row of the Trading table: "Standard: taker 300 ms,
  maker (post-only) 0 ms, cancel/modify 300 ms. Premium: taker 140 ms, maker & cancel 0 ms."
- docs/venues/hyperliquid.md, "Optimizing latency" [S17], [S30]: "A cancel or ALO order can
  see ~380ms end-to-end latency" and "end-to-end latency has a median 0.2 seconds". With the
  default 50 ms base that is 50 + 330 for makers and cancels and 50 + 150 for takers.

These are SIMULATIONS, not measurements. ``PAPER_LATENCY_MS`` is a floor: do not set it below
half the venue's ping round trip measured from the VPS (System Monitoring, D-058), or paper
cancels will look faster than live ones can be.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from app.core.config import LighterAccountTier
from app.domain.enums import TimeInForce, VenueId

__all__ = ["PaperLatency", "paper_latency"]


@dataclass(frozen=True)
class PaperLatency:
    base_ms: int  # one way, every action
    maker_extra_ms: int  # post-only and GTC placements
    taker_extra_ms: int  # IOC placements
    cancel_extra_ms: int  # cancel_order and cancel_all

    def place_delay(self, time_in_force: TimeInForce) -> timedelta:
        """From acceptance to the moment a placement takes effect: activation for post-only
        and GTC, the taker walk for IOC (and FOK, which paper treats like IOC)."""
        extra = (
            self.taker_extra_ms
            if TimeInForce(time_in_force) in (TimeInForce.IOC, TimeInForce.FOK)
            else self.maker_extra_ms
        )
        return timedelta(milliseconds=self.base_ms + extra)

    @property
    def ack_delay(self) -> timedelta:
        """A cancel's acknowledgement returns after the one-way base latency."""
        return timedelta(milliseconds=self.base_ms)

    @property
    def cancel_delay(self) -> timedelta:
        """From acceptance to the moment a cancel takes effect (the order stays fillable
        meanwhile: 350 ms on Lighter Standard, 380 ms on Hyperliquid)."""
        return timedelta(milliseconds=self.base_ms + self.cancel_extra_ms)


# (maker extra, taker extra, cancel extra) in ms, per venue (Lighter per tier).
_LIGHTER_EXTRAS: dict[LighterAccountTier, tuple[int, int, int]] = {
    LighterAccountTier.STANDARD: (0, 300, 300),
    LighterAccountTier.PREMIUM: (0, 140, 0),
}
_EXTRAS: dict[VenueId, tuple[int, int, int]] = {
    VenueId.HYPERLIQUID: (330, 150, 330),
    VenueId.BINANCE: (0, 0, 0),
}


def paper_latency(
    venue: VenueId, *, base_ms: int, lighter_tier: LighterAccountTier
) -> PaperLatency:
    """The simulated delays of ``venue``. ValueError for a venue without a paper venue or a
    negative base."""
    if isinstance(base_ms, bool) or not isinstance(base_ms, int) or base_ms < 0:
        raise ValueError("base_ms must be a whole number of milliseconds, 0 or more")
    venue = VenueId(venue)
    if venue == VenueId.LIGHTER:
        maker, taker, cancel = _LIGHTER_EXTRAS[LighterAccountTier(lighter_tier)]
    elif venue in _EXTRAS:
        maker, taker, cancel = _EXTRAS[venue]
    else:
        raise ValueError(f"{venue.value} has no paper venue")
    return PaperLatency(
        base_ms=base_ms, maker_extra_ms=maker, taker_extra_ms=taker, cancel_extra_ms=cancel
    )
