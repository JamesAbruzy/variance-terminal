"""Paper account bookkeeping: balances, positions, reservations, marks and equity (§8.10).

Pure functions under the precision policy (``app.core.precision``, D-135): fees round up,
realised PnL rounds toward the bigger loss, average entries round half-even to 1E-18; products
of a size and a price are exact (``computed_notional``). Any arithmetic error raises, and the
paper venue halts on it (fail closed, D-109).

**Perp fill** (``q`` at ``p``, fee ``f``, settle asset ``Q``) on a signed position ``s`` with
average entry ``e``:

- adding (same direction, or from flat): ``s' = s ± q``, ``e' = avg((|s| × e + q × p) / |s'|)``;
- reducing: realised ``r = (p − e) × q`` for a long, ``(e − p) × q`` for a short; at 0 the
  entry is gone; crossing through 0 is a reduce, then an add at ``p``;
- ``balance[Q] += r − f``; the position keeps its realised PnL and fees paid.

**Spot fill**: a buy pays ``q × p + f`` of the quote and receives ``q`` of the base; a sell
gives ``q`` of the base and receives ``q × p − f``; realised ``(p − avg cost) × q``.

**Reservations** (``locked``, recomputed from scratch after every step, never adjusted
incrementally): every non-reduce-only perp order reserves ``price × remaining`` of the settle
asset (1x margin: leverage is stored, not simulated); a reduce-only order nothing; a spot buy
``price × remaining × (1 + taker fee)`` of the quote (rounded up); a spot sell ``remaining`` of
the base. Each open perp position also holds ``|size| × entry`` of its settle asset as margin.
``available = total − locked``.

**Equity (USD)**: the collateral balances (USDC and USDT counted 1:1, documented) plus each
perp's ``size × (mark − entry)`` plus each non-collateral spot balance × its mark. A position
without a mark is left out and the note says so. Funding ESTIMATES (Hyperliquid, Lighter) are
never part of equity (D-107).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, localcontext

from app.core.money import computed_notional
from app.core.precision import avg_price, charge, signed_amount
from app.domain.enums import MarketType, Side, VenueId
from app.domain.models import OrderBook, Ticker
from app.domain.symbols import parse_symbol, perp_settle_coin

__all__ = [
    "FillEffect",
    "MarketAssets",
    "PositionState",
    "ReservingOrder",
    "apply_fill",
    "apply_perp_fill",
    "apply_spot_fill",
    "average_price",
    "equity_usd",
    "locked_by_asset",
    "mark_price",
    "market_assets",
    "order_reservation",
    "reducible",
    "unrealized_pnl",
]

ZERO = Decimal("0")
PRECISION = 50


def average_price(value: Decimal) -> Decimal:
    """An average price under the policy (1E-18, half-even), written without padding zeros
    ("105.32", not "105.320000000000000000"); the value is the same."""
    rounded = avg_price(value).normalize()
    if rounded.as_tuple().exponent > 0:  # type: ignore[operator]  # 1E+2 -> 100
        rounded = rounded.quantize(Decimal(1))
    return rounded


@dataclass(frozen=True)
class MarketAssets:
    """What a market trades in: its type, base asset and the asset money moves in (a spot
    market's quote, a perp's settle coin)."""

    market_type: MarketType
    base: str
    quote: str


def market_assets(venue: VenueId, symbol: str) -> MarketAssets:
    """The assets of ``symbol`` on ``venue``, from the canonical symbol alone (no metadata
    needed, so it also works for orders loaded after a restart)."""
    parsed = parse_symbol(symbol)
    if parsed.market_type == MarketType.PERP:
        return MarketAssets(MarketType.PERP, parsed.base, perp_settle_coin(venue, symbol))
    if parsed.quote is None:  # pragma: no cover - a spot symbol always has a quote
        raise ValueError(f"{symbol} has no quote asset")
    return MarketAssets(MarketType.SPOT, parsed.base, parsed.quote)


@dataclass(frozen=True)
class PositionState:
    """One market's position of a paper account (a row of ``paper_positions``).

    Perp: ``size`` is signed (+ long, − short). Spot: ``size`` is the base bought through this
    market and still held (for its average cost); the base BALANCE itself is in the balances.
    """

    symbol: str
    size: Decimal = ZERO
    entry_price: Decimal | None = None
    realized_pnl: Decimal = ZERO
    funding_pnl: Decimal = ZERO  # credited funding (Binance)
    funding_estimate: Decimal = ZERO  # estimated, never credited (Hyperliquid, Lighter)
    fees_paid: Decimal = ZERO
    updated_at: datetime | None = None


@dataclass(frozen=True)
class FillEffect:
    position: PositionState
    balance_deltas: Mapping[str, Decimal]  # asset -> change of its total
    realized: Decimal


def _signed(side: Side, qty: Decimal) -> Decimal:
    return qty if Side(side) == Side.BUY else -qty


def apply_perp_fill(
    position: PositionState, side: Side, qty: Decimal, price: Decimal, fee: Decimal, settle: str
) -> FillEffect:
    """One perp fill (see the module docstring). ``fee`` is the amount paid (negative = a
    rebate)."""
    if qty <= 0 or price <= 0:
        raise ValueError("a fill needs a positive size and price")
    with localcontext() as ctx:
        ctx.prec = PRECISION
        size, entry = position.size, position.entry_price
        delta = _signed(side, qty)
        realized = ZERO
        left = qty
        if size != 0 and (size > 0) != (delta > 0):
            # Reducing: close up to the whole position at p against the entry.
            if entry is None:
                raise ValueError(f"{position.symbol}: an open position without an entry price")
            closing = min(qty, abs(size))
            per_unit = price - entry if size > 0 else entry - price
            realized = signed_amount(computed_notional(per_unit, closing))
            size = size - closing if size > 0 else size + closing
            if size == 0:
                entry = None
            left = qty - closing
        if left > 0:
            # Adding (or opening after a flip through zero) at p.
            if size == 0 or entry is None:
                new_entry = price
                size = _signed(side, left)
            else:
                total = abs(size) + left
                new_entry = average_price(
                    (computed_notional(abs(size), entry) + computed_notional(left, price)) / total
                )
                size = size + _signed(side, left)
            entry = new_entry
        new_position = replace(
            position,
            size=size,
            entry_price=entry,
            realized_pnl=position.realized_pnl + realized,
            fees_paid=position.fees_paid + fee,
        )
        return FillEffect(new_position, {settle: realized - fee}, realized)


def apply_spot_fill(
    position: PositionState,
    side: Side,
    qty: Decimal,
    price: Decimal,
    fee: Decimal,
    base: str,
    quote: str,
) -> FillEffect:
    """One spot fill (see the module docstring); the fee is paid in the quote asset."""
    if qty <= 0 or price <= 0:
        raise ValueError("a fill needs a positive size and price")
    with localcontext() as ctx:
        ctx.prec = PRECISION
        value = computed_notional(price, qty)
        if Side(side) == Side.BUY:
            held = position.size
            if held <= 0 or position.entry_price is None:
                cost = price
            else:
                cost = average_price(
                    (computed_notional(held, position.entry_price) + value) / (held + qty)
                )
            new_position = replace(
                position,
                size=held + qty,
                entry_price=cost,
                fees_paid=position.fees_paid + fee,
            )
            return FillEffect(new_position, {quote: -(value + fee), base: qty}, ZERO)
        # A sell: realised against the average cost of what this market bought. Base bought
        # elsewhere has no known cost here (D-110 keeps one grid per base asset anyway).
        covered = min(qty, max(position.size, ZERO))
        realized = ZERO
        if covered > 0 and position.entry_price is not None:
            realized = signed_amount(computed_notional(price - position.entry_price, covered))
        left = position.size - covered
        new_position = replace(
            position,
            size=left,
            entry_price=position.entry_price if left > 0 else None,
            realized_pnl=position.realized_pnl + realized,
            fees_paid=position.fees_paid + fee,
        )
        return FillEffect(new_position, {base: -qty, quote: value - fee}, realized)


def apply_fill(
    venue: VenueId,
    position: PositionState,
    side: Side,
    qty: Decimal,
    price: Decimal,
    fee: Decimal,
) -> FillEffect:
    """``apply_perp_fill`` or ``apply_spot_fill`` for the position's market."""
    assets = market_assets(venue, position.symbol)
    if assets.market_type == MarketType.PERP:
        return apply_perp_fill(position, side, qty, price, fee, assets.quote)
    return apply_spot_fill(position, side, qty, price, fee, assets.base, assets.quote)


def reducible(position_size: Decimal, side: Side) -> Decimal:
    """How much a reduce-only order on ``side`` can reduce a perp position of signed
    ``position_size``: a SELL reduces a long, a BUY a short; anything else is 0."""
    if Side(side) == Side.SELL:
        return max(position_size, ZERO)
    return max(-position_size, ZERO)


@dataclass(frozen=True)
class ReservingOrder:
    """What an open or accepted order needs for its reservation."""

    symbol: str
    side: Side
    price: Decimal
    remaining: Decimal
    reduce_only: bool


def order_reservation(
    venue: VenueId, order: ReservingOrder, taker_fee: Decimal
) -> tuple[str, Decimal] | None:
    """The (asset, amount) one open or accepted order reserves, or None for nothing."""
    if order.remaining <= 0:
        return None
    assets = market_assets(venue, order.symbol)
    if assets.market_type == MarketType.PERP:
        if order.reduce_only:
            return None
        # 1x margin: the whole order value (leverage is stored, not simulated). Every
        # non-reduce-only perp order reserves it, whichever way it points: the engine sends
        # none that reduce, and over-reserving can only refuse an order, never lose money.
        return assets.quote, computed_notional(order.price, order.remaining)
    if Side(order.side) == Side.BUY:
        with localcontext() as ctx:
            ctx.prec = PRECISION
            gross = computed_notional(order.price, order.remaining) * (Decimal(1) + taker_fee)
        return assets.quote, charge(gross)
    return assets.base, order.remaining


def locked_by_asset(
    venue: VenueId,
    orders: Iterable[ReservingOrder],
    positions: Iterable[PositionState],
    taker_fee_of: Mapping[MarketType, Decimal],
) -> dict[str, Decimal]:
    """Everything locked per asset: the reservations of every open or accepted order, plus
    the 1x margin of every open perp position (``|size| × entry``, rounded up)."""
    locked: dict[str, Decimal] = {}
    for order in orders:
        market_type = market_assets(venue, order.symbol).market_type
        held = order_reservation(venue, order, taker_fee_of[market_type])
        if held is not None:
            asset, amount = held
            locked[asset] = locked.get(asset, ZERO) + amount
    for position in positions:
        assets = market_assets(venue, position.symbol)
        if assets.market_type != MarketType.PERP or position.size == 0:
            continue
        if position.entry_price is None:
            raise ValueError(f"{position.symbol}: an open position without an entry price")
        margin = charge(computed_notional(abs(position.size), position.entry_price))
        locked[assets.quote] = locked.get(assets.quote, ZERO) + margin
    return locked


def mark_price(book: OrderBook | None, ticker: Ticker | None) -> Decimal | None:
    """The price positions are valued at: the mid of the live book, else the ticker's mark,
    mid or last; None when nothing is live."""
    if book is not None and book.bids and book.asks:
        with localcontext() as ctx:
            ctx.prec = PRECISION
            return (book.bids[0].price + book.asks[0].price) / 2
    if ticker is not None:
        for value in (ticker.mark, ticker.mid, ticker.last):
            if value is not None:
                return value
    return None


def unrealized_pnl(position: PositionState, mark: Decimal | None) -> Decimal | None:
    """``size × (mark − entry)`` of a perp position, or of spot inventory at its average cost
    (the same formula); None without a mark (or when flat)."""
    if mark is None or position.size == 0 or position.entry_price is None:
        return None
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return signed_amount(position.size * (mark - position.entry_price))


def equity_usd(
    *,
    collateral: Iterable[str],
    balances: Mapping[str, Decimal],
    perp_positions: Iterable[PositionState],
    perp_marks: Mapping[str, Decimal | None],
    asset_marks: Mapping[str, Decimal | None],
) -> tuple[Decimal, list[str]]:
    """Equity in USD and the names of what had no mark (left out of it).

    ``perp_marks`` by perp symbol; ``asset_marks`` by non-collateral asset (its spot price in
    the quote, counted 1:1 with USD)."""
    collateral = set(collateral)
    missing: list[str] = []
    with localcontext() as ctx:
        ctx.prec = PRECISION
        total = sum((balances.get(asset, ZERO) for asset in sorted(collateral)), ZERO)
        for position in perp_positions:
            if position.size == 0:
                continue
            pnl = unrealized_pnl(position, perp_marks.get(position.symbol))
            if pnl is None:
                missing.append(position.symbol)
            else:
                total += pnl
        for asset in sorted(balances):
            if asset in collateral or balances[asset] == 0:
                continue
            mark = asset_marks.get(asset)
            if mark is None:
                missing.append(asset)
            else:
                total += signed_amount(balances[asset] * mark)
    return total, missing
