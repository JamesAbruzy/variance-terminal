"""A grid's inventory: lots, FIFO sells, realised and unrealised PnL (Phase 4 contract §9.7,
D-113, D-135).

Every bid fill opens a **lot** on its rung: the quantity bought, at what price, and the buy fee
paid for it. A take-profit fill consumes the open lots of ITS rung, oldest first; a stop-exit
fill consumes every open lot of the grid, oldest first. So each rung's inventory stays exact,
and a take-profit can never sell another rung's lots.

Each lot carries ``fee_open``: the part of its buy fee not yet charged to a sale. A sale takes
a pro-rata piece of it (``app.core.precision.pro_rata``: the pieces add up exactly to the
fee), so

    realised   = proceeds − cost of the lots sold − their buy fees − the sell fee
    unrealised = Σ qty_open × (price now − lot price) − Σ fee_open

and realised + unrealised always equals what the paper ledger says (the tie-out invariant,
within the precision policy's roundings). The buy fees of held lots are a cost NOW, not only
when sold: leaving them out of unrealised PnL overstated the grid against the ledger.

Pure functions, no I/O: the runner applies their results to the database in one transaction
per fill (``store``) and only then to its memory.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, Inexact, localcontext

from app.core.precision import pro_rata, signed_amount
from app.domain.enums import Side
from app.grid.numeric import grid_context
from app.orders.records import FillRecord
from app.orders.types import OrderPurpose

__all__ = [
    "Insufficient",
    "Lot",
    "SellResult",
    "apply_buy",
    "apply_sell",
    "avg_entry",
    "held_cost",
    "open_lot_fees",
    "open_qty",
    "unrealised",
]

ZERO = Decimal(0)
PRECISION = 50


@dataclass(frozen=True)
class Lot:
    """One bought lot of a rung (a ``grid_lots`` row)."""

    id: int
    ladder_epoch: int
    rung_index: int
    fill_row_id: int | None  # None only for an adopted lot (no fill bought it)
    adopted: bool
    qty: Decimal  # bought
    qty_open: Decimal  # still held
    price: Decimal  # the buy price
    fee: Decimal  # the buy fee (quote asset)
    fee_open: Decimal  # the part of the buy fee not yet charged to a sale
    opened_at: datetime

    @property
    def rung_key(self) -> tuple[int, int]:
        return (self.ladder_epoch, self.rung_index)


@dataclass(frozen=True)
class SellResult:
    qty: Decimal
    proceeds: Decimal  # Σ price × qty of the sale (exact)
    cost: Decimal  # Σ lot price × piece of the lots consumed (exact)
    buy_fees: Decimal  # the buy fees of the pieces sold (pro rata)
    sell_fee: Decimal
    realized: Decimal  # signed_amount(proceeds − cost − buy_fees − sell_fee)


@dataclass(frozen=True)
class Insufficient:
    """A sell bigger than the open lots it may consume: a buy fill is still missing (for
    example one reconciliation recovers later). The sell is held back, never forced."""

    needed: Decimal
    available: Decimal


# Costs and proceeds are EXACT: 50 digits with ``Inexact`` trapped. Prices are on the tick and
# sizes on the lot, so a value that would need rounding is a bug: it raises (the runner then
# goes to ERROR) instead of storing a rounded amount.


def _exact_sum(values: Iterable[Decimal]) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.traps[Inexact] = True
        total = ZERO
        for value in values:
            total = total + value
        return total


def _exact_product(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.traps[Inexact] = True
        return a * b


def apply_buy(lots: Sequence[Lot], fill: FillRecord, new_id: int) -> list[Lot]:
    """``lots`` plus the new lot ``fill`` (a bid fill) opens on its rung."""
    owner = fill.owner
    if owner is None or owner.ladder_epoch is None or owner.rung_index is None:
        raise ValueError(f"fill {fill.fill_id} has no rung to open a lot on")
    if fill.side != Side.BUY:
        raise ValueError(f"fill {fill.fill_id} is not a buy")
    lot = Lot(
        id=new_id,
        ladder_epoch=owner.ladder_epoch,
        rung_index=owner.rung_index,
        fill_row_id=fill.row_id,
        adopted=False,
        qty=fill.size,
        qty_open=fill.size,
        price=fill.price,
        fee=fill.fee,
        fee_open=fill.fee,
        opened_at=fill.ts,
    )
    return [*lots, lot]


def _oldest_first(lots: Iterable[Lot]) -> list[Lot]:
    return sorted(lots, key=lambda lot: (lot.opened_at, lot.id))


def apply_sell(
    lots: Sequence[Lot], fill: FillRecord
) -> tuple[list[Lot], SellResult] | Insufficient:
    """Consume open lots for ``fill`` (a take-profit or stop-exit fill).

    A take-profit consumes the open lots of the fill's (epoch, rung), oldest first; a stop
    exit every open lot of the grid, oldest first. Returns every lot of ``lots`` (the consumed
    ones updated; a lot with ``qty_open`` 0 is closed) and the sale's result, or
    ``Insufficient`` when those lots hold less than the fill sold."""
    owner = fill.owner
    if owner is None:
        raise ValueError(f"fill {fill.fill_id} has no owner")
    if fill.side != Side.SELL:
        raise ValueError(f"fill {fill.fill_id} is not a sell")
    if owner.purpose == OrderPurpose.TAKE_PROFIT:
        key = (owner.ladder_epoch, owner.rung_index)
        candidates = [lot for lot in lots if lot.qty_open > 0 and lot.rung_key == key]
    elif owner.purpose == OrderPurpose.STOP_EXIT:
        candidates = [lot for lot in lots if lot.qty_open > 0]
    else:
        raise ValueError(f"a {owner.purpose.value} fill does not sell lots")
    available = _exact_sum(lot.qty_open for lot in candidates)
    if available < fill.size:
        return Insufficient(needed=fill.size, available=available)

    remaining = fill.size
    costs: list[Decimal] = []
    fees: list[Decimal] = []
    updated: dict[int, Lot] = {}
    for lot in _oldest_first(candidates):
        if remaining == 0:
            break
        piece = lot.qty_open if lot.qty_open <= remaining else remaining
        costs.append(_exact_product(lot.price, piece))
        piece_fee = pro_rata(lot.fee_open, piece, lot.qty_open)
        fees.append(piece_fee)
        with localcontext() as ctx:
            ctx.prec = PRECISION
            ctx.traps[Inexact] = True
            updated[lot.id] = dataclasses.replace(
                lot, qty_open=lot.qty_open - piece, fee_open=lot.fee_open - piece_fee
            )
            remaining = remaining - piece
    cost = _exact_sum(costs)
    buy_fees = _exact_sum(fees)
    proceeds = _exact_product(fill.price, fill.size)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.traps[Inexact] = True
        gross = proceeds - cost
        gross = gross - buy_fees
        gross = gross - fill.fee
    result = SellResult(
        qty=fill.size,
        proceeds=proceeds,
        cost=cost,
        buy_fees=buy_fees,
        sell_fee=fill.fee,
        realized=signed_amount(gross),
    )
    return [updated.get(lot.id, lot) for lot in lots], result


# --------------------------------------------------------------------------- derived figures
# For the plan, the risk checks and the screen: 50 digits, half-even (the grid context). Only
# the stored amounts above are exact or rounded by the precision policy.


def open_qty(lots: Iterable[Lot]) -> Decimal:
    with grid_context():
        total = ZERO
        for lot in lots:
            total = total + lot.qty_open
        return total


def held_cost(lots: Iterable[Lot]) -> Decimal:
    """Σ qty_open × price: what the held inventory cost (without fees)."""
    with grid_context():
        total = ZERO
        for lot in lots:
            piece = lot.qty_open * lot.price
            total = total + piece
        return total


def open_lot_fees(lots: Iterable[Lot]) -> Decimal:
    with grid_context():
        total = ZERO
        for lot in lots:
            total = total + lot.fee_open
        return total


def unrealised(lots: Iterable[Lot], price: Decimal) -> Decimal:
    """Σ qty_open × (price − lot price) − Σ fee_open: net of the buy fees already paid."""
    held = list(lots)
    with grid_context():
        total = ZERO
        for lot in held:
            diff = price - lot.price
            piece = lot.qty_open * diff
            total = total + piece
        total = total - open_lot_fees(held)
        return total


def avg_entry(lots: Iterable[Lot]) -> Decimal | None:
    """held cost ÷ open quantity; None when nothing is held."""
    held = list(lots)
    qty = open_qty(held)
    if qty == 0:
        return None
    with grid_context():
        return held_cost(held) / qty
