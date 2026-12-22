"""Where the paper venue keeps its state: the ``paper_*`` tables (``SqlPaperStore``), or memory
(``MemoryPaperStore``, for replays and tests).

Rules (contract §8.3, §8.14):

- Each worker step's change is ONE transaction (``commit``), committed BEFORE any of its events
  leaves the venue. A failure raises; the worker then halts the venue and emits nothing.
- ``load`` reads everything back at start (and after a halt): accounts (creating missing ones
  with their starting balances, in the same transaction), balances, positions, the live orders
  and the most recent closed ones, the newest fills, the markets' high-water marks and the
  funding times already recorded.
- Ids are never reused: the sequences in ``paper_accounts`` move forward with the rows they
  number, and ``reset`` keeps them (and the high-water marks).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any, Protocol

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.money import computed_notional
from app.db.models import (
    PaperAccountRow,
    PaperBalanceRow,
    PaperFillRow,
    PaperFundingRow,
    PaperMarketRow,
    PaperOrderRow,
    PaperPositionRow,
)
from app.domain.enums import Liquidity, OrderState, Side, TimeInForce, VenueId
from app.paper.exchange import CLOSED_KEPT, FUNDING_DONE_KEPT, RECENT_FILLS_KEPT, PaperChanges
from app.paper.ledger import PositionState
from app.paper.state import LIVE_STATES, PaperAccount, PaperFill, PaperFundingRecord, PaperOrder

__all__ = [
    "LoadedVenue",
    "MemoryPaperStore",
    "PaperStore",
    "SqlPaperStore",
    "StoreFailure",
]

ZERO = Decimal("0")
# Funding times reloaded as "already recorded": as far back as the venue remembers them,
# so a funding time missed while the engine was stopped can be told from a recorded one.
FUNDING_DONE_LOOKBACK = FUNDING_DONE_KEPT


class StoreFailure(Exception):
    """A test-injected store failure (``MemoryPaperStore.fail_next_commits``)."""


@dataclass
class LoadedVenue:
    accounts: dict[str, PaperAccount]
    # symbol -> (hwm_ts, hwm_trade_ids)
    markets: dict[str, tuple[datetime | None, tuple[str, ...]]] = field(default_factory=dict)
    funding_done: set[tuple[str, str, datetime]] = field(default_factory=set)


class PaperStore(Protocol):
    async def load(
        self,
        venue: VenueId,
        accounts: Sequence[str],
        *,
        starting_balance: Decimal,
        collateral: Sequence[str],
        now: datetime,
    ) -> LoadedVenue: ...

    async def commit(self, changes: PaperChanges) -> None: ...

    async def find_order(
        self,
        venue: VenueId,
        account: str,
        *,
        client_id: str | None = None,
        venue_order_id: str | None = None,
    ) -> PaperOrder | None: ...

    async def fills(
        self,
        venue: VenueId,
        account: str,
        *,
        symbol: str | None = None,
        since: datetime | None = None,
    ) -> list[PaperFill]: ...

    async def reset(
        self,
        venue: VenueId,
        accounts: Sequence[str],
        *,
        starting_balance: Decimal,
        collateral: Sequence[str],
        now: datetime,
    ) -> None: ...


def _new_account(
    venue: VenueId, name: str, starting_balance: Decimal, collateral: Sequence[str], now: datetime
) -> PaperAccount:
    return PaperAccount(
        venue=venue,
        account=name,
        starting_balance=starting_balance,
        created_at=now,
        reset_at=None,
        next_order_seq=1,
        next_fill_seq=1,
        balances={asset: starting_balance for asset in collateral},
        locked={},
        positions={},
        orders={},
    )


def _with_notional(order: PaperOrder, fills: Sequence[PaperFill]) -> PaperOrder:
    """Recompute the order's exact fill notional from its fills (it is not stored)."""
    if not fills:
        return order
    with localcontext() as ctx:
        ctx.prec = 50
        notional = sum((computed_notional(f.price, f.size) for f in fills), ZERO)
    return replace(order, filled_notional=notional)


# =========================================================================== memory


class MemoryPaperStore:
    """The paper store in memory: the same behaviour as ``SqlPaperStore`` (one atomic commit
    per step), for replays and tests. ``fail_next_commits(n)`` makes the next ``n`` commits
    raise (and change nothing); ``fail_next_loads(n)`` does the same for ``load``."""

    def __init__(self) -> None:
        self.accounts: dict[tuple[VenueId, str], PaperAccount] = {}
        self.balances: dict[tuple[VenueId, str, str], tuple[Decimal, Decimal]] = {}
        self.positions: dict[tuple[VenueId, str, str], PositionState] = {}
        self.orders: dict[tuple[VenueId, str, str], PaperOrder] = {}
        self.fill_rows: dict[tuple[VenueId, str, str], PaperFill] = {}
        self.funding: dict[tuple[VenueId, str, str, datetime], PaperFundingRecord] = {}
        self.markets: dict[tuple[VenueId, str], tuple[datetime | None, tuple[str, ...]]] = {}
        self.commits = 0
        self._fail_commits = 0
        self._fail_loads = 0
        self.fail_error: type[Exception] = StoreFailure

    def fail_next_commits(self, count: int = 1) -> None:
        self._fail_commits += count

    def fail_next_loads(self, count: int = 1) -> None:
        self._fail_loads += count

    async def load(
        self,
        venue: VenueId,
        accounts: Sequence[str],
        *,
        starting_balance: Decimal,
        collateral: Sequence[str],
        now: datetime,
    ) -> LoadedVenue:
        if self._fail_loads > 0:
            self._fail_loads -= 1
            raise self.fail_error("injected load failure")
        loaded: dict[str, PaperAccount] = {}
        for name in accounts:
            stored = self.accounts.get((venue, name))
            if stored is None:
                fresh = _new_account(venue, name, starting_balance, collateral, now)
                self.accounts[(venue, name)] = fresh
                for asset in collateral:
                    self.balances[(venue, name, asset)] = (starting_balance, ZERO)
                stored = fresh
            orders = [o for (v, a, _), o in self.orders.items() if v == venue and a == name]
            fills = sorted(
                (f for (v, a, _), f in self.fill_rows.items() if v == venue and a == name),
                key=lambda f: (f.ts, _seq(f.fill_id)),
            )
            by_order: dict[str, list[PaperFill]] = {}
            for fill in fills:
                by_order.setdefault(fill.venue_order_id, []).append(fill)
            live = {
                o.venue_order_id: _with_notional(o, by_order.get(o.venue_order_id, []))
                for o in sorted(orders, key=lambda o: _seq(o.venue_order_id))
                if o.state in LIVE_STATES
            }
            closed_list = sorted(
                (o for o in orders if o.state not in LIVE_STATES),
                key=lambda o: _seq(o.venue_order_id),
            )[-CLOSED_KEPT:]
            closed = {
                o.venue_order_id: _with_notional(o, by_order.get(o.venue_order_id, []))
                for o in closed_list
            }
            loaded[name] = replace(
                stored,
                balances={
                    asset: total
                    for (v, a, asset), (total, _locked) in sorted(self.balances.items())
                    if v == venue and a == name
                },
                locked={},
                positions={
                    symbol: position
                    for (v, a, symbol), position in sorted(self.positions.items())
                    if v == venue and a == name
                },
                orders=live,
                closed=closed,
                recent_fills=tuple(fills[-RECENT_FILLS_KEPT:]),
                rate_log={},
            )
        markets = {symbol: hwm for (v, symbol), hwm in self.markets.items() if v == venue}
        done = {
            (a, symbol, t)
            for (v, a, symbol, t) in self.funding
            if v == venue and t >= now - FUNDING_DONE_LOOKBACK
        }
        return LoadedVenue(accounts=loaded, markets=markets, funding_done=done)

    async def commit(self, changes: PaperChanges) -> None:
        if self._fail_commits > 0:
            self._fail_commits -= 1
            raise self.fail_error("injected commit failure")
        venue = changes.venue
        # Check first, change after: a duplicate key fails the whole commit, like SQL.
        for fill in changes.fills:
            if (venue, fill.account, fill.fill_id) in self.fill_rows:
                raise StoreFailure(f"duplicate fill {fill.fill_id}")
        for record in changes.funding:
            if (venue, record.account, record.symbol, record.funding_time) in self.funding:
                raise StoreFailure("duplicate funding record")
        for name, account in changes.accounts.items():
            self.accounts[(venue, name)] = account
        for (name, asset), value in changes.balances.items():
            self.balances[(venue, name, asset)] = value
        for (name, symbol), position in changes.positions.items():
            self.positions[(venue, name, symbol)] = position
        for (name, venue_order_id), order in changes.orders.items():
            self.orders[(venue, name, venue_order_id)] = order
        for fill in changes.fills:
            self.fill_rows[(venue, fill.account, fill.fill_id)] = fill
        for record in changes.funding:
            self.funding[(venue, record.account, record.symbol, record.funding_time)] = record
        for symbol, hwm in changes.markets.items():
            self.markets[(venue, symbol)] = hwm
        self.commits += 1

    async def find_order(
        self,
        venue: VenueId,
        account: str,
        *,
        client_id: str | None = None,
        venue_order_id: str | None = None,
    ) -> PaperOrder | None:
        if venue_order_id is not None:
            order = self.orders.get((venue, account, venue_order_id))
            if order is not None or client_id is None:
                return order
        matches = [
            o
            for (v, a, _), o in self.orders.items()
            if v == venue and a == account and o.client_id == client_id
        ]
        return max(matches, key=lambda o: _seq(o.venue_order_id)) if matches else None

    async def fills(
        self,
        venue: VenueId,
        account: str,
        *,
        symbol: str | None = None,
        since: datetime | None = None,
    ) -> list[PaperFill]:
        rows = [
            f
            for (v, a, _), f in self.fill_rows.items()
            if v == venue
            and a == account
            and (symbol is None or f.symbol == symbol)
            and (since is None or f.ts >= since)
        ]
        return sorted(rows, key=lambda f: (f.ts, _seq(f.fill_id)))

    async def reset(
        self,
        venue: VenueId,
        accounts: Sequence[str],
        *,
        starting_balance: Decimal,
        collateral: Sequence[str],
        now: datetime,
    ) -> None:
        if self._fail_commits > 0:
            self._fail_commits -= 1
            raise self.fail_error("injected commit failure")
        for name in accounts:
            for table in (self.orders, self.fill_rows, self.positions, self.balances):
                for key in [k for k in table if k[0] == venue and k[1] == name]:
                    del table[key]
            for key in [k for k in self.funding if k[0] == venue and k[1] == name]:
                del self.funding[key]
            for asset in collateral:
                self.balances[(venue, name, asset)] = (starting_balance, ZERO)
            stored = self.accounts.get((venue, name)) or _new_account(
                venue, name, starting_balance, collateral, now
            )
            self.accounts[(venue, name)] = replace(
                stored, starting_balance=starting_balance, reset_at=now
            )


def _seq(identifier: str) -> int:
    """The number at the end of a paper id ("paper-lighter-17" -> 17), for ordering."""
    tail = identifier.rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else 0


# =========================================================================== SQL


class SqlPaperStore:
    """The paper store on the engine's database (the ``paper_*`` tables of migration 0004)."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def load(
        self,
        venue: VenueId,
        accounts: Sequence[str],
        *,
        starting_balance: Decimal,
        collateral: Sequence[str],
        now: datetime,
    ) -> LoadedVenue:
        venue_text = VenueId(venue).value
        loaded: dict[str, PaperAccount] = {}
        async with self._sessionmaker() as session, session.begin():
            for name in accounts:
                row = await session.get(PaperAccountRow, (venue_text, name))
                if row is None:
                    # A new account: created with its starting balances, in this transaction.
                    fresh = _new_account(venue, name, starting_balance, collateral, now)
                    session.add(_account_row(fresh))
                    for asset in collateral:
                        session.add(
                            PaperBalanceRow(
                                venue=venue_text,
                                account=name,
                                asset=asset,
                                total=starting_balance,
                                locked=ZERO,
                                updated_at=now,
                            )
                        )
                    loaded[name] = fresh
                    continue
                loaded[name] = await self._load_account(session, venue, name, row, now)
            markets: dict[str, tuple[datetime | None, tuple[str, ...]]] = {}
            for market in (
                await session.scalars(
                    select(PaperMarketRow).where(PaperMarketRow.venue == venue_text)
                )
            ).all():
                markets[market.symbol] = (market.hwm_ts, tuple(market.hwm_trade_ids or ()))
            done: set[tuple[str, str, datetime]] = set()
            funding_rows = await session.scalars(
                select(PaperFundingRow).where(
                    PaperFundingRow.venue == venue_text,
                    PaperFundingRow.funding_time >= now - FUNDING_DONE_LOOKBACK,
                )
            )
            for funding in funding_rows.all():
                done.add((funding.account, funding.symbol, funding.funding_time))
        return LoadedVenue(accounts=loaded, markets=markets, funding_done=done)

    async def _load_account(
        self,
        session: AsyncSession,
        venue: VenueId,
        name: str,
        row: PaperAccountRow,
        now: datetime,
    ) -> PaperAccount:
        venue_text = VenueId(venue).value
        balances = {
            b.asset: _dec(b.total)
            for b in (
                await session.scalars(
                    select(PaperBalanceRow)
                    .where(PaperBalanceRow.venue == venue_text, PaperBalanceRow.account == name)
                    .order_by(PaperBalanceRow.asset)
                )
            ).all()
        }
        positions = {
            p.symbol: _position(p)
            for p in (
                await session.scalars(
                    select(PaperPositionRow)
                    .where(PaperPositionRow.venue == venue_text, PaperPositionRow.account == name)
                    .order_by(PaperPositionRow.symbol)
                )
            ).all()
        }
        live_rows = (
            await session.scalars(
                select(PaperOrderRow).where(
                    PaperOrderRow.venue == venue_text,
                    PaperOrderRow.account == name,
                    PaperOrderRow.state.in_([s.value for s in LIVE_STATES]),
                )
            )
        ).all()
        closed_rows = (
            await session.scalars(
                select(PaperOrderRow)
                .where(
                    PaperOrderRow.venue == venue_text,
                    PaperOrderRow.account == name,
                    PaperOrderRow.state.not_in([s.value for s in LIVE_STATES]),
                )
                .order_by(PaperOrderRow.updated_at.desc())
                .limit(CLOSED_KEPT)
            )
        ).all()
        orders = [_order(venue, o) for o in (*live_rows, *closed_rows)]
        ids = [o.venue_order_id for o in orders]
        by_order: dict[str, list[PaperFill]] = {}
        if ids:
            for chunk_start in range(0, len(ids), 500):
                chunk = ids[chunk_start : chunk_start + 500]
                rows = await session.scalars(
                    select(PaperFillRow).where(
                        PaperFillRow.venue == venue_text,
                        PaperFillRow.account == name,
                        PaperFillRow.venue_order_id.in_(chunk),
                    )
                )
                for fill_row in rows.all():
                    fill = _fill(venue, fill_row)
                    by_order.setdefault(fill.venue_order_id, []).append(fill)
        orders = [_with_notional(o, by_order.get(o.venue_order_id, [])) for o in orders]
        orders.sort(key=lambda o: _seq(o.venue_order_id))
        recent = (
            await session.scalars(
                select(PaperFillRow)
                .where(PaperFillRow.venue == venue_text, PaperFillRow.account == name)
                .order_by(PaperFillRow.ts.desc())
                .limit(RECENT_FILLS_KEPT)
            )
        ).all()
        recent_fills = sorted(
            (_fill(venue, f) for f in recent), key=lambda f: (f.ts, _seq(f.fill_id))
        )
        return PaperAccount(
            venue=VenueId(venue),
            account=name,
            starting_balance=_dec(row.starting_balance),
            created_at=row.created_at or now,
            reset_at=row.reset_at,
            next_order_seq=int(row.next_order_seq or 1),
            next_fill_seq=int(row.next_fill_seq or 1),
            balances=balances,
            locked={},
            positions=positions,
            orders={o.venue_order_id: o for o in orders if o.state in LIVE_STATES},
            closed={o.venue_order_id: o for o in orders if o.state not in LIVE_STATES},
            recent_fills=tuple(recent_fills),
            rate_log={},
        )

    async def commit(self, changes: PaperChanges) -> None:
        venue = VenueId(changes.venue).value
        now = changes.now
        async with self._sessionmaker() as session, session.begin():
            for account in changes.accounts.values():
                await session.merge(_account_row(account))
            for (name, asset), (total, locked) in changes.balances.items():
                await session.merge(
                    PaperBalanceRow(
                        venue=venue,
                        account=name,
                        asset=asset,
                        total=total,
                        locked=locked,
                        updated_at=now,
                    )
                )
            for (name, symbol), position in changes.positions.items():
                await session.merge(_position_row(venue, name, symbol, position, now))
            for order in changes.orders.values():
                await session.merge(_order_row(order))
            for fill in changes.fills:
                session.add(_fill_row(fill))
            for record in changes.funding:
                session.add(_funding_row(record))
            for symbol, (hwm_ts, ids) in changes.markets.items():
                await session.merge(
                    PaperMarketRow(
                        venue=venue,
                        symbol=symbol,
                        hwm_ts=hwm_ts,
                        hwm_trade_ids=list(ids),
                        updated_at=now,
                    )
                )

    async def find_order(
        self,
        venue: VenueId,
        account: str,
        *,
        client_id: str | None = None,
        venue_order_id: str | None = None,
    ) -> PaperOrder | None:
        venue_text = VenueId(venue).value
        async with self._sessionmaker() as session:
            row: PaperOrderRow | None = None
            if venue_order_id is not None:
                row = await session.get(PaperOrderRow, (venue_text, account, venue_order_id))
            if row is None and client_id is not None:
                candidates = (
                    await session.scalars(
                        select(PaperOrderRow).where(
                            PaperOrderRow.venue == venue_text,
                            PaperOrderRow.account == account,
                            PaperOrderRow.client_id == client_id,
                        )
                    )
                ).all()
                if candidates:
                    row = max(candidates, key=lambda r: _seq(r.venue_order_id))
            if row is None:
                return None
            fills = (
                await session.scalars(
                    select(PaperFillRow).where(
                        PaperFillRow.venue == venue_text,
                        PaperFillRow.account == account,
                        PaperFillRow.venue_order_id == row.venue_order_id,
                    )
                )
            ).all()
            return _with_notional(_order(venue, row), [_fill(venue, f) for f in fills])

    async def fills(
        self,
        venue: VenueId,
        account: str,
        *,
        symbol: str | None = None,
        since: datetime | None = None,
    ) -> list[PaperFill]:
        venue_text = VenueId(venue).value
        query = select(PaperFillRow).where(
            PaperFillRow.venue == venue_text, PaperFillRow.account == account
        )
        if symbol is not None:
            query = query.where(PaperFillRow.symbol == symbol)
        if since is not None:
            query = query.where(PaperFillRow.ts >= since)
        async with self._sessionmaker() as session:
            rows = (await session.scalars(query)).all()
        return sorted((_fill(venue, r) for r in rows), key=lambda f: (f.ts, _seq(f.fill_id)))

    async def reset(
        self,
        venue: VenueId,
        accounts: Sequence[str],
        *,
        starting_balance: Decimal,
        collateral: Sequence[str],
        now: datetime,
    ) -> None:
        venue_text = VenueId(venue).value
        async with self._sessionmaker() as session, session.begin():
            for name in accounts:
                for table in (
                    PaperOrderRow,
                    PaperFillRow,
                    PaperPositionRow,
                    PaperBalanceRow,
                    PaperFundingRow,
                ):
                    await session.execute(
                        delete(table).where(
                            table.venue == venue_text,  # type: ignore[attr-defined]
                            table.account == name,  # type: ignore[attr-defined]
                        )
                    )
                for asset in collateral:
                    session.add(
                        PaperBalanceRow(
                            venue=venue_text,
                            account=name,
                            asset=asset,
                            total=starting_balance,
                            locked=ZERO,
                            updated_at=now,
                        )
                    )
                row = await session.get(PaperAccountRow, (venue_text, name))
                if row is None:
                    session.add(
                        _account_row(_new_account(venue, name, starting_balance, collateral, now))
                    )
                    row = await session.get(PaperAccountRow, (venue_text, name))
                if row is not None:
                    row.starting_balance = starting_balance
                    row.reset_at = now


# --------------------------------------------------------------------------- row mapping


def _dec(value: Decimal | None) -> Decimal:
    return value if value is not None else ZERO


def _account_row(account: PaperAccount) -> PaperAccountRow:
    return PaperAccountRow(
        venue=VenueId(account.venue).value,
        account=account.account,
        starting_balance=account.starting_balance,
        created_at=account.created_at,
        reset_at=account.reset_at,
        next_order_seq=account.next_order_seq,
        next_fill_seq=account.next_fill_seq,
    )


def _position(row: PaperPositionRow) -> PositionState:
    return PositionState(
        symbol=row.symbol,
        size=_dec(row.size),
        entry_price=row.entry_price,
        realized_pnl=_dec(row.realized_pnl),
        funding_pnl=_dec(row.funding_pnl),
        funding_estimate=_dec(row.funding_estimate),
        fees_paid=_dec(row.fees_paid),
        updated_at=row.updated_at,
    )


def _position_row(
    venue: str, account: str, symbol: str, position: PositionState, now: datetime
) -> PaperPositionRow:
    return PaperPositionRow(
        venue=venue,
        account=account,
        symbol=symbol,
        size=position.size,
        entry_price=position.entry_price,
        realized_pnl=position.realized_pnl,
        funding_pnl=position.funding_pnl,
        funding_estimate=position.funding_estimate,
        fees_paid=position.fees_paid,
        updated_at=position.updated_at or now,
    )


def _required(value: Any, what: str) -> Any:
    if value is None:
        raise ValueError(f"paper store: {what} is missing")
    return value


def _order(venue: VenueId, row: PaperOrderRow) -> PaperOrder:
    accepted_at = _required(row.accepted_at, "an order's accepted_at")
    return PaperOrder(
        venue=VenueId(venue),
        account=row.account,
        venue_order_id=row.venue_order_id,
        client_id=row.client_id,
        venue_client_id=row.venue_client_id,
        symbol=_required(row.symbol, "an order's symbol"),
        side=Side(_required(row.side, "an order's side")),
        time_in_force=TimeInForce(_required(row.time_in_force, "an order's time in force")),
        post_only=bool(row.post_only),
        reduce_only=bool(row.reduce_only),
        price=_required(row.price, "an order's price"),
        size=_required(row.size, "an order's size"),
        state=OrderState(_required(row.state, "an order's state")),
        accepted_at=accepted_at,
        updated_at=row.updated_at or accepted_at,
        filled_size=_dec(row.filled_size),
        reject_reason=row.reject_reason,
        queue_ahead=row.queue_ahead,
        queue_book_ts=row.queue_book_ts,
        queue_wait_fresh=bool(row.queue_wait_fresh),
        due_at=row.due_at,
        live_at=row.live_at,
        cancel_due_at=row.cancel_due_at,
        closed_at=row.closed_at,
    )


def _order_row(order: PaperOrder) -> PaperOrderRow:
    return PaperOrderRow(
        venue=VenueId(order.venue).value,
        account=order.account,
        venue_order_id=order.venue_order_id,
        client_id=order.client_id,
        venue_client_id=order.venue_client_id,
        symbol=order.symbol,
        side=order.side.value,
        time_in_force=order.time_in_force.value,
        post_only=order.post_only,
        reduce_only=order.reduce_only,
        price=order.price,
        size=order.size,
        filled_size=order.filled_size,
        avg_fill_price=order.avg_fill_price,
        state=order.state.value,
        reject_reason=order.reject_reason,
        queue_ahead=order.queue_ahead,
        queue_book_ts=order.queue_book_ts,
        queue_wait_fresh=order.queue_wait_fresh,
        accepted_at=order.accepted_at,
        due_at=order.due_at,
        live_at=order.live_at,
        cancel_due_at=order.cancel_due_at,
        closed_at=order.closed_at,
        updated_at=order.updated_at,
    )


def _fill(venue: VenueId, row: PaperFillRow) -> PaperFill:
    return PaperFill(
        venue=VenueId(venue),
        account=row.account,
        fill_id=row.fill_id,
        venue_order_id=_required(row.venue_order_id, "a fill's venue order id"),
        client_id=row.client_id,
        venue_client_id=None,
        symbol=_required(row.symbol, "a fill's symbol"),
        side=Side(_required(row.side, "a fill's side")),
        price=_required(row.price, "a fill's price"),
        size=_required(row.size, "a fill's size"),
        fee=_dec(row.fee),
        fee_asset=_required(row.fee_asset, "a fill's fee asset"),
        liquidity=Liquidity(_required(row.liquidity, "a fill's liquidity")),
        trade_id=row.trade_id,
        ts=_required(row.ts, "a fill's time"),
    )


def _fill_row(fill: PaperFill) -> PaperFillRow:
    return PaperFillRow(
        venue=VenueId(fill.venue).value,
        account=fill.account,
        fill_id=fill.fill_id,
        venue_order_id=fill.venue_order_id,
        client_id=fill.client_id,
        symbol=fill.symbol,
        side=fill.side.value,
        price=fill.price,
        size=fill.size,
        fee=fill.fee,
        fee_asset=fill.fee_asset,
        liquidity=fill.liquidity.value,
        trade_id=fill.trade_id,
        ts=fill.ts,
    )


def _funding_row(record: PaperFundingRecord) -> PaperFundingRow:
    return PaperFundingRow(
        venue=VenueId(record.venue).value,
        account=record.account,
        symbol=record.symbol,
        funding_time=record.funding_time,
        rate=record.rate,
        mark=record.mark,
        position_size=record.position_size,
        payment=record.payment,
        applied=record.applied,
        created_at=record.created_at,
    )
