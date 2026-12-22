"""Take-profit prices (Phase 4 contract §9.6, D-136).

A take-profit (a post-only sell) rests at the HIGHEST of three prices:

1. the rung's own ``tp_price`` from the ladder (Phase 3 §7.3): its bid price plus the
   take-profit, rounded up to the tick. For a rung's own lots this is exactly what the editor
   previewed;
2. the **post-only floor**: strictly above the best bid (plus the post-only cushion), so the
   order can never cross and be refused. With a cushion of 0 the old floor equalled the best
   bid, the risk check refused it, and the rung retried for ever with inventory and no exit;
3. the **lot floor**, only for lots bought ABOVE the rung's own price (dust re-tagged to a new
   ladder after a range move, an adopted position): their break-even after the sell's maker
   fee, plus the take-profit. Without it such lots could be sold several percent below cost
   and counted as completed cycles.

Every operation runs in the grid context (50 digits, half-even) in the written order, and
every price is rounded UP to the tick with the "computed" helper (these prices come out of the
engine's own Decimal maths, D-105).
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from app.core.money import computed_price_step_at, round_computed_price_to_tick
from app.domain.enums import RoundingMode
from app.domain.models import MarketMeta
from app.grid.numeric import BPS, grid_context, snap
from app.strategies.grid.inventory import Lot

__all__ = ["lot_floor", "post_only_floor", "tp_order_price"]

ONE = Decimal(1)
ZERO = Decimal(0)


def _round_up(raw: Decimal, meta: MarketMeta) -> Decimal:
    return round_computed_price_to_tick(
        raw, meta.tick_size, RoundingMode.UP, max_sig_figs=meta.max_price_sig_figs
    )


def post_only_floor(best_bid: Decimal, cushion_bps: Decimal, meta: MarketMeta) -> Decimal:
    """The lowest price a post-only sell may rest at: ALWAYS strictly above ``best_bid``.

    ``a`` = the bid plus the cushion, rounded up; ``b`` = one price step above the bid (the
    step that applies at the bid, Hyperliquid's significant figures included). The answer is
    ``max(a, b)``, so a cushion of 0 still gives a price above the bid."""
    with grid_context():
        f = cushion_bps / BPS
        k = ONE + f
        raw = best_bid * k
        a = _round_up(snap(raw), meta)
        step = computed_price_step_at(best_bid, meta.tick_size, meta.max_price_sig_figs)
        above = best_bid + step
        b = _round_up(above, meta)
        return max(a, b)


def lot_floor(
    lots: Sequence[Lot],
    rung_price: Decimal,
    take_profit_bps: Decimal,
    maker_fee: Decimal,
    meta: MarketMeta,
) -> Decimal | None:
    """The take-profit floor for the rung's open ``lots`` when any was bought above
    ``rung_price``; None when every open lot was bought at or below it (the rung's own bids).

    Over ALL the rung's open lots: ``cost = Σ price × qty_open + Σ fee_open``, the break-even
    after the sell's maker fee ``be = cost ÷ (Σ qty_open × (1 − maker_fee))``, then
    ``be × (1 + take_profit)`` rounded up to the tick."""
    open_lots = [lot for lot in lots if lot.qty_open > 0]
    if not open_lots or all(lot.price <= rung_price for lot in open_lots):
        return None
    with grid_context():
        cost = ZERO
        for lot in open_lots:
            piece = lot.price * lot.qty_open
            cost = cost + piece
        for lot in open_lots:
            cost = cost + lot.fee_open
        qty = ZERO
        for lot in open_lots:
            qty = qty + lot.qty_open
        keep = ONE - maker_fee
        den = qty * keep
        be = cost / den
        f = take_profit_bps / BPS
        tf = ONE + f
        raw = be * tf
        return _round_up(snap(raw), meta)


def tp_order_price(
    rung_tp: Decimal,
    floor_from_lots: Decimal | None,
    bid_estimate: Decimal | None,
    cushion_bps: Decimal,
    meta: MarketMeta,
) -> Decimal:
    """The take-profit's order price: the highest of the rung's ``tp_price``, the lot floor
    (when not None) and the post-only floor above ``bid_estimate`` (when not None).

    ``bid_estimate`` is ``best_opposite_estimate(SELL, book, prints since the book)``: the best
    bid raised by any taker-sell print since that book (a slow book cannot hide a higher bid)."""
    price = rung_tp
    if floor_from_lots is not None and floor_from_lots > price:
        price = floor_from_lots
    if bid_estimate is not None:
        floor = post_only_floor(bid_estimate, cushion_bps, meta)
        if floor > price:
            price = floor
    return price
