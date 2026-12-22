"""Database reads for the API (Phase 4 contract §6.12), newest first.

These read the tables directly (not the order manager's memory), so they also show history
that left memory and work in an engine without the trading lease.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import FillRow, OrderRow, ReconcileMismatchRow, ReconcileRunRow
from app.domain.enums import TradingMode, VenueId
from app.orders.records import LIVE_STATES, FillRecord, ManagedOrder, fill_from_row, order_from_row

__all__ = [
    "StoredMismatch",
    "StoredRun",
    "mismatches",
    "recent_fills",
    "recent_orders",
    "reconcile_runs",
]

MAX_LIMIT = 500


def _limit(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


@dataclass(frozen=True)
class StoredRun:
    id: int
    mode: TradingMode
    venue: VenueId
    account: str
    trigger: str
    started_at: datetime
    finished_at: datetime | None
    ok: bool | None
    mismatch_count: int
    error: str | None


@dataclass(frozen=True)
class StoredMismatch:
    id: int
    run_id: int
    mode: TradingMode
    venue: VenueId
    account: str
    kind: str
    severity: str
    key: str
    symbol: str | None
    client_id: str | None
    venue_order_id: str | None
    grid_ids: tuple[int, ...]
    message: str
    detail: dict[str, Any]
    created_at: datetime
    resolved_at: datetime | None


async def recent_orders(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    state: Literal["open", "recent"],
    venue: VenueId | None = None,
    grid_id: int | None = None,
    limit: int = 100,
) -> list[ManagedOrder]:
    """``open``: live orders (pending, resting, partially filled); ``recent``: every order."""
    query = select(OrderRow)
    if state == "open":
        query = query.where(OrderRow.state.in_([s.value for s in LIVE_STATES]))
    elif state != "recent":
        raise ValueError("state must be 'open' or 'recent'")
    if venue is not None:
        query = query.where(OrderRow.venue == VenueId(venue).value)
    if grid_id is not None:
        query = query.where(OrderRow.grid_id == grid_id)
    query = query.order_by(desc(OrderRow.id)).limit(_limit(limit))
    async with sessionmaker() as session:
        rows = (await session.scalars(query)).all()
    return [order_from_row(row) for row in rows]


async def recent_fills(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    venue: VenueId | None = None,
    grid_id: int | None = None,
    limit: int = 100,
) -> list[FillRecord]:
    query = select(FillRow)
    if venue is not None:
        query = query.where(FillRow.venue == VenueId(venue).value)
    if grid_id is not None:
        query = query.where(FillRow.grid_id == grid_id)
    query = query.order_by(desc(FillRow.ts), desc(FillRow.id)).limit(_limit(limit))
    async with sessionmaker() as session:
        rows = (await session.scalars(query)).all()
    return [fill_from_row(row) for row in rows]


async def reconcile_runs(
    sessionmaker: async_sessionmaker[AsyncSession], limit: int = 50
) -> list[StoredRun]:
    query = select(ReconcileRunRow).order_by(desc(ReconcileRunRow.id)).limit(_limit(limit))
    async with sessionmaker() as session:
        rows = (await session.scalars(query)).all()
    return [
        StoredRun(
            id=row.id,
            mode=TradingMode(row.mode),
            venue=VenueId(row.venue),
            account=row.account,
            trigger=row.trigger,
            started_at=row.started_at,
            finished_at=row.finished_at,
            ok=row.ok,
            mismatch_count=row.mismatch_count,
            error=row.error,
        )
        for row in rows
    ]


async def mismatches(
    sessionmaker: async_sessionmaker[AsyncSession], *, open_only: bool, limit: int = 200
) -> list[StoredMismatch]:
    """Mismatches, newest first; ``open_only`` keeps the unresolved ones."""
    query = select(ReconcileMismatchRow)
    if open_only:
        query = query.where(ReconcileMismatchRow.resolved_at.is_(None))
    query = query.order_by(desc(ReconcileMismatchRow.id)).limit(_limit(limit))
    async with sessionmaker() as session:
        rows = (await session.scalars(query)).all()
    return [
        StoredMismatch(
            id=row.id,
            run_id=row.run_id,
            mode=TradingMode(row.mode),
            venue=VenueId(row.venue),
            account=row.account,
            kind=row.kind,
            severity=row.severity,
            key=row.key,
            symbol=row.symbol,
            client_id=row.client_id,
            venue_order_id=row.venue_order_id,
            grid_ids=tuple(int(g) for g in (row.grid_ids or [])),
            message=row.message,
            detail=dict(row.detail or {}),
            created_at=row.created_at,
            resolved_at=row.resolved_at,
        )
        for row in rows
    ]
