"""Shared domain models: JSON shape, Decimal/datetime rules and model validators."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest
from pydantic import BaseModel, PydanticDeprecatedSince20, ValidationError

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
from app.domain.models import (
    ACCOUNT_PATTERN,
    MAX_CLIENT_ID,
    MAX_FUNDING_RATE,
    Balance,
    BookLevel,
    Candle,
    Fill,
    FundingRate,
    MarketMeta,
    Order,
    OrderBook,
    OrderRequest,
    Position,
    RateLimitBudget,
    Ticker,
    Trade,
    VenueHealth,
    is_valid_client_id,
)
from app.domain.symbols import PERP_SETTLE_COIN
from app.domain.types import decimal_to_plain_str, iso_utc_ms, looks_float_derived

# Millisecond-exact on purpose: the wire format keeps milliseconds (see test_sub_ms_truncated).
TS = datetime(2026, 10, 9, 12, 0, 0, 123000, tzinfo=UTC)
TS_JSON = "2026-10-09T12:00:00.123Z"


def sample_models() -> list[BaseModel]:
    """One valid instance of every shared model."""
    return [
        OrderRequest(
            client_id="3",
            venue=VenueId.LIGHTER,
            account="grid1",
            symbol="SOL-PERP",
            side=Side.BUY,
            price=Decimal("110.30"),
            size=Decimal("0.100"),
            post_only=True,
        ),
        Order(
            client_id="3",
            venue=VenueId.LIGHTER,
            account="grid1",
            symbol="SOL-PERP",
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.POST_ONLY,
            price=Decimal("110.30"),
            size=Decimal("0.100"),
            filled_size=Decimal("0.040"),
            avg_fill_price=Decimal("110.30"),
            state=OrderState.PARTIALLY_FILLED,
            post_only=True,
            reduce_only=False,
            venue_order_id="123",
            venue_client_id="3",  # Lighter: client_order_index = n
            created_at=TS,
            updated_at=TS,
        ),
        Fill(
            fill_id="f1",
            venue=VenueId.HYPERLIQUID,
            account="main",
            symbol="SOL-PERP",
            side=Side.SELL,
            price=Decimal("111.00"),
            size=Decimal("0.040"),
            fee=Decimal("-0.0009"),
            fee_asset="USDC",
            liquidity=Liquidity.MAKER,
            client_id="3",
            venue_client_id="0x00000000000000000000000000000003",  # Hyperliquid cloid of 3
            ts=TS,
        ),
        Balance(
            venue=VenueId.BINANCE,
            account="main",
            asset="USDT",
            total=Decimal("1000.50"),
            available=Decimal("900"),
            updated_at=TS,
        ),
        Position(
            venue=VenueId.OKX,
            account="grid",
            symbol="BTC-PERP",
            size=Decimal("-0.002"),
            entry_price=Decimal("82626.35"),
            leverage=Decimal("3"),
            updated_at=TS,
        ),
        OrderBook(
            venue=VenueId.BYBIT,
            symbol="LIT/USDC",
            bids=[
                BookLevel(price=Decimal("1.01"), size=Decimal("5")),
                BookLevel(price="1.00", size="0.5"),
            ],
            asks=[BookLevel(price=Decimal("1.02"), size=Decimal("7"))],
            ts=TS,
            received_at=TS,
            seq=42,
        ),
        Trade(
            venue=VenueId.RISEX,
            symbol="ETH-PERP",
            trade_id="t1",
            price=Decimal("2500.5"),
            size=Decimal("0.01"),
            side=Side.BUY,
            ts=TS,
        ),
        Candle(
            venue=VenueId.BINANCE,
            symbol="SOL-PERP",
            timeframe=Timeframe.H1,
            open_time=TS,
            open=Decimal("110"),
            high=Decimal("112"),
            low=Decimal("109"),
            close=Decimal("111"),
            volume=Decimal("0"),
            closed=True,
        ),
        FundingRate(
            venue=VenueId.HYPERLIQUID,
            symbol="SOL-PERP",
            rate=Decimal("-0.0000125"),
            interval_hours=1,
            next_funding_time=TS,
            ts=TS,
            unit_confirmed=False,  # Hyperliquid's unit is not confirmed yet (D-059)
        ),
        MarketMeta(
            venue=VenueId.LIGHTER,
            symbol="SOL-PERP",
            market_type=MarketType.PERP,
            base="SOL",
            quote="USDC",
            tick_size=Decimal("0.001"),
            lot_size=Decimal("0.001"),
            min_size=Decimal("0.001"),
            min_notional=Decimal("10"),
            max_leverage=Decimal("20"),
            maker_fee=Decimal("-0.0001"),
            taker_fee=Decimal("0.0002"),
        ),
        RateLimitBudget(
            venue=VenueId.BINANCE,
            limit=1200,
            remaining=1100,
            window_seconds=60,
            resets_at=TS,
            updated_at=TS,
        ),
        VenueHealth(id=VenueId.LIGHTER, connected=True, latency_ms=40, last_heard_at=TS),
        Ticker(
            venue=VenueId.BINANCE,
            symbol="SOL-USDC-PERP",
            bid=Decimal("109.67"),
            ask=Decimal("109.68"),
            last=Decimal("109.67"),
            mark=Decimal("109.671"),
            volume_24h_quote=Decimal("112193451.59"),
            funding=FundingRate(
                venue=VenueId.BINANCE,
                symbol="SOL-USDC-PERP",
                rate=Decimal("0.00010000"),
                interval_hours=8,
                ts=TS,
                unit_confirmed=True,
            ),
            ts=TS,
        ),
    ]


@pytest.mark.parametrize("model", sample_models(), ids=lambda m: type(m).__name__)
def test_json_round_trip(model: BaseModel) -> None:
    text = model.model_dump_json()
    again = type(model).model_validate_json(text)
    assert again == model
    assert again.model_dump_json() == text


def _walk(value: object) -> list[object]:
    if isinstance(value, dict):
        return [x for v in value.values() for x in _walk(v)]
    if isinstance(value, list):
        return [x for v in value for x in _walk(v)]
    return [value]


@pytest.mark.parametrize("model", sample_models(), ids=lambda m: type(m).__name__)
def test_json_has_no_floats_and_utc_ms_timestamps(model: BaseModel) -> None:
    data = json.loads(model.model_dump_json())
    for leaf in _walk(data):
        assert not isinstance(leaf, float), "money must be serialised as strings"
        if isinstance(leaf, str) and leaf.startswith("2026-"):
            assert leaf == TS_JSON


def test_decimals_serialise_as_plain_strings() -> None:
    level = BookLevel(price=Decimal("1E-8"), size=Decimal("110.30"))
    assert json.loads(level.model_dump_json()) == {"price": "0.00000001", "size": "110.30"}
    assert decimal_to_plain_str(Decimal("-0")) == "0"
    assert decimal_to_plain_str(Decimal("-0.00")) == "0.00"
    assert decimal_to_plain_str(Decimal("1E+3")) == "1000"


def test_python_mode_dump_keeps_real_types() -> None:
    order = sample_models()[1]
    dumped = order.model_dump()
    assert isinstance(dumped["price"], Decimal)
    assert isinstance(dumped["created_at"], datetime)


@pytest.mark.parametrize("bad", ["1.5", "true", "false"])
def test_json_float_and_bool_rejected(bad: str) -> None:
    with pytest.raises(ValidationError) as exc:
        BookLevel.model_validate_json(f'{{"price": {bad}, "size": "1"}}')
    assert "decimal values must be sent as strings, not floats" in str(exc.value)


def test_python_float_rejected() -> None:
    with pytest.raises(ValidationError):
        BookLevel(price=110.3, size=Decimal("1"))  # type: ignore[arg-type]


def test_int_and_string_accepted() -> None:
    level = BookLevel.model_validate_json('{"price": 5, "size": "0.5"}')
    assert level.price == Decimal("5")
    assert level.size == Decimal("0.5")


@pytest.mark.parametrize("bad", ['"NaN"', '"Infinity"', '"-Infinity"', '"nan"'])
def test_nan_and_infinity_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        BookLevel.model_validate_json(f'{{"price": {bad}, "size": "1"}}')
    with pytest.raises(ValidationError):
        Balance.model_validate_json(
            f'{{"venue": "okx", "account": "a", "asset": "USDT", "total": {bad},'
            f' "available": "1", "updated_at": "{TS_JSON}"}}'
        )


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        VenueHealth(id=VenueId.OKX, connected=False, last_heard_at=datetime(2026, 10, 9, 12))
    with pytest.raises(ValidationError):
        VenueHealth.model_validate_json(
            '{"id": "okx", "connected": false, "last_heard_at": "2026-10-09T12:00:00"}'
        )


def test_aware_datetime_converted_to_utc() -> None:
    plus_two = timezone(timedelta(hours=2))
    health = VenueHealth(
        id=VenueId.OKX,
        connected=True,
        last_heard_at=datetime(2026, 10, 9, 14, 0, 0, 123000, tzinfo=plus_two),
    )
    assert health.last_heard_at == TS.replace(microsecond=123000)
    assert health.last_heard_at.utcoffset() == timedelta(0)
    assert json.loads(health.model_dump_json())["last_heard_at"] == TS_JSON


def test_sub_millisecond_digits_are_truncated_on_the_wire() -> None:
    precise = datetime(2026, 10, 9, 12, 0, 0, 123999, tzinfo=UTC)
    health = VenueHealth(id=VenueId.OKX, connected=True, last_heard_at=precise)
    assert json.loads(health.model_dump_json())["last_heard_at"] == TS_JSON
    assert health.last_heard_at == precise  # Python keeps full precision


def test_iso_utc_ms_format() -> None:
    assert iso_utc_ms(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2026-01-02T03:04:05.000Z"


def test_models_are_frozen_and_forbid_extra_fields() -> None:
    level = BookLevel(price=Decimal("1"), size=Decimal("1"))
    with pytest.raises(ValidationError):
        level.price = Decimal("2")  # type: ignore[misc]
    with pytest.raises(ValidationError):
        BookLevel(price=Decimal("1"), size=Decimal("1"), extra="x")  # type: ignore[call-arg]
    assert level.evolve(price=Decimal("2")).price == Decimal("2")


# --------------------------------------------------------------------------- OrderRequest


def _request(**overrides: object) -> OrderRequest:
    values: dict[str, object] = {
        "client_id": "123",
        "venue": "lighter",
        "account": "main",
        "symbol": "sol-perp",
        "side": "buy",
        "price": "110.30",
        "size": "0.1",
    }
    values.update(overrides)
    return OrderRequest.model_validate(values)


def test_order_request_defaults_and_symbol_normalised() -> None:
    request = _request()
    assert request.symbol == "SOL-PERP"
    assert request.order_type == OrderType.LIMIT
    assert request.time_in_force == TimeInForce.GTC
    assert request.post_only is False
    assert request.reduce_only is False


def test_post_only_sets_time_in_force() -> None:
    assert _request(post_only=True).time_in_force == TimeInForce.POST_ONLY
    both = _request(post_only=True, time_in_force="post_only")
    assert both.post_only is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"post_only": True, "time_in_force": "gtc"},
        {"post_only": True, "time_in_force": "ioc"},
        {"time_in_force": "post_only"},
        {"post_only": False, "time_in_force": "post_only"},
    ],
)
def test_post_only_mismatch_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _request(**overrides)


BAD_CLIENT_IDS = [
    "",
    "0",  # Lighter uses 0 for "no client ID"; our counter starts at 1
    "01",  # a leading zero would give two spellings of one ID
    "-1",
    "1.5",
    "1e3",
    " 1",
    "1 ",
    "1\n",
    "abc",
    "g1r3",  # the old alphanumeric format: cannot be carried by Lighter or RISEx
    "has-dash",
    "x" * 33,
    "١٢",  # Arabic-Indic digits: int() would read them as 12
    str(2**48),  # one above the uint48 maximum (Lighter's client_order_index)
    "9" * 15,  # matches the 15-digit pattern but overflows 48 bits
    "1" * 16,
]


@pytest.mark.parametrize("client_id", BAD_CLIENT_IDS, ids=repr)
def test_client_id_format(client_id: str) -> None:
    with pytest.raises(ValidationError):
        _request(client_id=client_id)


@pytest.mark.parametrize("client_id", ["1", "42", "281474976710655"])
def test_client_id_accepts_every_uint48_value(client_id: str) -> None:
    assert _request(client_id=client_id).client_id == client_id
    assert int(client_id) <= MAX_CLIENT_ID == 2**48 - 1


@pytest.mark.parametrize("client_id", [*BAD_CLIENT_IDS, None, 5, 2**40, b"5"], ids=repr)
def test_is_valid_client_id_refuses_what_the_field_refuses(client_id: object) -> None:
    # The helper money.validate_order uses for model_construct requests agrees with the field.
    assert is_valid_client_id(client_id) is False


@pytest.mark.parametrize("client_id", ["1", "42", "281474976710655"])
def test_is_valid_client_id_accepts_what_the_field_accepts(client_id: str) -> None:
    assert is_valid_client_id(client_id) is True
    assert _request(client_id=client_id).client_id == client_id


def test_client_id_is_a_string_not_a_number() -> None:
    # Kept as text so it round-trips exactly through JSON and the database.
    with pytest.raises(ValidationError):
        _request(client_id=5)


def test_client_id_encodes_reversibly_for_every_venue() -> None:
    # The encodings the adapters will use (see the ClientId comment in app.domain.models):
    # the largest ID still fits each venue's field, and decodes back to itself.
    n = MAX_CLIENT_ID
    assert n < 2**48  # Lighter client_order_index (uint48)
    assert n < 2**63  # RISEx uint64, OKX echoes clOrdId on fills only as a positive int64
    cloid = "0x" + format(n, "032x")  # Hyperliquid: 0x + 32 hex characters
    assert len(cloid) == 34
    assert int(cloid, 16) == n


@pytest.mark.parametrize("field", ["price", "size"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_order_request_price_and_size_must_be_positive(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        _request(**{field: value})


def test_bad_symbol_rejected() -> None:
    with pytest.raises(ValidationError) as exc:
        _request(symbol="SOLUSDT")
    assert "Unrecognised symbol" in str(exc.value)


def test_unknown_venue_rejected() -> None:
    with pytest.raises(ValidationError):
        _request(venue="ftx")


# --------------------------------------------------------------------------- other validators


def test_order_filled_size_cannot_exceed_size() -> None:
    order = sample_models()[1]
    data = order.model_dump()
    data["filled_size"] = Decimal("0.2")
    with pytest.raises(ValidationError):
        Order.model_validate(data)
    data["filled_size"] = Decimal("-0.1")
    with pytest.raises(ValidationError):
        Order.model_validate(data)


def test_order_filled_size_defaults_to_zero() -> None:
    data = sample_models()[1].model_dump()
    del data["filled_size"]
    data["avg_fill_price"] = None
    data["state"] = OrderState.RESTING  # nothing filled yet
    assert Order.model_validate(data).filled_size == Decimal("0")


def _book(bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> OrderBook:
    return OrderBook(
        venue=VenueId.LIGHTER,
        symbol="SOL-PERP",
        bids=[BookLevel(price=p, size=s) for p, s in bids],  # type: ignore[arg-type]
        asks=[BookLevel(price=p, size=s) for p, s in asks],  # type: ignore[arg-type]
        ts=TS,
        received_at=TS,
    )


def test_order_book_sides_are_immutable_tuples() -> None:
    # One snapshot is shared by several consumers; none may edit it in place.
    book = _book([("101", "1"), ("100", "1")], [("102", "1")])
    assert isinstance(book.bids, tuple)
    assert isinstance(book.asks, tuple)
    with pytest.raises(AttributeError):
        book.bids.insert(0, BookLevel(price=Decimal("50"), size=Decimal("1")))  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        book.asks.clear()  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        book.bids[0] = BookLevel(price=Decimal("50"), size=Decimal("1"))  # type: ignore[index]
    assert [level.price for level in book.bids] == [Decimal("101"), Decimal("100")]
    # JSON still has arrays, and a round trip (and evolve) gives an equal book back.
    data = json.loads(book.model_dump_json())
    assert isinstance(data["bids"], list)
    assert OrderBook.model_validate_json(book.model_dump_json()) == book
    assert book.evolve(seq=7).bids == book.bids


def test_order_book_sorting() -> None:
    _book([("101", "1"), ("100", "1")], [("102", "1"), ("103", "1")])
    _book([], [])
    with pytest.raises(ValidationError, match="bids"):
        _book([("100", "1"), ("101", "1")], [])
    with pytest.raises(ValidationError, match="asks"):
        _book([], [("103", "1"), ("102", "1")])
    with pytest.raises(ValidationError, match="bids"):
        _book([("100", "1"), ("100", "2")], [])


@pytest.mark.parametrize(
    ("bids", "asks"),
    [
        ([("101", "1")], [("100", "1")]),  # crossed: best bid above best ask
        ([("111", "1"), ("100", "1")], [("110", "1"), ("120", "1")]),  # crossed at the top
        ([("100", "1")], [("100", "2")]),  # locked: best bid == best ask
    ],
    ids=["crossed", "crossed-deeper-book", "locked"],
)
def test_crossed_or_locked_book_is_refused(
    bids: list[tuple[str, str]], asks: list[tuple[str, str]]
) -> None:
    # On one venue this means a missed or misapplied delta: the paper-fill simulator would
    # fill both sides at prices that never existed. The adapter must resync instead.
    with pytest.raises(ValidationError, match=r"crossed or locked book .*resync"):
        _book(bids, asks)


def test_normal_and_one_sided_books_are_accepted() -> None:
    book = _book([("100.00", "1"), ("99.99", "2")], [("100.01", "1"), ("100.02", "3")])
    assert (book.bids[0].price, book.asks[0].price) == (Decimal("100.00"), Decimal("100.01"))
    assert _book([("100", "1")], []).asks == ()  # one side empty: nothing to compare
    assert _book([], [("100", "1")]).bids == ()


@pytest.mark.parametrize("size", ["0", "0.000", "-0"])
def test_zero_size_book_level_is_refused(size: str) -> None:
    # In a snapshot, a size-0 level is a deleted level that was never removed.
    with pytest.raises(ValidationError):
        BookLevel(price=Decimal("100"), size=size)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        _book([("100", size)], [("101", "1")])


@pytest.mark.parametrize(
    ("o", "h", "low", "c"),
    [
        ("110", "109", "108", "109"),  # open above high
        ("110", "112", "111", "111"),  # open below low
        ("110", "112", "109", "113"),  # close above high
        ("110", "112", "109", "108"),  # close below low
        ("110", "108", "112", "110"),  # high below low
    ],
)
def test_candle_high_low_validation(o: str, h: str, low: str, c: str) -> None:
    with pytest.raises(ValidationError):
        Candle(
            venue=VenueId.BINANCE,
            symbol="SOL-PERP",
            timeframe=Timeframe.M1,
            open_time=TS,
            open=o,  # type: ignore[arg-type]
            high=h,  # type: ignore[arg-type]
            low=low,  # type: ignore[arg-type]
            close=c,  # type: ignore[arg-type]
            volume="1",  # type: ignore[arg-type]
            closed=True,
        )


def _candle(**overrides: object) -> Candle:
    values: dict[str, object] = {
        "venue": "binance",
        "symbol": "SOL-PERP",
        "timeframe": "1m",
        "open_time": TS,
        "open": "110",
        "high": "112",
        "low": "109",
        "close": "111",
        "volume": "1",
        "closed": False,
    }
    values.update(overrides)
    return Candle.model_validate(values)


def test_candle_closed_flag_is_required() -> None:
    # Venues send the still-forming candle with the closed ones. A default would let an
    # adapter that forgets the flag pass a partial bar off as final to the signals.
    assert _candle(closed=False).closed is False
    assert _candle(closed=True).closed is True
    values = _candle().model_dump()
    del values["closed"]
    with pytest.raises(ValidationError, match="closed"):
        Candle.model_validate(values)


def test_venue_health_latency_non_negative() -> None:
    with pytest.raises(ValidationError):
        VenueHealth(id=VenueId.OKX, connected=True, latency_ms=-1)


def test_funding_interval_positive() -> None:
    with pytest.raises(ValidationError):
        FundingRate(
            venue=VenueId.OKX,
            symbol="BTC-PERP",
            rate="0",  # type: ignore[arg-type]
            interval_hours=0,
            ts=TS,
            unit_confirmed=False,
        )


def _funding(**overrides: object) -> FundingRate:
    values: dict[str, object] = {
        "venue": "lighter",
        "symbol": "SOL-PERP",
        "rate": "0.0001",
        "interval_hours": 1,
        "ts": TS,
        "unit_confirmed": False,  # Lighter: not confirmed yet (D-059)
    }
    values.update(overrides)
    return FundingRate.model_validate(values)


@pytest.mark.parametrize(
    "rate",
    [
        "0.0001",  # 1 bp per interval
        "-0.04",  # Hyperliquid / RISEx cap: 4% per hour
        "0",
        "0.05",  # the bound itself is allowed
        "-0.05",
    ],
)
def test_funding_rate_fractions_accepted(rate: str) -> None:
    assert _funding(rate=rate).rate == Decimal(rate)


@pytest.mark.parametrize(
    "rate",
    [
        "0.1095",  # Variational's most common value: annualised, read per interval
        "-43.227338",  # Variational KAIA, annualised
        "0.0501",
        "-0.0501",
        "4",  # Lighter's 4% clamp written in percent
    ],
)
def test_funding_rate_unit_slips_refused(rate: str) -> None:
    with pytest.raises(ValidationError, match="fraction per interval"):
        _funding(rate=rate)
    assert Decimal(rate).copy_abs() > MAX_FUNDING_RATE


@pytest.mark.parametrize("symbol", ["LIT/USDC", "SOL/USDT"])
def test_funding_rate_refuses_a_spot_symbol(symbol: str) -> None:
    # Only perps pay funding; a spot symbol here is a mapping bug.
    with pytest.raises(ValidationError, match="not a perp market"):
        _funding(symbol=symbol)


# --------------------------------------------------------------------------- DecimalStr limits


@pytest.mark.parametrize(
    "bad",
    [
        "1_000",  # Python's Decimal() accepts underscores; venues never send them
        "١٢",  # Arabic-Indic digits: Decimal() would read them as 12
        " 12",
        "12 ",
        "1e-50000000",  # 11 characters that would print as 50 MB in plain notation
        "1E+1000",
        "0E+1000",  # zero, but it would still print a thousand zeros
        "1" * 51,  # more digits than the money math keeps
        "0x10",
        "",
    ],
)
def test_decimal_strings_must_be_plain_and_bounded(bad: str) -> None:
    with pytest.raises(ValidationError):
        BookLevel.model_validate({"price": bad, "size": "1"})
    with pytest.raises(ValidationError):
        BookLevel.model_validate_json(json.dumps({"price": bad, "size": "1"}))


# Decimal(<float>) is the float's exact binary value, e.g. Decimal(110.3) is
# 110.2999999999999971578290569595992565155029296875 (49 digits, so the digit limit alone
# does not catch it). Built here on purpose; never do this in app code.
FLOAT_DERIVED = [
    Decimal(0.3),  # noqa: RUF032
    Decimal(110.3),  # noqa: RUF032
    Decimal(110.7),  # noqa: RUF032
    Decimal(82626.35),  # noqa: RUF032
    Decimal(0.000123),  # noqa: RUF032
]


@pytest.mark.parametrize("value", FLOAT_DERIVED, ids=str)
def test_float_derived_decimal_rejected(value: Decimal) -> None:
    assert looks_float_derived(value)
    with pytest.raises(ValidationError, match="looks like a float converted to Decimal"):
        BookLevel(price=value, size=Decimal("1"))


@pytest.mark.parametrize(
    "text",
    [
        "111.149000000000000000",  # RISEx-style 18 decimals
        "0.00000001",
        "82626.35",
        "110.30",
        "1E+30",
        "0.5000000000000000000000",  # exactly a float, but written as a decimal would be
        "123456789012.123456789",
    ],
)
def test_real_decimal_strings_are_not_mistaken_for_floats(text: str) -> None:
    value = Decimal(text)
    assert not looks_float_derived(value)
    assert BookLevel(price=value, size=Decimal("1")).price == value


def test_decimal_math_results_are_not_mistaken_for_floats() -> None:
    with localcontext() as ctx:
        ctx.prec = 50
        computed = [
            Decimal(1) / Decimal(3),
            Decimal("110.25") / 2,
            Decimal("0.01") / 1024,
            Decimal(500) / Decimal("110.37"),
            Decimal(0.5),  # noqa: RUF032 - an exact float is harmless (no noise digits)
        ]
    for value in computed:
        assert not looks_float_derived(value), value
        assert BookLevel(price=value, size=Decimal("1")).price == value


def test_huge_int_rejected() -> None:
    with pytest.raises(ValidationError):
        BookLevel(price=10**40, size=Decimal("1"))  # type: ignore[arg-type]


def test_decimal_limits_still_accept_real_values() -> None:
    third = Decimal(1) / Decimal(3)  # 28 digits in the default context
    assert BookLevel(price=third, size=Decimal("1")).price == third
    with localcontext() as ctx:
        ctx.prec = 50
        fifty_digits = Decimal(1) / Decimal(3)
    assert len(fifty_digits.as_tuple().digits) == 50
    assert BookLevel(price=fifty_digits, size=Decimal("1")).price == fifty_digits
    level = BookLevel.model_validate_json('{"price": "0.00000001", "size": "1"}')
    assert json.loads(level.model_dump_json()) == {"price": "0.00000001", "size": "1"}
    # A negative zero is accepted where 0 is (here a minimum size) and prints without "-".
    meta = _meta(min_size="-0.0E0")
    assert json.loads(meta.model_dump_json())["min_size"] == "0.0"
    assert BookLevel(price="1E+30", size="+.5").size == Decimal("0.5")  # type: ignore[arg-type]
    assert Balance(
        venue=VenueId.OKX,
        account="main",
        asset="USDT",
        total="-12.50",  # type: ignore[arg-type]
        available="1e-8",  # type: ignore[arg-type]
        updated_at=TS,
    ).available == Decimal("0.00000001")


# --------------------------------------------------------------------------- account


ACCOUNT_SAMPLES = {
    "OrderRequest": 0,
    "Order": 1,
    "Fill": 2,
    "Balance": 3,
    "Position": 4,
}


@pytest.mark.parametrize("name", list(ACCOUNT_SAMPLES))
def test_account_required_and_non_empty(name: str) -> None:
    model = sample_models()[ACCOUNT_SAMPLES[name]]
    data = model.model_dump()
    data["account"] = ""
    with pytest.raises(ValidationError):
        type(model).model_validate(data)
    del data["account"]
    with pytest.raises(ValidationError) as exc:
        type(model).model_validate(data)
    assert "account" in str(exc.value)


BAD_ACCOUNTS = [" ", "\n", "main ", " main", "main\n", "Main", "MAIN", "main\u200b", "-x", "a" * 33]
GOOD_ACCOUNTS = ["main", "grid-sol", "grid1", "a", "1", "a" * 32]


@pytest.mark.parametrize("name", list(ACCOUNT_SAMPLES))
@pytest.mark.parametrize("account", BAD_ACCOUNTS, ids=repr)
def test_bad_account_labels_rejected_not_fixed(name: str, account: str) -> None:
    # Rejected, never silently stripped or lowercased: "main " must not quietly become a
    # second account, and a silent fix could merge two configured accounts.
    model = sample_models()[ACCOUNT_SAMPLES[name]]
    with pytest.raises(ValidationError):
        type(model).model_validate({**model.model_dump(), "account": account})


@pytest.mark.parametrize("name", list(ACCOUNT_SAMPLES))
@pytest.mark.parametrize("account", GOOD_ACCOUNTS)
def test_good_account_labels_kept(name: str, account: str) -> None:
    model = sample_models()[ACCOUNT_SAMPLES[name]]
    again = type(model).model_validate({**model.model_dump(), "account": account})
    assert again.account == account  # type: ignore[attr-defined]


def test_account_pattern_is_anchored() -> None:
    assert ACCOUNT_PATTERN.startswith("^")
    assert ACCOUNT_PATTERN.endswith("$")


def test_account_is_kept() -> None:
    assert _request(account="grid-sol").account == "grid-sol"


# --------------------------------------------------------------------------- asset codes


def _fill(**overrides: object) -> Fill:
    data = sample_models()[2].model_dump()
    data.update(overrides)
    return Fill.model_validate(data)


def _balance(**overrides: object) -> Balance:
    data = sample_models()[3].model_dump()
    data.update(overrides)
    return Balance.model_validate(data)


def test_fee_and_balance_assets_are_normalised() -> None:
    # Fees and balances are summed per asset: "usdc" and "USDC" must be one asset.
    assert _fill(fee_asset="usdc").fee_asset == "USDC"
    assert _balance(asset=" usdt ").asset == "USDT"


@pytest.mark.parametrize("asset", ["", " ", "US-DT", "ſol", "USDT\u200b", "X" * 21])
def test_bad_fee_and_balance_assets_rejected(asset: str) -> None:
    with pytest.raises(ValidationError):
        _fill(fee_asset=asset)
    with pytest.raises(ValidationError):
        _balance(asset=asset)


# --------------------------------------------------------------------------- Order: foreign orders


def _order(**overrides: object) -> Order:
    data = sample_models()[1].model_dump()
    data.update(overrides)
    return Order.model_validate(data)


def test_foreign_order_without_client_id_is_valid() -> None:
    order = _order(client_id=None, venue_client_id=None, venue_order_id="123")
    assert order.client_id is None
    again = Order.model_validate_json(order.model_dump_json())
    assert again == order
    assert json.loads(order.model_dump_json())["client_id"] is None


@pytest.mark.parametrize(
    "venue_client_id",
    ["autoclose-123", "0x1234567890abcdef1234567890abcdef", "web_8f3a2b1c", "x-Q1w2e3r4"],
)
def test_foreign_order_keeps_raw_venue_client_id(venue_client_id: str) -> None:
    order = _order(client_id=None, venue_client_id=venue_client_id, venue_order_id="9")
    assert order.venue_client_id == venue_client_id


def test_order_needs_client_id_or_venue_order_id() -> None:
    with pytest.raises(ValidationError, match="client_id or venue_order_id"):
        _order(client_id=None, venue_order_id=None)
    assert _order(venue_order_id=None).client_id == "3"  # ours, not acknowledged yet


@pytest.mark.parametrize(
    "client_id", ["autoclose-123", "web_8f3a2b1c", "x" * 33, "0x00000000000000000000000000000003"]
)
def test_order_client_id_stays_strict_when_claimed_as_ours(client_id: str) -> None:
    with pytest.raises(ValidationError):
        _order(client_id=client_id)


def test_fill_client_id_follows_the_same_split() -> None:
    fill = sample_models()[2]
    data = fill.model_dump()
    data["client_id"] = "autoclose-123"
    with pytest.raises(ValidationError):
        Fill.model_validate(data)
    data["client_id"] = None
    data["venue_client_id"] = "autoclose-123"
    data["venue_order_id"] = "9"  # a foreign fill still names its order
    assert Fill.model_validate(data).venue_client_id == "autoclose-123"


def test_taker_fill_fee_cannot_be_negative() -> None:
    # Fill.fee is the AMOUNT paid (positive) or a rebate (negative); only a maker fill can
    # earn a rebate. OKX reports a charged fee as negative: unflipped, every taker fee would
    # count as income.
    with pytest.raises(ValidationError, match="taker fill cannot have a negative fee"):
        _fill(liquidity="taker", fee="-0.0009")
    assert _fill(liquidity="taker", fee="0.0009").fee == Decimal("0.0009")
    assert _fill(liquidity="taker", fee="0").fee == 0
    assert _fill(liquidity="maker", fee="-0.0009").fee == Decimal("-0.0009")  # a rebate
    assert _fill(liquidity="maker", fee="0.0009").fee == Decimal("0.0009")


def test_fill_needs_an_order_link() -> None:
    with pytest.raises(ValidationError, match="client_id or venue_order_id"):
        _fill(client_id=None, venue_order_id=None)
    assert _fill(client_id=None, venue_order_id="oid-1").venue_order_id == "oid-1"
    assert _fill(venue_order_id=None).client_id == "3"


# --------------------------------------------------------------------------- self-contradictions


def _meta(**overrides: object) -> MarketMeta:
    values: dict[str, object] = {
        "venue": "lighter",
        "symbol": "SOL-PERP",
        "market_type": "perp",
        "base": "SOL",
        "quote": "USDC",
        "tick_size": "0.001",
        "lot_size": "0.001",
        "min_size": "0.001",
        "min_notional": "10",
        "maker_fee": "0",
        "taker_fee": "0.0002",
    }
    values.update(overrides)
    return MarketMeta.model_validate(values)


def _budget(**overrides: object) -> RateLimitBudget:
    values: dict[str, object] = {
        "venue": "binance",
        "limit": 10,
        "remaining": 5,
        "window_seconds": 60,
        "updated_at": TS,
    }
    values.update(overrides)
    return RateLimitBudget.model_validate(values)


REJECTED = {
    "limit order without price": lambda: _order(price=None),
    "zero price": lambda: _order(price="0"),
    "negative price": lambda: _order(price="-5"),
    "negative avg fill price": lambda: _order(avg_fill_price="-1"),
    "post_only with gtc": lambda: _order(post_only=True, time_in_force="gtc"),
    "post_only tif without flag": lambda: _order(post_only=False, time_in_force="post_only"),
    "filled with nothing filled": lambda: _order(state="filled", filled_size="0"),
    "filled but not fully": lambda: _order(state="filled", filled_size="0.05"),
    "resting fully filled": lambda: _order(state="resting", filled_size="0.100"),
    "resting partly filled": lambda: _order(state="resting", filled_size="0.04"),
    "pending partly filled": lambda: _order(state="pending", filled_size="0.04"),
    "rejected with a fill": lambda: _order(state="rejected", filled_size="0.04"),
    "partially_filled with none": lambda: _order(state="partially_filled", filled_size="0"),
    "partially_filled with all": lambda: _order(state="partially_filled", filled_size="0.100"),
    "cancelled fully filled": lambda: _order(state="cancelled", filled_size="0.100"),
    "market order post_only (Order)": lambda: _order(order_type="market"),
    "market order post_only (request)": lambda: _request(order_type="market", post_only=True),
    "market order post_only tif": lambda: _request(
        order_type="market", post_only=True, time_in_force="post_only"
    ),
    "spot meta for a perp symbol": lambda: _meta(market_type="spot"),
    "base does not match symbol": lambda: _meta(base="BTC"),
    "empty quote": lambda: _meta(quote=""),
    "spot quote does not match": lambda: _meta(symbol="SOL/USDC", market_type="spot", quote="USDT"),
    "bad asset characters": lambda: _meta(base="S-OL"),
    "negative max leverage": lambda: _meta(max_leverage="-3"),
    "zero max leverage": lambda: _meta(max_leverage="0"),
    "zero max price sig figs": lambda: _meta(max_price_sig_figs=0),
    "bool max price sig figs": lambda: _meta(max_price_sig_figs=True),
    "string max price sig figs": lambda: _meta(max_price_sig_figs="5"),
    "remaining above limit": lambda: _budget(limit=10, remaining=50),
    # Empty IDs are mapping bugs: an empty fill_id would make every such fill a "duplicate".
    "fill with empty fill_id": lambda: _fill(fill_id=""),
    "fill with no order link": lambda: _fill(client_id=None, venue_order_id=None),
    "fill with empty venue_order_id": lambda: _fill(client_id=None, venue_order_id=""),
    "fill with empty fee asset": lambda: _fill(fee_asset=""),
    "balance with empty asset": lambda: _balance(asset=""),
    "foreign order with empty venue_order_id": lambda: _order(client_id=None, venue_order_id=""),
    # D-027: BASE-PERP has one settle coin per venue; another coin is another contract.
    "binance perp settling in USDC": lambda: _meta(venue="binance", quote="USDC"),
    "hyperliquid perp settling in USDT": lambda: _meta(venue="hyperliquid", quote="USDT"),
    "okx perp settling in BTC": lambda: _meta(venue="okx", quote="BTC"),
    "lighter perp settling in USDT": lambda: _meta(quote="USDT"),
    # Fees are fractions; these are unit or sign slips.
    "fees given in bps": lambda: _meta(maker_fee="-3", taker_fee="5"),
    "maker fee given in bps": lambda: _meta(maker_fee="2"),
    "taker fee given in percent": lambda: _meta(taker_fee="0.05"),
    "Lighter percent fee read as a fraction": lambda: _meta(taker_fee="0.028"),
    "taker fee per million": lambda: _meta(taker_fee="300"),
    "OKX sign not flipped": lambda: _meta(maker_fee="-0.0002", taker_fee="-0.0005"),
    "huge rebate": lambda: _meta(maker_fee="-0.02"),
    "maker fee just above the cap": lambda: _meta(maker_fee="0.0051"),
    "taker fee just above the cap": lambda: _meta(taker_fee="0.0051"),
    "rebate just beyond the cap": lambda: _meta(maker_fee="-0.0011"),
}


@pytest.mark.parametrize("name", list(REJECTED))
def test_self_contradictory_models_rejected(name: str) -> None:
    with pytest.raises(ValidationError):
        REJECTED[name]()


def test_valid_edge_cases_accepted() -> None:
    market = _order(
        order_type="market",
        time_in_force="ioc",
        post_only=False,
        price=None,
        state="filled",
        filled_size="0.100",
    )
    assert market.price is None
    bounded = market.evolve(price=Decimal("111.5"))
    assert Order.model_validate(bounded.model_dump()).price == Decimal("111.5")
    cancelled = _order(state="cancelled", filled_size="0.040")  # partial fill, then cancel
    assert cancelled.state == OrderState.CANCELLED
    assert _order(state="pending", filled_size="0", avg_fill_price=None).filled_size == 0
    perp = _meta(base="sol", quote="usdc")  # a perp's quote is the settle coin
    assert (perp.base, perp.quote) == ("SOL", "USDC")
    spot = _meta(symbol="lit/usdc", market_type="spot", base="LIT", quote="USDC")
    assert spot.symbol == "LIT/USDC"
    # A spot market's quote is the symbol's quote, whatever the venue's perp settle coin.
    assert _meta(venue="binance", symbol="SOL/USDC", market_type="spot").quote == "USDC"
    assert _budget(limit=10, remaining=10).remaining == 10
    # Each venue's own perp settle coin (D-027).
    assert _meta(venue="binance", quote="USDT").quote == "USDT"
    assert _meta(venue="hyperliquid", quote="usdc").quote == "USDC"
    # Fee edges: a normal rebate, zero, and the inclusive bounds.
    assert _meta(maker_fee="-0.0001").maker_fee == Decimal("-0.0001")
    assert _meta(maker_fee="0", taker_fee="0").taker_fee == 0
    edges = _meta(maker_fee="-0.001", taker_fee="0.005")
    assert (edges.maker_fee, edges.taker_fee) == (Decimal("-0.001"), Decimal("0.005"))
    assert _meta(maker_fee="0.001", taker_fee="0.001").maker_fee == Decimal("0.001")


def test_every_venue_has_a_perp_settle_coin() -> None:
    assert set(PERP_SETTLE_COIN) == set(VenueId)
    for venue, coin in PERP_SETTLE_COIN.items():
        assert _meta(venue=venue, quote=coin).quote == coin


def test_max_price_sig_figs_defaults_to_none() -> None:
    assert _meta().max_price_sig_figs is None
    assert _meta(max_price_sig_figs=5).max_price_sig_figs == 5
    meta = _meta(max_price_sig_figs=5)
    assert MarketMeta.model_validate_json(meta.model_dump_json()) == meta


def test_symbol_fields_reject_unicode_look_alikes() -> None:
    with pytest.raises(ValidationError):
        _request(symbol="ſol-perp")  # long s: upper() would turn it into "SOL-PERP"
    with pytest.raises(ValidationError):
        _meta(base="ſol")


# --------------------------------------------------------------------------- evolve


def test_evolve_runs_every_validator() -> None:
    order = sample_models()[1]  # partially filled: 0.040 of 0.100
    with pytest.raises(ValidationError, match="filled_size == size"):
        order.evolve(state=OrderState.FILLED)  # "filled" with 0.060 unfilled
    with pytest.raises(ValidationError, match="not floats"):
        order.evolve(price=110.3)
    with pytest.raises(ValidationError):
        order.evolve(stat="filled")  # a typo is an error, not silently ignored
    with pytest.raises(ValidationError):
        BookLevel(price=Decimal("1"), size=Decimal("1")).evolve(price=Decimal("-5"))
    done = order.evolve(state=OrderState.FILLED, filled_size=order.size)
    assert done.state == OrderState.FILLED
    assert done.filled_size == order.size
    assert order.state == OrderState.PARTIALLY_FILLED  # the original is unchanged


def test_evolve_converts_like_construction() -> None:
    order = sample_models()[1]
    cancelled = order.evolve(state="cancelled", price="110.40")
    assert cancelled.state is OrderState.CANCELLED
    assert cancelled.price == Decimal("110.40")


@pytest.mark.parametrize("model", sample_models(), ids=lambda m: type(m).__name__)
def test_evolve_without_changes_returns_an_equal_model(model: BaseModel) -> None:
    assert model.evolve() == model  # type: ignore[attr-defined]


@pytest.mark.parametrize("kwargs", [{}, {"update": {"state": "filled", "price": 110.3}}])
def test_deprecated_copy_is_disabled(kwargs: dict[str, object]) -> None:
    # Pydantic's v1-style copy(update=...) would return a "filled" order with nothing filled
    # and a float price, with only a deprecation warning.
    order = sample_models()[1]
    with pytest.raises(TypeError, match="use evolve"):
        order.copy(**kwargs)  # type: ignore[arg-type]
    assert order.state == OrderState.PARTIALLY_FILLED


def test_pydantic_v1_style_calls_fail_the_tests() -> None:
    # pyproject's filterwarnings turns PydanticDeprecatedSince20 into an error, so a v1-style
    # call (several skip validators) cannot creep into the code with only a warning.
    with pytest.raises(PydanticDeprecatedSince20):
        sample_models()[1].dict()  # type: ignore[deprecated]


def test_model_copy_with_update_is_validated_too() -> None:
    # Pydantic's model_copy(update=...) would skip every validator; ours routes it through
    # evolve(), so the unsafe path cannot slip back in.
    order = sample_models()[1]
    with pytest.raises(ValidationError):
        order.model_copy(update={"state": OrderState.FILLED})
    with pytest.raises(ValidationError):
        order.model_copy(update={"stat": "x"})
    assert order.model_copy() == order
    assert order.model_copy(deep=True) == order


# --------------------------------------------------------------------------- Phase 4: D-105
# The trading models (OrderRequest, Order, Fill, Position, Balance) use ExactDecimalStr: the
# same bounds and wire format without the float fingerprint, because they only ever hold
# engine-computed values or a venue's own text. Everything parsed from outside keeps it.

EXACT_BINARY = Decimal("1234567890.00390625")  # exact, but it matches the fingerprint
FLOAT_MADE = Decimal(110.3)  # noqa: RUF032 - on purpose: the fingerprint's own example


def _models_by_name() -> dict[str, BaseModel]:
    return {type(model).__name__: model for model in sample_models()}


EXACT_FIELDS = {
    "OrderRequest": ["price", "size"],
    "Order": ["price", "size", "filled_size", "avg_fill_price"],
    "Fill": ["price", "size", "fee"],
    "Position": [
        "size",
        "entry_price",
        "mark_price",
        "unrealized_pnl",
        "liquidation_price",
        "leverage",
    ],
    "Balance": ["total", "available"],
}


@pytest.mark.parametrize(
    ("name", "field"), [(name, field) for name, fields in EXACT_FIELDS.items() for field in fields]
)
def test_trading_model_money_fields_accept_exact_binary_fractions(name: str, field: str) -> None:
    assert looks_float_derived(EXACT_BINARY)
    model = _models_by_name()[name]
    changes: dict[str, object] = {field: EXACT_BINARY}
    if name == "Order":
        # Keep the order self-consistent: a resting order with nothing filled.
        changes = {
            "state": OrderState.RESTING,
            "filled_size": Decimal("0"),
            "avg_fill_price": None,
            "size": EXACT_BINARY + 1,
            field: EXACT_BINARY if field != "filled_size" else Decimal("0"),
        }
    rebuilt = model.evolve(**changes)  # type: ignore[attr-defined]
    if not (name == "Order" and field == "filled_size"):
        assert getattr(rebuilt, field) == EXACT_BINARY
    # The wire format is unchanged: a plain string.
    assert '"1234567890.00390625"' in rebuilt.model_dump_json() or field == "filled_size"


def test_exact_fields_keep_bounds_and_refuse_floats() -> None:
    order = _models_by_name()["Order"]
    with pytest.raises(ValidationError, match="not floats"):
        order.evolve(price=110.3)  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        order.evolve(price=Decimal("1E+31"))  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        order.evolve(price=Decimal("1." + "1" * 50))  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        order.evolve(price=Decimal("NaN"))  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        _models_by_name()["Balance"].evolve(total=True)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "name", ["MarketMeta", "OrderBook", "Trade", "Candle", "FundingRate", "Ticker"]
)
def test_parsed_market_models_still_refuse_float_made_decimals(name: str) -> None:
    model = _models_by_name()[name]
    field = {
        "MarketMeta": "tick_size",
        "Trade": "price",
        "Candle": "close",
        "FundingRate": "rate",
        "Ticker": "mark",
    }.get(name)
    if name == "OrderBook":
        data = model.model_dump()
        data["bids"] = [{"price": FLOAT_MADE, "size": Decimal("1")}]
        data["asks"] = [{"price": Decimal("111"), "size": Decimal("1")}]
        with pytest.raises(ValidationError, match="looks like a float converted to Decimal"):
            OrderBook.model_validate(data)
        return
    assert field is not None
    value = Decimal(0.0003) if name == "FundingRate" else FLOAT_MADE  # noqa: RUF032
    changes: dict[str, object] = {field: value}
    if name == "Candle":
        changes = {"close": FLOAT_MADE, "high": Decimal("112"), "low": Decimal("109")}
    with pytest.raises(ValidationError, match="looks like a float converted to Decimal"):
        model.evolve(**changes)  # type: ignore[attr-defined]


def test_the_trading_models_accept_a_float_made_value_within_bounds() -> None:
    # Documented on purpose (D-105): the models do not refuse Decimal(110.3) any more; the order
    # gate's tick check does (test_money: test_a_float_made_price_is_refused_by_check_6).
    request = _models_by_name()["OrderRequest"].evolve(price=FLOAT_MADE)  # type: ignore[attr-defined]
    assert request.price == FLOAT_MADE
