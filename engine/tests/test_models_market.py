"""Phase 2 model rules: the no-alias rule, optional fees, unit_confirmed, Ticker (D-055,
D-059, D-060)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.domain.enums import (
    Liquidity,
    MarketType,
    OrderState,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
    VenueId,
)
from app.domain.funding import FUNDING_UNIT_CONFIRMED
from app.domain.models import (
    BookLevel,
    Candle,
    Fill,
    FundingRate,
    MarketKeyedModel,
    MarketMeta,
    Order,
    OrderBook,
    OrderRequest,
    Position,
    Ticker,
    Trade,
)

TS = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
ALIAS = "SOL-USDC-PERP"


def _funding(venue: VenueId = VenueId.BINANCE, symbol: str = "SOL-PERP", **kw: Any) -> FundingRate:
    values: dict[str, Any] = {
        "venue": venue,
        "symbol": symbol,
        "rate": Decimal("0.0001"),
        "interval_hours": 8,
        "ts": TS,
        "unit_confirmed": FUNDING_UNIT_CONFIRMED[venue],
    }
    values.update(kw)
    return FundingRate(**values)


# Builders for the 10 models that have both a venue and a symbol.
BUILDERS: dict[str, Callable[[VenueId, str], Any]] = {
    "OrderRequest": lambda v, s: OrderRequest(
        client_id="1",
        venue=v,
        account="main",
        symbol=s,
        side=Side.BUY,
        price=Decimal("100"),
        size=Decimal("1"),
    ),
    "Order": lambda v, s: Order(
        client_id="1",
        venue=v,
        account="main",
        symbol=s,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        price=Decimal("100"),
        size=Decimal("1"),
        state=OrderState.RESTING,
        post_only=False,
        reduce_only=False,
        created_at=TS,
        updated_at=TS,
    ),
    "Fill": lambda v, s: Fill(
        fill_id="f1",
        venue=v,
        account="main",
        symbol=s,
        side=Side.BUY,
        price=Decimal("100"),
        size=Decimal("1"),
        fee=Decimal("0.01"),
        fee_asset="USDC",
        liquidity=Liquidity.TAKER,
        venue_order_id="9",
        ts=TS,
    ),
    "Position": lambda v, s: Position(
        venue=v, account="main", symbol=s, size=Decimal("1"), updated_at=TS
    ),
    "OrderBook": lambda v, s: OrderBook(
        venue=v,
        symbol=s,
        bids=[BookLevel(price=Decimal("99"), size=Decimal("1"))],
        asks=[BookLevel(price=Decimal("100"), size=Decimal("1"))],
        ts=TS,
        received_at=TS,
    ),
    "Trade": lambda v, s: Trade(
        venue=v, symbol=s, price=Decimal("100"), size=Decimal("1"), side=Side.SELL, ts=TS
    ),
    "Candle": lambda v, s: Candle(
        venue=v,
        symbol=s,
        timeframe=Timeframe.M1,
        open_time=TS,
        open=Decimal("100"),
        high=Decimal("100"),
        low=Decimal("100"),
        close=Decimal("100"),
        volume=Decimal("0"),
        closed=True,
    ),
    "FundingRate": lambda v, s: _funding(v, s),
    "MarketMeta": lambda v, s: MarketMeta(
        venue=v,
        symbol=s,
        market_type=MarketType.PERP,
        base="SOL",
        quote="USDC",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("0.01"),
        min_size=Decimal("0.01"),
        min_notional=Decimal("5"),
    ),
    "Ticker": lambda v, s: Ticker(venue=v, symbol=s, ts=TS),
}


def test_every_market_keyed_model_has_the_rule() -> None:
    names = {
        "OrderRequest",
        "Order",
        "Fill",
        "Position",
        "OrderBook",
        "Trade",
        "Candle",
        "FundingRate",
        "MarketMeta",
        "Ticker",
    }
    assert set(BUILDERS) == names
    for model in (
        OrderRequest,
        Order,
        Fill,
        Position,
        OrderBook,
        Trade,
        Candle,
        FundingRate,
        MarketMeta,
        Ticker,
    ):
        assert issubclass(model, MarketKeyedModel), model.__name__


@pytest.mark.parametrize("name", list(BUILDERS))
@pytest.mark.parametrize(
    "venue", [VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.VARIATIONAL, VenueId.RISEX]
)
def test_the_usdc_alias_is_refused_on_usdc_venues(name: str, venue: VenueId) -> None:
    with pytest.raises(ValidationError, match="one contract, one name"):
        BUILDERS[name](venue, ALIAS)


@pytest.mark.parametrize("name", list(BUILDERS))
@pytest.mark.parametrize("venue", [VenueId.BINANCE, VenueId.OKX, VenueId.BYBIT])
def test_the_usdc_perp_exists_on_usdt_venues(name: str, venue: VenueId) -> None:
    model = BUILDERS[name](venue, "sol-usdc-perp")
    assert model.symbol == ALIAS


def test_evolve_cannot_sneak_the_alias_in() -> None:
    book = BUILDERS["OrderBook"](VenueId.BINANCE, ALIAS)
    with pytest.raises(ValidationError, match="one contract, one name"):
        book.evolve(venue=VenueId.HYPERLIQUID)


# --------------------------------------------------------------------------- MarketMeta


def _meta(**kw: Any) -> MarketMeta:
    values: dict[str, Any] = {
        "venue": VenueId.BINANCE,
        "symbol": ALIAS,
        "market_type": MarketType.PERP,
        "base": "SOL",
        "quote": "USDC",
        "tick_size": Decimal("0.0100"),
        "lot_size": Decimal("0.01"),
        "min_size": Decimal("0.01"),
        "min_notional": Decimal("5"),
    }
    values.update(kw)
    return MarketMeta(**values)


def test_binance_usdc_perp_settles_in_usdc_only() -> None:
    assert _meta().quote == "USDC"
    with pytest.raises(ValidationError, match="settles in USDC"):
        _meta(quote="USDT")
    # SOL-PERP on Binance still settles in USDT.
    assert _meta(symbol="SOL-PERP", quote="USDT").quote == "USDT"
    with pytest.raises(ValidationError, match="settles in USDT"):
        _meta(symbol="SOL-PERP", quote="USDC")


def test_hyperliquid_refuses_the_usdc_perp_meta() -> None:
    with pytest.raises(ValidationError, match="one contract, one name"):
        _meta(venue=VenueId.HYPERLIQUID)


def test_fees_may_be_unknown_and_are_never_zero_by_default() -> None:
    meta = _meta()
    assert meta.maker_fee is None
    assert meta.taker_fee is None
    assert '"maker_fee":null' in meta.model_dump_json()
    with_fees = _meta(maker_fee=Decimal("0"), taker_fee=Decimal("0.00028"))
    assert (with_fees.maker_fee, with_fees.taker_fee) == (Decimal("0"), Decimal("0.00028"))


@pytest.mark.parametrize(
    "fees",
    [
        {"maker_fee": Decimal("2")},  # bps
        {"taker_fee": Decimal("0.028")},  # Lighter's percent read as a fraction
        {"taker_fee": Decimal("-0.0001")},
        {"maker_fee": Decimal("-0.0011")},
    ],
)
def test_the_fee_bounds_still_apply_to_present_values(fees: dict[str, Decimal]) -> None:
    with pytest.raises(ValidationError):
        _meta(**fees)


# --------------------------------------------------------------------------- FundingRate


def test_unit_confirmed_is_required() -> None:
    with pytest.raises(ValidationError, match="unit_confirmed"):
        FundingRate(
            venue=VenueId.BINANCE, symbol="SOL-PERP", rate=Decimal("0"), interval_hours=8, ts=TS
        )  # type: ignore[call-arg]


@pytest.mark.parametrize("venue", list(VenueId))
def test_unit_confirmed_must_match_the_table(venue: VenueId) -> None:
    assert _funding(venue).unit_confirmed is FUNDING_UNIT_CONFIRMED[venue]
    with pytest.raises(ValidationError, match="FUNDING_UNIT_CONFIRMED"):
        _funding(venue, unit_confirmed=not FUNDING_UNIT_CONFIRMED[venue])


@pytest.mark.parametrize("value", [1, "true", "yes", None])
def test_unit_confirmed_is_a_strict_bool(value: object) -> None:
    with pytest.raises(ValidationError):
        _funding(VenueId.BINANCE, unit_confirmed=value)


# --------------------------------------------------------------------------- Ticker


def test_a_full_ticker() -> None:
    ticker = Ticker(
        venue=VenueId.BINANCE,
        symbol="sol-usdc-perp",
        bid=Decimal("109.67"),
        ask=Decimal("109.68"),
        mid=None,
        last=Decimal("109.67"),
        mark=Decimal("109.671"),
        volume_24h_quote=Decimal("0"),
        funding=_funding(VenueId.BINANCE, ALIAS),
        ts=TS,
    )
    assert ticker.symbol == ALIAS
    assert '"bid":"109.67"' in ticker.model_dump_json()


@pytest.mark.parametrize(("bid", "ask"), [("109.68", "109.67"), ("109.67", "109.67")])
def test_a_crossed_or_locked_ticker_is_refused(bid: str, ask: str) -> None:
    with pytest.raises(ValidationError, match="crossed or locked"):
        Ticker(venue=VenueId.BINANCE, symbol="SOL-PERP", bid=bid, ask=ask, ts=TS)  # type: ignore[arg-type]


def test_one_sided_tickers_are_fine() -> None:
    assert Ticker(venue=VenueId.BINANCE, symbol="SOL-PERP", bid=Decimal("1"), ts=TS).ask is None


def test_ticker_funding_must_be_the_same_market() -> None:
    with pytest.raises(ValidationError, match="funding is for"):
        Ticker(
            venue=VenueId.BINANCE,
            symbol="SOL-PERP",
            funding=_funding(VenueId.BINANCE, "BTC-PERP"),
            ts=TS,
        )
    with pytest.raises(ValidationError, match="funding is for"):
        Ticker(
            venue=VenueId.BINANCE,
            symbol="SOL-PERP",
            funding=_funding(VenueId.OKX, "SOL-PERP"),
            ts=TS,
        )


def test_ticker_funding_on_spot_is_refused() -> None:
    funding = _funding(VenueId.BINANCE, "SOL-PERP")
    with pytest.raises(ValidationError, match="spot market"):
        Ticker(venue=VenueId.BINANCE, symbol="SOL/USDT", funding=funding, ts=TS)


@pytest.mark.parametrize("field", ["bid", "ask", "mid", "last", "mark"])
def test_ticker_prices_are_positive(field: str) -> None:
    with pytest.raises(ValidationError):
        Ticker(venue=VenueId.BINANCE, symbol="SOL-PERP", ts=TS, **{field: Decimal("0")})
    with pytest.raises(ValidationError):
        Ticker(venue=VenueId.BINANCE, symbol="SOL-PERP", ts=TS, **{field: 1.5})
