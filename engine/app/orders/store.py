"""The database side of the order manager (Phase 4 contract §6.2, §6.9, §7).

Every function here runs inside a transaction its caller opened (``AccountStore.transaction``),
so a worker job can read, compute and write several rows and commit them as ONE unit: either
all of a job's changes are stored, or none (crash-consistency rule 1, D-129).

Nothing here keeps state; the in-memory records live in ``app.orders.worker``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, desc, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import FillRow, OrderRow, ReconcileMismatchRow, ReconcileRunRow
from app.domain.enums import TradingMode, VenueId
from app.orders.records import (
    LIVE_STATES,
    FillRecord,
    ManagedOrder,
    fill_from_row,
    fill_row_values,
    order_from_row,
    order_row_values,
)

__all__ = [
    "AccountKey",
    "AccountStore",
    "BusyCounter",
    "StoredMismatchValues",
    "UnreadableOrderRow",
]


class UnreadableOrderRow(ValueError):
    """A stored order row that cannot be read back (a corrupt decimal, an unknown state, no
    purpose...), usually after a manual edit or a bad restore. The message names the row, never
    the stored value: the operator repairs (or removes) that row, then restarts."""

    def __init__(self, row_id: int | None, cause: BaseException) -> None:
        self.row_id = row_id
        where = f"order row {row_id}" if row_id is not None else "an order row"
        super().__init__(f"{where} could not be read ({type(cause).__name__})")


class BusyCounter:
    """Counts database work in progress outside the workers' own jobs.

    The order manager registers ``idle`` as a probe on a ``VirtualScheduler``, so the replay
    harness waits for a client-id reservation or a reconciliation write to finish before it
    moves virtual time on (otherwise a real database thread could still be writing while
    virtual seconds, and deadlines, flew past)."""

    def __init__(self) -> None:
        self.count = 0

    def idle(self) -> bool:
        return self.count == 0

    @asynccontextmanager
    async def track(self) -> AsyncIterator[None]:
        self.count += 1
        try:
            yield
        finally:
            self.count -= 1


@dataclass(frozen=True)
class AccountKey:
    mode: TradingMode
    venue: VenueId
    account: str


@dataclass(frozen=True)
class StoredMismatchValues:
    """One mismatch as it goes into ``reconcile_mismatches``."""

    kind: str
    severity: str
    key: str
    symbol: str | None
    client_id: str | None
    venue_order_id: str | None
    grid_ids: tuple[int, ...]
    message: str
    detail: dict[str, Any]


class AccountStore:
    """SQL for one (mode, venue, account)."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        key: AccountKey,
        busy: BusyCounter | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self.key = key
        self._busy = busy or BusyCounter()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """One transaction: committed when the block ends normally, rolled back on any error."""
        async with self._busy.track(), self._sessionmaker() as session, session.begin():
            yield session

    # --- orders ----------------------------------------------------------------------------

    def _orders(self) -> Any:
        k = self.key
        return and_(
            OrderRow.mode == k.mode.value,
            OrderRow.venue == k.venue.value,
            OrderRow.account == k.account,
        )

    async def load_orders(self, session: AsyncSession, *, closed_limit: int) -> list[ManagedOrder]:
        """Every live order of the account, plus its ``closed_limit`` newest closed ones.

        A row that cannot be read back raises ``UnreadableOrderRow`` naming it (fail closed:
        it is never skipped or guessed at); a database error is raised as it is."""
        live_states = [state.value for state in LIVE_STATES]
        try:
            live = (
                await session.scalars(
                    select(OrderRow)
                    .where(self._orders(), OrderRow.state.in_(live_states))
                    .order_by(OrderRow.id)
                )
            ).all()
            closed = (
                await session.scalars(
                    select(OrderRow)
                    .where(self._orders(), OrderRow.state.not_in(live_states))
                    .order_by(desc(OrderRow.id))
                    .limit(closed_limit)
                )
            ).all()
        except SQLAlchemyError:
            raise
        except Exception as exc:  # a column the type layer refuses (DecimalText, UTCDateTime)
            raise UnreadableOrderRow(await self._first_unreadable(closed_limit), exc) from exc
        records: list[ManagedOrder] = []
        for row in sorted([*live, *closed], key=lambda row: row.id):
            try:
                records.append(order_from_row(row))
            except Exception as exc:  # an unknown enum value, no purpose...
                raise UnreadableOrderRow(int(row.id), exc) from exc
        return records

    async def _first_unreadable(self, closed_limit: int) -> int | None:
        """After a load failed: the id of the first row it loads that cannot be read back, one
        row at a time in a session of its own. None when that cannot be told."""
        live_states = [state.value for state in LIVE_STATES]
        try:
            async with self._sessionmaker() as session:
                ids = [
                    *(
                        await session.scalars(
                            select(OrderRow.id).where(
                                self._orders(), OrderRow.state.in_(live_states)
                            )
                        )
                    ).all(),
                    *(
                        await session.scalars(
                            select(OrderRow.id)
                            .where(self._orders(), OrderRow.state.not_in(live_states))
                            .order_by(desc(OrderRow.id))
                            .limit(closed_limit)
                        )
                    ).all(),
                ]
                for row_id in sorted(set(ids)):
                    try:
                        row = await session.scalar(select(OrderRow).where(OrderRow.id == row_id))
                        if row is not None:
                            order_from_row(row)
                    except SQLAlchemyError:
                        raise
                    except Exception:
                        return int(row_id)
        except SQLAlchemyError:
            return None
        return None

    async def insert_order(self, session: AsyncSession, order: ManagedOrder) -> int:
        row = OrderRow(**order_row_values(order))
        session.add(row)
        await session.flush()  # assigns the id inside this transaction
        return int(row.id)

    async def update_order(self, session: AsyncSession, order: ManagedOrder) -> None:
        values = order_row_values(order)
        result = await session.execute(
            update(OrderRow).where(OrderRow.id == order.row_id).values(**values)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            raise RuntimeError(f"order row {order.row_id} was not found to update")

    async def order_by_client_id(
        self, session: AsyncSession, client_id: str
    ) -> ManagedOrder | None:
        row = await session.scalar(
            select(OrderRow).where(self._orders(), OrderRow.client_id == client_id)
        )
        return order_from_row(row) if row is not None else None

    async def order_by_venue_order_id(
        self, session: AsyncSession, venue_order_id: str
    ) -> ManagedOrder | None:
        row = await session.scalar(
            select(OrderRow)
            .where(self._orders(), OrderRow.venue_order_id == venue_order_id)
            .order_by(desc(OrderRow.id))
            .limit(1)
        )
        return order_from_row(row) if row is not None else None

    async def order_by_row_id(self, session: AsyncSession, row_id: int) -> ManagedOrder | None:
        row = await session.get(OrderRow, row_id)
        return order_from_row(row) if row is not None else None

    async def client_ids_with_rows(
        self, session: AsyncSession, client_ids: Iterable[str]
    ) -> dict[str, ManagedOrder]:
        ids = sorted(set(client_ids))
        if not ids:
            return {}
        rows = (
            await session.scalars(
                select(OrderRow).where(self._orders(), OrderRow.client_id.in_(ids))
            )
        ).all()
        return {row.client_id: order_from_row(row) for row in rows}

    # --- fills -----------------------------------------------------------------------------

    def _fills(self) -> Any:
        k = self.key
        return and_(
            FillRow.mode == k.mode.value,
            FillRow.venue == k.venue.value,
            FillRow.account == k.account,
        )

    async def existing_fill_ids(self, session: AsyncSession, fill_ids: Iterable[str]) -> set[str]:
        ids = sorted(set(fill_ids))
        if not ids:
            return set()
        found: set[str] = set()
        # Chunks keep the IN list well under every database's parameter limit.
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            found.update(
                (
                    await session.scalars(
                        select(FillRow.fill_id).where(self._fills(), FillRow.fill_id.in_(chunk))
                    )
                ).all()
            )
        return found

    async def fills_by_ids(
        self, session: AsyncSession, fill_ids: Iterable[str]
    ) -> dict[str, FillRecord]:
        """The stored fills of the account with these venue fill ids, by fill id."""
        ids = sorted(set(fill_ids))
        found: dict[str, FillRecord] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rows = (
                await session.scalars(
                    select(FillRow).where(self._fills(), FillRow.fill_id.in_(chunk))
                )
            ).all()
            for row in rows:
                record = fill_from_row(row)
                found[record.fill_id] = record
        return found

    async def fills_by_row_ids(
        self, session: AsyncSession, row_ids: Iterable[int]
    ) -> list[FillRecord]:
        """The stored fills of the account with these row ids, oldest first."""
        ids = sorted(set(row_ids))
        found: list[FillRecord] = []
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rows = (
                await session.scalars(
                    select(FillRow).where(self._fills(), FillRow.id.in_(chunk)).order_by(FillRow.id)
                )
            ).all()
            found.extend(fill_from_row(row) for row in rows)
        return found

    async def insert_fill(self, session: AsyncSession, fill: FillRecord) -> FillRecord:
        row = FillRow(**fill_row_values(fill))
        session.add(row)
        await session.flush()
        return fill.replace(row_id=int(row.id))

    async def update_fill_owner(self, session: AsyncSession, fill: FillRecord) -> None:
        owner = fill.owner
        await session.execute(
            update(FillRow)
            .where(FillRow.id == fill.row_id)
            .values(
                order_row_id=fill.order_row_id,
                client_id=fill.client_id,
                grid_id=owner.grid_id if owner else None,
                purpose=owner.purpose.value if owner else None,
                ladder_epoch=owner.ladder_epoch if owner else None,
                rung_index=owner.rung_index if owner else None,
                attributed_at=fill.attributed_at,
            )
        )

    async def ownerless_fills(
        self,
        session: AsyncSession,
        *,
        venue_order_id: str | None = None,
        client_ids: Sequence[str] | None = None,
        received_before: datetime | None = None,
        ts_since: datetime | None = None,
        with_client_id: bool = False,
    ) -> list[FillRecord]:
        """Owner-less fills of the account, optionally only those carrying ``venue_order_id`` or
        one of ``client_ids`` (or any decoded client id), received before a time, with venue
        time at or after a time."""
        conditions = [self._fills(), FillRow.purpose.is_(None)]
        if with_client_id:
            conditions.append(FillRow.client_id.is_not(None))
        if venue_order_id is not None:
            conditions.append(FillRow.venue_order_id == venue_order_id)
        if client_ids is not None:
            if not client_ids:
                return []
            conditions.append(FillRow.client_id.in_(sorted(set(client_ids))))
        if received_before is not None:
            conditions.append(FillRow.received_at < received_before)
        if ts_since is not None:
            conditions.append(FillRow.ts >= ts_since)
        rows = (
            await session.scalars(select(FillRow).where(*conditions).order_by(FillRow.id))
        ).all()
        return [fill_from_row(row) for row in rows]

    async def fill_references(
        self, session: AsyncSession, client_id: str, venue_order_id: str | None
    ) -> bool:
        """True when any stored fill carries this order's client id or venue order id."""
        refs = [FillRow.client_id == client_id]
        if venue_order_id is not None:
            refs.append(FillRow.venue_order_id == venue_order_id)
        found = await session.scalar(select(FillRow.id).where(self._fills(), or_(*refs)).limit(1))
        return found is not None

    # --- reconciliation runs and mismatches -------------------------------------------------

    async def insert_run(self, session: AsyncSession, *, trigger: str, started_at: datetime) -> int:
        k = self.key
        row = ReconcileRunRow(
            mode=k.mode.value,
            venue=k.venue.value,
            account=k.account,
            trigger=trigger,
            started_at=started_at,
            finished_at=None,
            ok=None,
            mismatch_count=0,
            error=None,
        )
        session.add(row)
        await session.flush()
        return int(row.id)

    async def finish_run(
        self,
        session: AsyncSession,
        run_id: int,
        *,
        finished_at: datetime,
        ok: bool,
        mismatch_count: int,
        error: str | None,
    ) -> None:
        await session.execute(
            update(ReconcileRunRow)
            .where(ReconcileRunRow.id == run_id)
            .values(finished_at=finished_at, ok=ok, mismatch_count=mismatch_count, error=error)
        )

    async def latest_run_id(self, session: AsyncSession) -> int | None:
        k = self.key
        return await session.scalar(
            select(ReconcileRunRow.id)
            .where(
                ReconcileRunRow.mode == k.mode.value,
                ReconcileRunRow.venue == k.venue.value,
                ReconcileRunRow.account == k.account,
            )
            .order_by(desc(ReconcileRunRow.id))
            .limit(1)
        )

    def _mismatches(self) -> Any:
        k = self.key
        return and_(
            ReconcileMismatchRow.mode == k.mode.value,
            ReconcileMismatchRow.venue == k.venue.value,
            ReconcileMismatchRow.account == k.account,
        )

    async def record_mismatch(
        self, session: AsyncSession, run_id: int, mismatch: StoredMismatchValues, now: datetime
    ) -> bool:
        """Store ``mismatch`` unless one with the same key is still open (dedupe by key while
        open). Returns True when a new row was written."""
        existing = await session.scalar(
            select(ReconcileMismatchRow.id).where(
                self._mismatches(),
                ReconcileMismatchRow.key == mismatch.key,
                ReconcileMismatchRow.resolved_at.is_(None),
            )
        )
        if existing is not None:
            return False
        k = self.key
        session.add(
            ReconcileMismatchRow(
                run_id=run_id,
                mode=k.mode.value,
                venue=k.venue.value,
                account=k.account,
                kind=mismatch.kind,
                severity=mismatch.severity,
                key=mismatch.key,
                symbol=mismatch.symbol,
                client_id=mismatch.client_id,
                venue_order_id=mismatch.venue_order_id,
                grid_ids=list(mismatch.grid_ids),
                message=mismatch.message,
                detail=mismatch.detail,
                created_at=now,
                resolved_at=None,
            )
        )
        await session.flush()
        return True

    async def open_mismatch_rows(self, session: AsyncSession) -> list[ReconcileMismatchRow]:
        return list(
            (
                await session.scalars(
                    select(ReconcileMismatchRow)
                    .where(self._mismatches(), ReconcileMismatchRow.resolved_at.is_(None))
                    .order_by(ReconcileMismatchRow.id)
                )
            ).all()
        )

    async def resolve_mismatches(
        self, session: AsyncSession, row_ids: Sequence[int], now: datetime
    ) -> None:
        if not row_ids:
            return
        await session.execute(
            update(ReconcileMismatchRow)
            .where(ReconcileMismatchRow.id.in_(list(row_ids)))
            .values(resolved_at=now)
        )
