"""jsonparse: venue JSON straight to Decimal (never through float), explicit time units."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import VenueId
from app.venues.common.jsonparse import (
    dec,
    loads,
    ms_to_dt,
    opt_dec,
    quantize_step,
    s_to_dt,
    us_to_dt,
)
from app.venues.errors import VenueDataError


def test_json_floats_become_decimals_from_their_text() -> None:
    data = loads('{"px": 109.633, "sz": 88.12800000000004, "n": 7, "e": 1e-8, "s": "1.10"}')
    assert data["px"] == Decimal("109.633")
    assert str(data["px"]) == "109.633"  # not 109.632999999999995566...
    assert data["sz"] == Decimal("88.12800000000004")
    assert data["n"] == 7 and isinstance(data["n"], int)
    assert data["e"] == Decimal("1e-8")
    assert data["s"] == "1.10"  # strings stay strings


@pytest.mark.parametrize("text", ['{"x": NaN}', '{"x": Infinity}', "[-Infinity]"])
def test_nan_and_infinity_are_refused(text: str) -> None:
    with pytest.raises(VenueDataError, match="not a number") as exc:
        loads(text, venue=VenueId.LIGHTER)
    assert exc.value.field == "json"
    assert exc.value.venue == VenueId.LIGHTER


def test_bytes_must_be_strict_utf8() -> None:
    assert loads('{"a": "ü"}'.encode()) == {"a": "ü"}
    with pytest.raises(VenueDataError, match="UTF-8"):
        loads(b'{"a": "\xff"}')


@pytest.mark.parametrize("text", ["", "not json", "{", "Websocket connection established."])
def test_invalid_json_is_a_venue_data_error(text: str) -> None:
    with pytest.raises(VenueDataError, match="not valid JSON"):
        loads(text)
    assert issubclass(VenueDataError, ValueError)


def test_a_huge_frame_is_not_quoted_whole() -> None:
    with pytest.raises(VenueDataError) as exc:
        loads("x" * 100_000)
    assert len(str(exc.value)) < 300


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("109.66", Decimal("109.66")),
        ("-0.0000041462", Decimal("-0.0000041462")),
        ("1e-8", Decimal("1e-8")),
        (Decimal("109.633"), Decimal("109.633")),
        (42, Decimal("42")),
        ("0", Decimal("0")),
    ],
)
def test_dec_accepts_numbers(value: object, expected: Decimal) -> None:
    assert dec(value, field="px") == expected


@pytest.mark.parametrize(
    "value",
    [True, False, 1.5, None, "", " 1", "1_000", "NaN", "١٢", "abc", [1], Decimal("NaN")],
)
def test_dec_refuses_everything_else(value: object) -> None:
    with pytest.raises(VenueDataError) as exc:
        dec(value, field="px", venue=VenueId.BINANCE)
    assert exc.value.field == "px"
    assert exc.value.venue == VenueId.BINANCE


def test_dec_refuses_float_derived_and_huge_values() -> None:
    with pytest.raises(VenueDataError, match="float"):
        dec(Decimal(110.3), field="px")  # noqa: RUF032 - a float-built Decimal, on purpose
    with pytest.raises(VenueDataError, match="out of range"):
        dec("1e400", field="px")


def test_opt_dec() -> None:
    assert opt_dec(None, field="mid") is None
    assert opt_dec("", field="mid") is None
    assert opt_dec("1.5", field="mid") == Decimal("1.5")
    with pytest.raises(VenueDataError):
        opt_dec("x", field="mid")


@pytest.mark.parametrize(
    ("value", "step", "expected"),
    [
        ("88.12800000000004", "0.001", "88.128"),
        ("0.0125", "0.001", "0.012"),  # half-even: down to the even digit
        ("0.0135", "0.001", "0.014"),
        ("109.6", "0.01", "109.60"),
        ("12.5", "1", "12"),
        ("13.5", "1", "14"),
        ("1234.5", "10", "1234"),  # step 10 has no decimals: rounds to a whole number
        ("-0.00000415", "0.0000001", "-0.0000042"),
    ],
)
def test_quantize_step(value: str, step: str, expected: str) -> None:
    result = quantize_step(Decimal(value), Decimal(step))
    assert result == Decimal(expected)
    assert str(result) == expected


def test_quantize_step_refuses_a_bad_step() -> None:
    with pytest.raises(ValueError):
        quantize_step(Decimal("1"), Decimal("0"))


def test_time_units_are_explicit_and_exact() -> None:
    expected = datetime(2026, 10, 10, 12, 38, 17, 897000, tzinfo=UTC)
    assert ms_to_dt(1_791_635_897_897) == expected
    assert us_to_dt(1_791_635_897_897_000) == expected
    assert s_to_dt(1_791_635_897) == expected.replace(microsecond=0)
    assert ms_to_dt(0) == datetime(1970, 1, 1, tzinfo=UTC)
    assert ms_to_dt(1_791_635_897_897).tzinfo is UTC


@pytest.mark.parametrize("value", [True, 1.5, "1791635897897", Decimal("1"), None])
def test_time_units_accept_ints_only(value: object) -> None:
    for convert in (ms_to_dt, us_to_dt, s_to_dt):
        with pytest.raises(VenueDataError, match="whole number"):
            convert(value)  # type: ignore[arg-type]


def test_an_absurd_timestamp_is_a_data_error() -> None:
    with pytest.raises(VenueDataError, match="out of range"):
        s_to_dt(10**15)
