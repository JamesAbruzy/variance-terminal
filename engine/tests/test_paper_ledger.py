"""Paper bookkeeping, pure (Phase 4 contract §8.10, D-135): perp and spot fills, average
entries, realised PnL, reservations, marks and equity. Hand-computed Decimals throughout."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import MarketType, Side, VenueId
from app.domain.models import BookLevel, OrderBook, Ticker
from app.paper.ledger import (
    PositionState,
    ReservingOrder,
    apply_fill,
    apply_perp_fill,
    apply_spot_fill,
    average_price,
    equity_usd,
    locked_by_asset,
    mark_price,
    market_assets,
    order_reservation,
    reducible,
    unrealized_pnl,
)

D = Decimal
T0 = datetime(2026, 10, 11, 12, 0, 0, tzinfo=UTC)
LI, BN = VenueId.LIGHTER, VenueId.BINANCE
FLAT = PositionState(symbol="SOL-PERP")


def test_market_assets_from_the_symbol_alone() -> None:
    assert market_assets(LI, "SOL-PERP").quote == "USDC"
    assert market_assets(BN, "SOL-PERP").quote == "USDT"
    assert market_assets(BN, "SOL-USDC-PERP").quote == "USDC"
    spot = market_assets(BN, "SOL/USDT")
    assert (spot.market_type, spot.base, spot.quote) == (MarketType.SPOT, "SOL", "USDT")


def test_opening_and_adding_to_a_long() -> None:
    first = apply_perp_fill(FLAT, Side.BUY, D("1"), D("100"), D("0.02"), "USDC")
    assert (first.position.size, first.position.entry_price) == (D("1"), D("100"))
    assert first.balance_deltas == {"USDC": D("-0.02")}  # only the fee leaves the balance
    second = apply_perp_fill(first.position, Side.BUY, D("2"), D("103"), D("0"), "USDC")
    # (1 × 100 + 2 × 103) / 3 = 102
    assert (second.position.size, second.position.entry_price) == (D("3"), D("102"))
    third = apply_perp_fill(second.position, Side.BUY, D("1"), D("100"), D("0"), "USDC")
    # (3 × 102 + 100) / 4 = 101.5
    assert third.position.entry_price == D("101.5")


def test_an_inexact_average_is_rounded_to_18_decimals() -> None:
    one = apply_perp_fill(FLAT, Side.BUY, D("1"), D("100"), D("0"), "USDC").position
    two = apply_perp_fill(one, Side.BUY, D("2"), D("101"), D("0"), "USDC").position
    # 302 / 3 = 100.6666...: half-even at 1E-18
    assert two.entry_price == D("100.666666666666666667")
    assert average_price(D("110.300000")) == D("110.3")  # no padding zeros


def test_reducing_realises_pnl_and_closing_clears_the_entry() -> None:
    long = PositionState(symbol="SOL-PERP", size=D("3"), entry_price=D("102"))
    sold = apply_perp_fill(long, Side.SELL, D("1"), D("105"), D("0.05"), "USDC")
    assert sold.realized == D("3")  # (105 - 102) × 1
    assert sold.balance_deltas == {"USDC": D("2.95")}  # realised minus the fee
    assert (sold.position.size, sold.position.entry_price) == (D("2"), D("102"))
    closed = apply_perp_fill(sold.position, Side.SELL, D("2"), D("101"), D("0"), "USDC")
    assert closed.realized == D("-2")
    assert (closed.position.size, closed.position.entry_price) == (D("0"), None)
    assert closed.position.realized_pnl == D("1")
    assert closed.position.fees_paid == D("0.05")


def test_a_fill_through_zero_closes_then_opens_the_other_way() -> None:
    long = PositionState(symbol="SOL-PERP", size=D("1"), entry_price=D("100"))
    flipped = apply_perp_fill(long, Side.SELL, D("3"), D("110"), D("0"), "USDC")
    assert flipped.realized == D("10")
    assert (flipped.position.size, flipped.position.entry_price) == (D("-2"), D("110"))
    covered = apply_perp_fill(flipped.position, Side.BUY, D("1"), D("100"), D("0"), "USDC")
    assert covered.realized == D("10")  # a short: (entry - price) × qty
    assert covered.position.size == D("-1")


def test_realised_pnl_rounds_toward_the_bigger_loss() -> None:
    long = PositionState(symbol="SOL-PERP", size=D("3"), entry_price=D("100.666666666666666667"))
    sold = apply_perp_fill(long, Side.SELL, D("1"), D("100"), D("0"), "USDC")
    # (100 - 100.666666666666666667) × 1 = -0.666666666666666667 -> floor at 1E-12
    assert sold.realized == D("-0.666666666667")


def test_spot_fills_move_both_assets() -> None:
    position = PositionState(symbol="SOL/USDT")
    bought = apply_spot_fill(position, Side.BUY, D("2"), D("100"), D("0.2"), "SOL", "USDT")
    assert bought.balance_deltas == {"USDT": D("-200.2"), "SOL": D("2")}
    assert bought.position.entry_price == D("100")
    sold = apply_spot_fill(bought.position, Side.SELL, D("1"), D("110"), D("0.11"), "SOL", "USDT")
    assert sold.balance_deltas == {"SOL": D("-1"), "USDT": D("109.89")}
    assert sold.realized == D("10")
    assert sold.position.size == D("1")
    via = apply_fill(BN, sold.position, Side.SELL, D("1"), D("90"), D("0"))
    assert via.realized == D("-10")
    assert via.position.entry_price is None


def test_reducible() -> None:
    assert reducible(D("2"), Side.SELL) == D("2")
    assert reducible(D("2"), Side.BUY) == D("0")
    assert reducible(D("-1.5"), Side.BUY) == D("1.5")
    assert reducible(D("0"), Side.SELL) == D("0")


def test_reservations_per_order_kind() -> None:
    taker = D("0.001")
    bid = ReservingOrder("SOL-PERP", Side.BUY, D("100"), D("2"), False)
    assert order_reservation(BN, bid, taker) == ("USDT", D("200"))
    sell = ReservingOrder("SOL-PERP", Side.SELL, D("110"), D("1"), False)
    assert order_reservation(BN, sell, taker) == ("USDT", D("110"))  # 1x margin either way
    tp = ReservingOrder("SOL-PERP", Side.SELL, D("110"), D("1"), True)
    assert order_reservation(BN, tp, taker) is None
    spot_buy = ReservingOrder("SOL/USDT", Side.BUY, D("100.01"), D("0.003"), False)
    # 100.01 × 0.003 × 1.001 = 0.30033003 -> rounded UP at 1E-12 (exact here)
    assert order_reservation(BN, spot_buy, taker) == ("USDT", D("0.300330030000"))
    spot_sell = ReservingOrder("SOL/USDT", Side.SELL, D("100"), D("0.5"), False)
    assert order_reservation(BN, spot_sell, taker) == ("SOL", D("0.5"))
    empty = ReservingOrder("SOL-PERP", Side.BUY, D("100"), D("0"), False)
    assert order_reservation(BN, empty, taker) is None


def test_locked_adds_orders_and_position_margin() -> None:
    orders = [
        ReservingOrder("SOL-PERP", Side.BUY, D("100"), D("1"), False),
        ReservingOrder("SOL-PERP", Side.SELL, D("110"), D("1"), True),
    ]
    positions = [PositionState("SOL-PERP", size=D("0.5"), entry_price=D("102"))]
    locked = locked_by_asset(
        BN, orders, positions, {MarketType.PERP: D("0.0005"), MarketType.SPOT: D("0.001")}
    )
    assert locked == {"USDT": D("151")}  # 100 + 0.5 × 102


def test_marks_unrealised_and_equity() -> None:
    book = OrderBook(
        venue=LI,
        symbol="SOL-PERP",
        bids=(BookLevel(price=D("100.00"), size=D("1")),),
        asks=(BookLevel(price=D("100.10"), size=D("1")),),
        ts=T0,
        received_at=T0,
    )
    ticker = Ticker(venue=LI, symbol="SOL-PERP", mark=D("99"), ts=T0)
    assert mark_price(book, ticker) == D("100.05")
    assert mark_price(None, ticker) == D("99")
    assert mark_price(None, None) is None
    long = PositionState("SOL-PERP", size=D("2"), entry_price=D("100"))
    assert unrealized_pnl(long, D("100.05")) == D("0.1")
    assert unrealized_pnl(long, None) is None
    equity, missing = equity_usd(
        collateral=("USDC", "USDT"),
        balances={"USDC": D("10000"), "USDT": D("5"), "SOL": D("1")},
        perp_positions=[long, PositionState("ETH-PERP", size=D("1"), entry_price=D("3000"))],
        perp_marks={"SOL-PERP": D("101")},
        asset_marks={"SOL": D("100")},
    )
    assert equity == D("10107")  # 10000 + 5 + 2 × 1 + 1 SOL × 100
    assert missing == ["ETH-PERP"]


def test_bad_fills_are_refused() -> None:
    with pytest.raises(ValueError):
        apply_perp_fill(FLAT, Side.BUY, D("0"), D("100"), D("0"), "USDC")
    broken = PositionState("SOL-PERP", size=D("1"), entry_price=None)
    with pytest.raises(ValueError):
        apply_perp_fill(broken, Side.SELL, D("1"), D("100"), D("0"), "USDC")
