"""Phase 4 persistence foundations: DecimalText, the no-Numeric guard and SQLite's settings
(ARCHITECTURE Part 5 §5.3, §5.4; DECISIONS D-004, D-102)."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from helpers import create_schema, query_db, sqlite_url
from sqlalchemy import DECIMAL, REAL, Float, Numeric, select, text
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.base import Base
from app.db.models import FillRow, OrderRow
from app.db.session import SQLITE_BUSY_TIMEOUT_MS, make_engine, make_sessionmaker
from app.db.types import MSG_CORRUPT_DECIMAL, DecimalText

D = Decimal
NOW = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)


@pytest.fixture
async def sessionmaker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    db_path = tmp_path / "phase4.db"
    create_schema(db_path)
    engine = make_engine(sqlite_url(db_path))
    yield make_sessionmaker(engine)
    await engine.dispose()


def _order(**changes: object) -> OrderRow:
    values: dict[str, object] = {
        "mode": "paper",
        "venue": "lighter",
        "account": "main",
        "symbol": "SOL-PERP",
        "client_id": "1",
        "side": "buy",
        "order_type": "limit",
        "time_in_force": "post_only",
        "post_only": True,
        "reduce_only": False,
        "price": D("110.30"),
        "size": D("0.100"),
        "filled_size": D("0"),
        "state": "pending",
        "purpose": "bid",
        "created_at": NOW,
        "sent_at": NOW,
        "updated_at": NOW,
    }
    values.update(changes)
    return OrderRow(**values)


# --------------------------------------------------------------------------- DecimalText

ROUND_TRIPS = [
    (D("110.30"), "110.30"),  # trailing zeros survive
    (D("1E-8"), "0.00000001"),  # plain notation, never "1E-8"
    (D("-0.5"), "-0.5"),
    (D("0"), "0"),
    (D("-0"), "0"),  # no "-0" in the database
    (D("1E+3"), "1000"),
    (D("1234567890123456789012345.6789012345678901234567890"), None),  # 50 digits
]


@pytest.mark.parametrize(("value", "stored"), ROUND_TRIPS, ids=str)
async def test_decimal_text_round_trips_exactly(
    sessionmaker: async_sessionmaker[AsyncSession], value: Decimal, stored: str | None
) -> None:
    async with sessionmaker() as db:
        db.add(_order(price=value if value > 0 else D("1"), filled_size=value))
        await db.commit()
    async with sessionmaker() as db:
        row = (await db.execute(select(OrderRow))).scalar_one()
    expected_text = stored if stored is not None else format(value, "f")
    raw = query_db(
        Path(str(sessionmaker.kw["bind"].url.database)), "SELECT filled_size FROM orders"
    )
    assert raw[0][0] == expected_text
    # Read back exactly what was stored: the same value and the same digits (110.30 stays
    # 110.30; 1E+3 is stored and read back as the plain 1000).
    assert row.filled_size == value
    assert format(row.filled_size, "f") == expected_text


def test_decimal_text_keeps_trailing_zeros_and_plain_notation() -> None:
    column = DecimalText()
    dialect = None
    assert column.process_bind_param(D("110.30"), dialect) == "110.30"  # type: ignore[arg-type]
    assert column.process_bind_param(D("1E-8"), dialect) == "0.00000001"  # type: ignore[arg-type]
    assert column.process_bind_param(None, dialect) is None  # type: ignore[arg-type]
    back = column.process_result_value("110.30", dialect)  # type: ignore[arg-type]
    assert back == D("110.30") and str(back) == "110.30"
    assert column.process_result_value(None, dialect) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [110.3, 110, "110.30", True, False, b"1"], ids=repr)
def test_decimal_text_refuses_anything_but_a_decimal(bad: object) -> None:
    with pytest.raises(TypeError, match="expected a Decimal"):
        DecimalText().process_bind_param(bad, None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [D("NaN"), D("Infinity"), D("-Infinity"), D("1E+31"), D("1E-61"), D("1." + "1" * 50)],
    ids=str,
)
def test_decimal_text_refuses_non_finite_and_out_of_bounds(bad: Decimal) -> None:
    with pytest.raises(ValueError):
        DecimalText().process_bind_param(bad, None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "corrupt", ["1E-8", "110.30 ", " 1", "1.", ".5", "+1", "abc", "", "1_000", "١٢", "NaN", "1\n"]
)
def test_decimal_text_refuses_to_guess_a_corrupt_value(corrupt: str) -> None:
    with pytest.raises(ValueError, match=MSG_CORRUPT_DECIMAL):
        DecimalText().process_result_value(corrupt, None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=MSG_CORRUPT_DECIMAL):
        DecimalText().process_result_value(110.3, None)  # type: ignore[arg-type]


async def test_a_float_is_refused_at_commit(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as db:
        db.add(_order(price=110.3))  # type: ignore[arg-type]
        with pytest.raises(StatementError, match="expected a Decimal"):
            await db.commit()


async def test_a_corrupt_row_fails_loudly(
    sessionmaker: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    async with sessionmaker() as db:
        db.add(_order())
        await db.commit()
    db_path = tmp_path / "phase4.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE orders SET size = '1E-3'")
        conn.commit()
    finally:
        conn.close()
    async with sessionmaker() as db:
        with pytest.raises(ValueError, match=MSG_CORRUPT_DECIMAL):
            (await db.execute(select(OrderRow))).scalar_one()


async def test_a_50_digit_average_is_stored_and_read_back(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    # The exact quotient of a 3-price average has 50 digits at the money maths' precision.
    with localcontext() as ctx:
        ctx.prec = 50
        average = (D("105.32") + D("105.33") + D("105.35")) / 3
    assert len(average.as_tuple().digits) == 50
    async with sessionmaker() as db:
        db.add(_order(avg_fill_price=average))
        await db.commit()
    async with sessionmaker() as db:
        row = (await db.execute(select(OrderRow))).scalar_one()
    assert row.avg_fill_price == average


# --------------------------------------------------------------------------- the metadata guard

FORBIDDEN = (Numeric, Float, DECIMAL, REAL)


def test_no_money_column_is_numeric_or_float() -> None:
    # D-004: on SQLite a Numeric column round-trips through a binary float, silently. Float,
    # REAL and DECIMAL are subclasses of Numeric in SQLAlchemy; each is checked by name too.
    offenders = []
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            column_type = column.type
            impl = getattr(column_type, "impl", None)
            for candidate in (column_type, impl):
                if candidate is not None and isinstance(candidate, FORBIDDEN):
                    offenders.append(f"{table.name}.{column.name}")
    assert offenders == []


def test_the_money_columns_are_decimal_text() -> None:
    money = {
        ("orders", "price"),
        ("orders", "size"),
        ("orders", "filled_size"),
        ("orders", "avg_fill_price"),
        ("fills", "price"),
        ("fills", "size"),
        ("fills", "fee"),
        ("grid_runtime", "realized_pnl"),
        ("grid_lots", "qty_open"),
        ("paper_balances", "total"),
        ("paper_orders", "queue_ahead"),
        ("paper_funding", "payment"),
    }
    tables = Base.metadata.tables
    for table, column in money:
        assert isinstance(tables[table].columns[column].type, DecimalText), (table, column)
    assert isinstance(FillRow.__table__.columns["fee"].type, DecimalText)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- SQLite settings


async def test_every_sqlite_connection_waits_for_locks_and_uses_wal(tmp_path: Path) -> None:
    engine = make_engine(sqlite_url(tmp_path / "pragmas.db"))
    try:
        async with engine.connect() as first, engine.connect() as second:
            for conn in (first, second):
                busy = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
                journal = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
                assert busy == SQLITE_BUSY_TIMEOUT_MS == 5000
                assert str(journal).lower() == "wal"
    finally:
        await engine.dispose()


async def test_an_in_memory_database_gets_the_timeout_but_no_wal() -> None:
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() == 5000
            assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "memory"
    finally:
        await engine.dispose()
