"""Reconciliation: the venue is the truth, guarded against reading its lag as truth
(Phase 4 contract §6.9, D-117, D-031).

When: at start (trigger ``boot``), after every account-stream reconnect (``reconnect``), every
effective interval (``interval``; at least 60 s on Lighter Standard), after an anomaly
(``anomaly``, at most once per 5 s per account) and on demand (``manual``). One run per
(venue, account) at a time; requests during a run are coalesced into one follow-up run.

Per (venue, account), in this order:

1. Read open orders, positions, balances and fills (each through the rate gate at ``EXIT``).
   Any read that fails: the run is not ok and NOTHING is applied; three failed runs in a row
   raise ``reconcile_failed``.
2. Venue items that do not validate: ``invalid_venue_item`` (skipped).
3. Fills first: venue fills we did not have are stored (``missed_fill``); owner-less fills
   older than 30 s are ``foreign_fill``.
4. Venue open orders: not ours -> ``foreign_order`` / ``unknown_own_order`` (never touched);
   ours but changed after the snapshot began -> skipped (the sequence guard); ours and locally
   terminal -> replaced (``terminal_but_open``); ours and pending -> merged
   (``pending_resolved``); ours with other differences -> replaced (``order_field_mismatch``).
5. Our live orders missing from the venue's list: looked up; a closed answer is merged
   (``missed_close``); ``None`` makes a vanish candidate (only past the adapter's absent
   grace), and a SECOND consecutive run at least 10 s later marks it vanished.
6. Positions against what the grids expect: a difference in two consecutive runs at least
   10 s apart is a ``position_mismatch`` (error) naming every grid on that key; a nonzero
   amount no grid holds or trades is ``unowned_position``.
7. Snapshots, the run and its mismatches are stored; an open mismatch whose key a later
   successful run did not find again is resolved.
8. One event-log line and an alert per new warning or error mismatch (an alert per key at
   most every 10 minutes; a position's again when its difference changes).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, select

from app.core.scheduler import Cancellable
from app.db.models import (
    BalanceSnapshotRow,
    GridLotRow,
    GridRow,
    PositionSnapshotRow,
    ReconcileMismatchRow,
)
from app.domain.enums import MarketType, OrderState, TradingMode, VenueId
from app.domain.models import Balance, Fill, Order, Position
from app.domain.order_state import TERMINAL_STATES
from app.domain.symbols import parse_symbol
from app.orders.limits import min_reconcile_interval_s
from app.orders.records import ManagedOrder
from app.orders.store import AccountStore, StoredMismatchValues
from app.orders.types import Priority, RequestKind
from app.orders.worker import (
    AccountWorker,
    AdvanceCounter,
    ApplyLookup,
    MarkVanished,
    ReconcileInsertFill,
    ReconcileReplace,
)
from app.venues.registry import get_venue

if TYPE_CHECKING:
    from app.orders.manager import OrderManager
    from app.venues.base import AdapterKey

logger = logging.getLogger(__name__)

__all__ = [
    "COLLATERAL_ASSETS",
    "Mismatch",
    "MismatchKind",
    "ReconcileReport",
    "Reconciler",
    "Trigger",
]

MismatchKind = Literal[
    "invalid_venue_item",
    "missed_fill",
    "foreign_fill",
    "foreign_order",
    "unknown_own_order",
    "terminal_but_open",
    "pending_resolved",
    "pending_absent",
    "order_field_mismatch",
    "missed_close",
    "vanished_order",
    "position_mismatch",
    "unowned_position",
    "fills_missing",
]
Severity = Literal["info", "warning", "error"]
Trigger = Literal["boot", "interval", "reconnect", "anomaly", "manual"]
TRIGGERS: frozenset[str] = frozenset({"boot", "interval", "reconnect", "anomaly", "manual"})

# Stablecoins every paper account starts with (USDC and USDT counted 1:1): a balance of one of
# these is collateral, not a spot position, so it is never compared as "spot:{BASE}".
COLLATERAL_ASSETS: frozenset[str] = frozenset({"USDC", "USDT"})
BOOT_FILL_LOOKBACK = timedelta(hours=24)
FILL_READ_OVERLAP = timedelta(minutes=5)
TWO_RUN_GAP = timedelta(seconds=10)
ALERT_REPEAT = timedelta(minutes=10)
ANOMALY_THROTTLE = timedelta(seconds=5)
FAILED_RUNS_BEFORE_ALERT = 3


@dataclass(frozen=True)
class Mismatch:
    kind: MismatchKind
    severity: Severity
    key: str  # dedupe key, e.g. "position:SOL-PERP", "spot:SOL", "order:17:terminal_but_open"
    symbol: str | None
    client_id: str | None
    venue_order_id: str | None
    grid_ids: tuple[int, ...]  # every grid it concerns (empty when none)
    message: str  # one plain sentence for the UI
    detail: dict[str, Any]  # JSON-safe, no secrets

    def stored(self) -> StoredMismatchValues:
        return StoredMismatchValues(
            kind=self.kind,
            severity=self.severity,
            key=self.key,
            symbol=self.symbol,
            client_id=self.client_id,
            venue_order_id=self.venue_order_id,
            grid_ids=self.grid_ids,
            message=self.message,
            detail=self.detail,
        )


@dataclass(frozen=True)
class ReconcileReport:
    run_id: int
    mode: TradingMode
    venue: VenueId
    account: str
    trigger: Trigger
    ok: bool
    error: str | None
    mismatches: tuple[Mismatch, ...]
    started_at: datetime
    finished_at: datetime


def _num(value: Decimal) -> str:
    """A number for a message: plain notation, no trailing zeros."""
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def mismatch_from_row(row: ReconcileMismatchRow) -> Mismatch:
    return Mismatch(
        kind=cast(MismatchKind, row.kind),
        severity=cast(Severity, row.severity),
        key=row.key,
        symbol=row.symbol,
        client_id=row.client_id,
        venue_order_id=row.venue_order_id,
        grid_ids=tuple(int(g) for g in (row.grid_ids or [])),
        message=row.message,
        detail=dict(row.detail or {}),
    )


@dataclass
class _AccountState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    running: bool = False
    rerun: str | None = None  # a request that arrived during a run
    last_anomaly_at: datetime | None = None
    last_ok_started_at: datetime | None = None
    failures: int = 0
    ok_since_boot: bool = False
    boot_done: bool = False
    # Two-run rules: when each candidate was first seen in an unbroken series of runs.
    vanish_candidates: dict[int, datetime] = field(default_factory=dict)
    position_candidates: dict[str, datetime] = field(default_factory=dict)
    timer: Cancellable | None = None


class Reconciler:
    """Owned by the order manager; runs and stores reconciliations and keeps the open
    mismatches in memory for the risk engine, the grids and the arm checks."""

    def __init__(self, manager: OrderManager) -> None:
        self._om = manager
        self._accounts: dict[AdapterKey, _AccountState] = {}
        self._open: dict[AdapterKey, dict[str, Mismatch]] = {}
        # Reported mismatches (``report`` / ``resolve_reported``) whose database write has not
        # committed yet, per account and mismatch key: the mismatch (reported, open) or None
        # (resolved), with a token naming the write. A run rebuilds its in-memory list from the
        # stored rows, so without this a resolve still being stored came back open (pausing a
        # grid's bids) and a report still being stored was dropped (un-pausing them).
        self._outside: dict[AdapterKey, dict[str, tuple[object, Mismatch | None]]] = {}
        # The latest write per (account, mismatch key): each new one waits for it, so a resolve
        # and a later report of the same key are stored in the order they were made.
        self._outside_tail: dict[tuple[AdapterKey, str], asyncio.Task[Any]] = {}
        self._alerted: dict[tuple[AdapterKey, str], tuple[datetime, str]] = {}
        self._provider: Callable[[VenueId, str], Mapping[str, Decimal | None]] = (
            lambda venue, account: {}
        )
        self._stopped = False

    # --- setup -----------------------------------------------------------------------------

    def set_position_expectation(
        self, provider: Callable[[VenueId, str], Mapping[str, Decimal | None]]
    ) -> None:
        self._provider = provider

    def account(self, key: AdapterKey) -> _AccountState:
        return self._accounts.setdefault(key, _AccountState())

    async def load_open(self) -> None:
        """At start: the mismatches still open from the previous run (fail closed: an open
        ``unknown_own_order`` or ``position_mismatch`` keeps blocking until a run clears it)."""
        for key in self._om.trading_adapters():
            store = self._om.store(key)
            async with store.transaction() as session:
                rows = await store.open_mismatch_rows(session)
            self._open[key] = {row.key: mismatch_from_row(row) for row in rows}

    def start_timers(self) -> None:
        self._stopped = False
        for key in self._om.trading_adapters():
            self._arm(key)

    def stop(self) -> None:
        self._stopped = True
        for state in self._accounts.values():
            if state.timer is not None:
                state.timer.cancel()
                state.timer = None

    def interval_s(self, key: AdapterKey) -> float:
        venue = key[0]
        tier = self._om.lighter_tier if venue == VenueId.LIGHTER else None
        return max(self._om.config.reconcile_interval_s, min_reconcile_interval_s(venue, tier))

    def _arm(self, key: AdapterKey) -> None:
        if self._stopped:
            return
        state = self.account(key)
        scheduler = self._om.scheduler

        def fire() -> None:
            state.timer = None
            self.request(key, "interval")
            self._arm(key)

        state.timer = scheduler.call_at(
            scheduler.now() + timedelta(seconds=self.interval_s(key)), fire
        )

    # --- queries ---------------------------------------------------------------------------

    def open_mismatches(
        self, *, grid_id: int | None = None, kinds: frozenset[str] | None = None
    ) -> list[Mismatch]:
        found: list[Mismatch] = []
        for per_account in self._open.values():
            for mismatch in per_account.values():
                if kinds is not None and mismatch.kind not in kinds:
                    continue
                if grid_id is not None and grid_id not in mismatch.grid_ids:
                    continue
                found.append(mismatch)
        return found

    def boot_reconciled(self) -> bool:
        keys = list(self._om.trading_adapters())
        return all(self.account(key).boot_done for key in keys)

    def boot_reconciled_ok(self, key: AdapterKey) -> bool:
        """The boot run finished, and some run since boot succeeded for this account."""
        state = self.account(key)
        return state.boot_done and state.ok_since_boot

    # --- requests --------------------------------------------------------------------------

    def request(self, key: AdapterKey, trigger: str) -> None:
        """Ask for a run without waiting (coalesced while one runs; anomaly: at most once per
        5 s per account)."""
        if self._stopped or key not in self._om.trading_adapters():
            return
        state = self.account(key)
        now = self._om.scheduler.now()
        if trigger == "anomaly":
            if state.last_anomaly_at is not None and now - state.last_anomaly_at < ANOMALY_THROTTLE:
                return
            state.last_anomaly_at = now
        if state.running or state.lock.locked():
            state.rerun = state.rerun or trigger
            return
        self._om.spawn(self.run(key, trigger))

    async def run(self, key: AdapterKey, trigger: str) -> ReconcileReport:
        if trigger not in TRIGGERS:
            raise ValueError(f"unknown reconciliation trigger {trigger!r}")
        state = self.account(key)
        async with state.lock:
            state.running = True
            started = self._om.scheduler.now()
            try:
                report = await self._run(key, cast(Trigger, trigger))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Anything unexpected (the database refusing the run's first write, say): a
                # failed run, never a stuck one. Fail closed: it does not count as ok.
                logger.exception("Reconciliation of %s %s crashed", key[0].value, key[1])
                state.failures += 1
                report = ReconcileReport(
                    run_id=0,
                    mode=self._om.mode,
                    venue=key[0],
                    account=key[1],
                    trigger=cast(Trigger, trigger),
                    ok=False,
                    error=type(exc).__name__,
                    mismatches=(),
                    started_at=started,
                    finished_at=self._om.scheduler.now(),
                )
            finally:
                state.running = False
            if trigger == "boot":
                state.boot_done = True
        self._om.deliver_reconciled(report)
        rerun, state.rerun = state.rerun, None
        if rerun is not None and not self._stopped:
            self._om.spawn(self.run(key, rerun))
        return report

    # --- the run ---------------------------------------------------------------------------

    async def _run(self, key: AdapterKey, trigger: Trigger) -> ReconcileReport:
        om = self._om
        venue, account = key
        adapter = om.trading_adapters()[key]
        gate = om.gate(key)
        worker = om.workers()[key]
        store = om.store(key)
        state = self.account(key)
        snapshot_start = om.scheduler.now()
        start_seq = worker.event_seq
        async with store.transaction() as session:
            run_id = await store.insert_run(session, trigger=trigger, started_at=snapshot_start)

        # 1. Reads. Any failure: nothing is applied.
        if trigger == "boot" or state.last_ok_started_at is None:
            fills_since = snapshot_start - BOOT_FILL_LOOKBACK
        else:
            fills_since = state.last_ok_started_at - FILL_READ_OVERLAP
        try:
            await gate.acquire(RequestKind.READ_OPEN_ORDERS, Priority.EXIT)
            raw_orders = await adapter.get_open_orders()
            await gate.acquire(RequestKind.READ_POSITIONS, Priority.EXIT)
            raw_positions = await adapter.get_positions()
            await gate.acquire(RequestKind.READ_BALANCES, Priority.EXIT)
            raw_balances = await adapter.get_balances()
            await gate.acquire(RequestKind.READ_FILLS, Priority.EXIT)
            raw_fills = await adapter.get_fills(since=fills_since)
        except Exception as exc:
            return await self._failed(key, run_id, trigger, snapshot_start, exc)
        state.failures = 0

        found: list[Mismatch] = []
        recorded: set[str] = set()  # keys a worker job already stored
        not_evaluated: set[str] = set()  # keys this run could not judge (never resolved by it)

        # 2. Validate every venue item.
        orders = self._validated(raw_orders, Order, "order", key, found)
        positions = self._validated(raw_positions, Position, "position", key, found)
        balances = self._validated(raw_balances, Balance, "balance", key, found)
        fills = self._validated(raw_fills, Fill, "fill", key, found)

        # 3. Fills first.
        missing = await worker.run(
            ReconcileInsertFill(
                run_id=run_id, fills=tuple(fills), received_at=snapshot_start, since=fills_since
            )
        )
        by_id = {fill.fill_id: fill for fill in fills}
        for fill_id in missing or []:
            fill = by_id[fill_id]
            found.append(
                Mismatch(
                    kind="missed_fill",
                    severity="info",
                    key=f"fill:{fill_id}",
                    symbol=fill.symbol,
                    client_id=fill.client_id,
                    venue_order_id=fill.venue_order_id,
                    grid_ids=(),
                    message=(
                        f"Fill {fill_id} ({fill.side.value} {_num(fill.size)} {fill.symbol} at "
                        f"{_num(fill.price)}) was missing here and has been recorded."
                    ),
                    detail={"fill_id": fill_id},
                )
            )
        async with store.transaction() as session:
            ownerless = await store.ownerless_fills(
                session,
                received_before=snapshot_start - timedelta(seconds=om.config.foreign_fill_grace_s),
                ts_since=fills_since,
            )
        for fill in ownerless:
            found.append(
                Mismatch(
                    kind="foreign_fill",
                    severity="info",
                    key=f"fill:{fill.fill_id}",
                    symbol=fill.symbol,
                    client_id=fill.client_id,
                    venue_order_id=fill.venue_order_id,
                    grid_ids=(),
                    message=(
                        f"Fill {fill.fill_id} on {fill.symbol} belongs to no order of this engine."
                    ),
                    detail={"fill_id": fill.fill_id},
                )
            )

        # 4. The venue's open orders.
        max_seen = 0
        if trigger == "boot":
            for fill in fills:
                n = _decoded_n(worker, fill.client_id, fill.venue_client_id)
                max_seen = max(max_seen, n or 0)
        seen_rows: set[int] = set()
        foreign: list[Order] = []
        boot_reserved = om.allocator.boot_reserved_until(om.mode, venue, account)
        for order in orders:
            client_id = order.client_id or worker.decode(order.venue_client_id)
            n = int(client_id) if client_id is not None else None
            max_seen = max(max_seen, n or 0)
            record = await self._find_record(worker, store, client_id, order.venue_order_id)
            if record is None:
                foreign.append(order)
                found.append(self._foreign_order(key, order, client_id, n, boot_reserved))
                continue
            seen_rows.add(record.row_id)
            if _changed_after(record, start_seq, snapshot_start):
                not_evaluated.add(_order_key(record.client_id, "terminal_but_open"))
                not_evaluated.add(_order_key(record.client_id, "order_field_mismatch"))
                continue
            mismatch = _order_mismatch(record, order)
            if mismatch is None:
                continue
            if mismatch.kind == "pending_resolved":
                await worker.run(ApplyLookup(row_id=record.row_id, order=order))
                found.append(mismatch)
                continue
            applied = await worker.run(
                ReconcileReplace(
                    run_id=run_id,
                    start_seq=start_seq,
                    snapshot_start=snapshot_start,
                    row_id=record.row_id,
                    order=order,
                    mismatch=mismatch.stored(),
                    # A venue version that is ``pending`` makes the record an unknown outcome
                    # again, with this much grace from now (§6.8).
                    absent_grace_s=adapter.absent_grace_s,
                )
            )
            if applied:
                found.append(mismatch)
                recorded.add(mismatch.key)
        worker.replace_foreign(foreign)
        if max_seen > 0:
            await worker.run(AdvanceCounter(n=max_seen))

        # 5. Our live orders the venue did not list.
        grace = adapter.absent_grace_s
        candidates: dict[int, datetime] = {}
        for record in worker.live_records():
            if record.row_id in seen_rows or record.state == OrderState.PENDING:
                continue  # pending ones are the unknown-outcome resolver's (§6.8)
            if _changed_after(record, start_seq, snapshot_start):
                continue
            try:
                await gate.acquire(RequestKind.LOOKUP, Priority.EXIT)
                looked = await adapter.get_order(record.symbol, client_id=record.client_id)
            except Exception as exc:
                logger.info("Reconciliation lookup failed (%s)", type(exc).__name__)
                not_evaluated.add(_order_key(record.client_id, "vanished_order"))
                if record.row_id in state.vanish_candidates:
                    candidates[record.row_id] = state.vanish_candidates[record.row_id]
                continue
            if looked is not None:
                await worker.run(ApplyLookup(row_id=record.row_id, order=looked))
                if looked.state in TERMINAL_STATES:
                    found.append(
                        _mismatch_for(
                            record,
                            "missed_close",
                            "info",
                            f"Order {record.client_id} on {record.symbol} closed at the venue "
                            f"({looked.state.value}) without an update reaching the engine; it "
                            "was recorded.",
                            {"state": looked.state.value},
                        )
                    )
                continue
            if grace is None or record.acked_at is None:
                continue  # never automatic for this adapter (or never acknowledged)
            if record.acked_at >= snapshot_start - timedelta(seconds=grace):
                continue  # too recent: the venue's list may lag
            first = state.vanish_candidates.get(record.row_id)
            if first is not None and snapshot_start - first >= TWO_RUN_GAP:
                end_state = (
                    OrderState.FILLED if record.filled_size == record.size else OrderState.CANCELLED
                )
                mismatch = _mismatch_for(
                    record,
                    "vanished_order",
                    "warning",
                    f"Order {record.client_id} on {record.symbol} is gone from the venue with no "
                    f"record of how; it is recorded as {end_state.value}.",
                    {"state": end_state.value},
                )
                applied = await worker.run(
                    MarkVanished(
                        run_id=run_id,
                        start_seq=start_seq,
                        row_id=record.row_id,
                        mismatch=mismatch.stored(),
                    )
                )
                if applied:
                    found.append(mismatch)
                    recorded.add(mismatch.key)
            else:
                candidates[record.row_id] = first or snapshot_start
        state.vanish_candidates = candidates

        # 6. Positions.
        try:
            expected = dict(self._provider(venue, account))
        except Exception as exc:
            logger.error("The grids' position expectation failed (%s)", type(exc).__name__)
            expected = None
        if expected is None:
            not_evaluated.add("*positions*")
        else:
            found.extend(
                await self._positions(
                    key, positions, balances, expected, snapshot_start, not_evaluated
                )
            )

        # 7. Store everything; resolve what this run did not find again.
        finished_at = om.scheduler.now()
        new_keys = await self._store_run(
            key,
            run_id,
            snapshot_start,
            finished_at,
            found,
            recorded,
            not_evaluated,
            positions,
            balances,
            ok=expected is not None,
            error=None if expected is not None else "the grids' position expectation failed",
        )
        if expected is not None:
            state.last_ok_started_at = snapshot_start
            state.ok_since_boot = True

        # 8. Event log and alerts.
        await self._announce(key, found, new_keys)
        return ReconcileReport(
            run_id=run_id,
            mode=om.mode,
            venue=venue,
            account=account,
            trigger=trigger,
            ok=expected is not None,
            error=None if expected is not None else "the grids' position expectation failed",
            mismatches=tuple(found),
            started_at=snapshot_start,
            finished_at=finished_at,
        )

    async def _failed(
        self, key: AdapterKey, run_id: int, trigger: Trigger, started: datetime, exc: Exception
    ) -> ReconcileReport:
        om = self._om
        state = self.account(key)
        state.failures += 1
        error = f"{type(exc).__name__}: {str(exc)[:200]}" if str(exc) else type(exc).__name__
        finished = om.scheduler.now()
        store = om.store(key)
        try:
            async with store.transaction() as session:
                await store.finish_run(
                    session, run_id, finished_at=finished, ok=False, mismatch_count=0, error=error
                )
        except Exception as db_exc:
            logger.error("Could not store a failed reconciliation (%s)", type(db_exc).__name__)
        name = get_venue(key[0]).name
        logger.warning("Reconciliation of %s %s failed: %s", name, key[1], error)
        if state.failures == FAILED_RUNS_BEFORE_ALERT:
            om.alerts.alert(
                "reconcile_failed",
                "error",
                f"Orders could not be read back from {name} {key[1]}",
                f"Reconciliation failed {state.failures} times in a row ({error}). Nothing was "
                "corrected meanwhile.",
                key=f"reconcile_failed:{key[0].value}:{key[1]}",
            )
        return ReconcileReport(
            run_id=run_id,
            mode=om.mode,
            venue=key[0],
            account=key[1],
            trigger=trigger,
            ok=False,
            error=error,
            mismatches=(),
            started_at=started,
            finished_at=finished,
        )

    def _validated(
        self,
        items: Sequence[Any],
        model: type[BaseModel],
        what: str,
        key: AdapterKey,
        found: list[Mismatch],
    ) -> list[Any]:
        """Each item validated again (an adapter may hand over a ``model_construct``-ed model);
        an invalid one is skipped and reported, never crashes the run (D-031)."""
        valid = []
        for index, item in enumerate(items):
            try:
                if not isinstance(item, model):
                    raise TypeError(f"not a {model.__name__}")
                valid.append(model.model_validate(item.model_dump()))
            except (ValidationError, TypeError, ValueError) as exc:
                fields = _error_fields(exc)
                found.append(
                    Mismatch(
                        kind="invalid_venue_item",
                        severity="warning",
                        key=f"invalid:{what}:{index}",
                        symbol=None,
                        client_id=None,
                        venue_order_id=None,
                        grid_ids=(),
                        message=(
                            f"{get_venue(key[0]).name} sent a {what} that could not be read "
                            f"({fields}); it was skipped."
                        ),
                        detail={"item": what, "fields": fields},
                    )
                )
        return valid

    async def _find_record(
        self,
        worker: AccountWorker,
        store: AccountStore,
        client_id: str | None,
        venue_order_id: str | None,
    ) -> ManagedOrder | None:
        if client_id is not None:
            record = worker.by_client_id(client_id)
            if record is not None:
                return record
            async with store.transaction() as session:
                record = await store.order_by_client_id(session, client_id)
            if record is not None:
                return record
        if venue_order_id is not None:
            record = worker.by_venue_order_id(venue_order_id)
            if record is not None:
                return record
            async with store.transaction() as session:
                return await store.order_by_venue_order_id(session, venue_order_id)
        return None

    def _foreign_order(
        self,
        key: AdapterKey,
        order: Order,
        client_id: str | None,
        n: int | None,
        boot_reserved: int,
    ) -> Mismatch:
        ref = order.venue_order_id or order.venue_client_id or "?"
        if n is not None and n > boot_reserved:
            return Mismatch(
                kind="unknown_own_order",
                severity="error",
                key=f"unknown_own_order:{n}",
                symbol=order.symbol,
                client_id=client_id,
                venue_order_id=order.venue_order_id,
                grid_ids=(),
                message=(
                    f"Order {ref} on {order.symbol} carries this engine's client id {n} but has no "
                    "record here (a restored database?); arming is refused until it is gone."
                ),
                detail={"n": n, "boot_reserved_until": boot_reserved},
            )
        return Mismatch(
            kind="foreign_order",
            severity="warning",
            key=f"foreign_order:{ref}",
            symbol=order.symbol,
            client_id=client_id,
            venue_order_id=order.venue_order_id,
            grid_ids=(),
            message=(
                f"Order {ref} on {order.symbol} ({order.side.value} {_num(order.size)} at "
                f"{_num(order.price) if order.price is not None else 'market'}) was not placed by "
                "this engine; it is left alone."
            ),
            detail={"venue_order_id": order.venue_order_id},
        )

    # --- positions -------------------------------------------------------------------------

    async def _positions(
        self,
        key: AdapterKey,
        positions: Sequence[Position],
        balances: Sequence[Balance],
        expected: Mapping[str, Decimal | None],
        now: datetime,
        not_evaluated: set[str],
    ) -> list[Mismatch]:
        state = self.account(key)
        perp: dict[str, Decimal] = {}
        for position in positions:
            perp[position.symbol] = perp.get(position.symbol, Decimal(0)) + position.size
        spot: dict[str, Decimal] = {}
        for balance in balances:
            if balance.asset not in COLLATERAL_ASSETS:
                spot[f"spot:{balance.asset}"] = spot.get(f"spot:{balance.asset}", Decimal(0)) + (
                    balance.total
                )
        venue_amounts = {**perp, **spot}
        keys = set(expected) | {k for k, v in venue_amounts.items() if v != 0}
        found: list[Mismatch] = []
        grids_by_key = await self._grids_on_keys(key, keys)
        for item in sorted(keys):
            mismatch_key = _position_key(item)
            if item in expected and expected[item] is None:
                # Fills in transit: skipped this run, and its two-run counter restarts.
                state.position_candidates.pop(item, None)
                not_evaluated.add(mismatch_key)
                not_evaluated.add(f"unowned:{mismatch_key}")
                continue
            want = expected.get(item) or Decimal(0)
            have = venue_amounts.get(item, Decimal(0))
            diff = have - want
            if diff == 0:
                state.position_candidates.pop(item, None)
                continue
            grid_ids = grids_by_key.get(item, ())
            label = _key_label(key, item)
            if not grid_ids and want == 0:
                state.position_candidates.pop(item, None)
                found.append(
                    Mismatch(
                        kind="unowned_position",
                        severity="warning",
                        key=f"unowned:{mismatch_key}",
                        symbol=_key_symbol(item),
                        client_id=None,
                        venue_order_id=None,
                        grid_ids=(),
                        message=(
                            f"{label}: the account holds {_num(have)} that no grid holds or trades."
                        ),
                        detail={"key": item, "venue": _num(have)},
                    )
                )
                continue
            first = state.position_candidates.get(item)
            if first is None:
                state.position_candidates[item] = now
                not_evaluated.add(mismatch_key)  # a candidate: an open one stays open
                continue
            if now - first < TWO_RUN_GAP:
                not_evaluated.add(mismatch_key)
                continue
            found.append(
                Mismatch(
                    kind="position_mismatch",
                    severity="error",
                    key=mismatch_key,
                    symbol=_key_symbol(item),
                    client_id=None,
                    venue_order_id=None,
                    grid_ids=grid_ids,
                    message=(
                        f"{label}: the account holds {_num(have)}, the grids expect {_num(want)} "
                        f"(difference {_num(diff)})."
                    ),
                    detail={
                        "key": item,
                        "venue": _num(have),
                        "expected": _num(want),
                        "diff": _num(diff),
                    },
                )
            )
        # Keys that disappeared from both sides end their series.
        for item in [k for k in state.position_candidates if k not in keys]:
            del state.position_candidates[item]
        return found

    async def _grids_on_keys(
        self, key: AdapterKey, keys: Iterable[str]
    ) -> dict[str, tuple[int, ...]]:
        """For each position key, every grid that holds inventory there (any lots open,
        switched off or not) or is switched on there (perp: the symbol; spot: any spot market
        of that base asset)."""
        wanted = set(keys)
        if not wanted:
            return {}
        venue, account = key
        async with self._om.db_busy.track(), self._om.sessionmaker() as session:
            grids = (
                await session.execute(
                    select(GridRow.id, GridRow.symbol, GridRow.market_type, GridRow.enabled).where(
                        GridRow.venue == venue.value, GridRow.account == account
                    )
                )
            ).all()
            ids = [row.id for row in grids]
            holding: set[int] = set()
            if ids:
                lots = (
                    await session.execute(
                        select(GridLotRow.grid_id, GridLotRow.qty_open).where(
                            GridLotRow.grid_id.in_(ids), GridLotRow.closed_at.is_(None)
                        )
                    )
                ).all()
                holding = {
                    row.grid_id for row in lots if row.qty_open is not None and row.qty_open > 0
                }
        result: dict[str, list[int]] = {}
        for row in grids:
            try:
                symbol = parse_symbol(row.symbol)
            except ValueError:
                continue
            perp = symbol.market_type == MarketType.PERP
            item = row.symbol if perp else f"spot:{symbol.base}"
            if item in wanted and (row.enabled or row.id in holding):
                result.setdefault(item, []).append(int(row.id))
        return {item: tuple(sorted(ids)) for item, ids in result.items()}

    # --- storing ---------------------------------------------------------------------------

    async def _store_run(
        self,
        key: AdapterKey,
        run_id: int,
        started: datetime,
        finished: datetime,
        found: list[Mismatch],
        recorded: set[str],
        not_evaluated: set[str],
        positions: Sequence[Position],
        balances: Sequence[Balance],
        *,
        ok: bool,
        error: str | None,
    ) -> set[str]:
        """One transaction: snapshots, the mismatches, the run, and the resolution of open
        mismatches this successful run did not find again. Returns the keys of new rows."""
        om = self._om
        store = om.store(key)
        venue, account = key
        mode = om.mode.value
        new_keys: set[str] = set()
        found_keys = {m.key for m in found}
        async with store.transaction() as session:
            await session.execute(
                delete(PositionSnapshotRow).where(
                    PositionSnapshotRow.mode == mode,
                    PositionSnapshotRow.venue == venue.value,
                    PositionSnapshotRow.account == account,
                )
            )
            merged: dict[str, Position] = {}
            for position in positions:
                merged.setdefault(position.symbol, position)
            for position in merged.values():
                session.add(
                    PositionSnapshotRow(
                        mode=mode,
                        venue=venue.value,
                        account=account,
                        symbol=position.symbol,
                        size=position.size,
                        entry_price=position.entry_price,
                        mark_price=position.mark_price,
                        unrealized_pnl=position.unrealized_pnl,
                        updated_at=finished,
                    )
                )
            await session.execute(
                delete(BalanceSnapshotRow).where(
                    BalanceSnapshotRow.mode == mode,
                    BalanceSnapshotRow.venue == venue.value,
                    BalanceSnapshotRow.account == account,
                )
            )
            assets: dict[str, Balance] = {}
            for balance in balances:
                assets.setdefault(balance.asset, balance)
            for balance in assets.values():
                session.add(
                    BalanceSnapshotRow(
                        mode=mode,
                        venue=venue.value,
                        account=account,
                        asset=balance.asset,
                        total=balance.total,
                        available=balance.available,
                        updated_at=finished,
                    )
                )
            for mismatch in found:
                if mismatch.key in recorded:
                    continue
                if await store.record_mismatch(session, run_id, mismatch.stored(), finished):
                    new_keys.add(mismatch.key)
            new_keys |= recorded
            await store.finish_run(
                session,
                run_id,
                finished_at=finished,
                ok=ok,
                mismatch_count=len(found),
                error=error,
            )
            open_rows = await store.open_mismatch_rows(session)
            if ok:
                resolve = [
                    row.id
                    for row in open_rows
                    if row.key not in found_keys
                    and row.key not in not_evaluated
                    and not (
                        row.kind in ("position_mismatch", "unowned_position")
                        and "*positions*" in not_evaluated
                    )
                    and not (row.detail or {}).get("reported")
                    and row.created_at < started
                ]
                await store.resolve_mismatches(session, resolve, finished)
                open_rows = [row for row in open_rows if row.id not in set(resolve)]
        rebuilt = {row.key: mismatch_from_row(row) for row in open_rows}
        # Reported mismatches whose write is still on its way win over the rows just read: a
        # resolve not stored yet stays resolved, a report not stored yet stays open.
        for mismatch_key, (_token, pending) in self._outside.get(key, {}).items():
            if pending is None:
                rebuilt.pop(mismatch_key, None)
            else:
                rebuilt.setdefault(mismatch_key, pending)
        self._open[key] = rebuilt
        return new_keys

    # --- announcing ------------------------------------------------------------------------

    async def _announce(self, key: AdapterKey, found: list[Mismatch], new_keys: set[str]) -> None:
        om = self._om
        now = om.scheduler.now()
        name = get_venue(key[0]).name
        for mismatch in found:
            if mismatch.severity == "info":
                continue
            alert_key = (key, mismatch.key)
            fingerprint = (
                str(mismatch.detail.get("diff", "")) if mismatch.kind == "position_mismatch" else ""
            )
            last = self._alerted.get(alert_key)
            due = (
                last is None
                or now - last[0] >= ALERT_REPEAT
                or (mismatch.kind == "position_mismatch" and last[1] != fingerprint)
            )
            if mismatch.key in new_keys or due:
                await om.logged(
                    mismatch.severity,
                    f"reconcile:{key[0].value}",
                    mismatch.message,
                    {
                        "kind": mismatch.kind,
                        "key": mismatch.key,
                        "account": key[1],
                        "grid_ids": list(mismatch.grid_ids),
                    },
                )
            if due:
                self._alerted[alert_key] = (now, fingerprint)
                om.alerts.alert(
                    "reconcile_mismatch",
                    mismatch.severity,
                    f"Reconciliation on {name} {key[1]}: {mismatch.kind.replace('_', ' ')}",
                    mismatch.message,
                    key=f"reconcile:{key[0].value}:{key[1]}:{mismatch.key}",
                    grid_id=mismatch.grid_ids[0] if len(mismatch.grid_ids) == 1 else None,
                )

    # --- mismatches from outside a run ------------------------------------------------------

    def report(self, key: AdapterKey, mismatch: Mismatch) -> None:
        """A mismatch found by someone else (the runner's ``fills_missing``): open until
        ``resolve_reported`` (a reconciliation never resolves it); stored in the account's
        latest run and alerted like the others; deduped by key while open."""
        stored = dataclasses.replace(mismatch, detail={**mismatch.detail, "reported": True})
        per_account = self._open.setdefault(key, {})
        if mismatch.key in per_account:
            return
        per_account[mismatch.key] = stored
        self._outside_write(
            key,
            mismatch.key,
            stored,
            lambda: self._persist_outside_run(key, stored, announce=True),
        )

    def resolve_reported(self, key: AdapterKey, mismatch_key: str) -> None:
        per_account = self._open.get(key, {})
        per_account.pop(mismatch_key, None)
        self._outside_write(key, mismatch_key, None, lambda: self._resolve_key(key, mismatch_key))

    def _outside_write(
        self,
        key: AdapterKey,
        mismatch_key: str,
        pending: Mismatch | None,
        write: Callable[[], Any],
    ) -> None:
        """Store a report (``pending`` = the mismatch) or a resolve (None) of a reported
        mismatch in the background, after the previous write of the same key, and keep it in
        ``_outside`` until it has committed (a run's rebuild then cannot undo it in memory).

        A report whose write fails stays open in memory (fail closed: its grid's bids stay
        paused) until it is resolved; a resolve whose write fails is dropped from the overlay,
        so the next run shows the stored row open again and its owner resolves it again."""
        token = object()
        self._outside.setdefault(key, {})[mismatch_key] = (token, pending)
        tail_key = (key, mismatch_key)
        previous = self._outside_tail.get(tail_key)

        async def run() -> None:
            if previous is not None and not previous.done():
                await asyncio.wait({previous})  # its outcome is its own; only the order matters
            stored = False
            try:
                await write()
                stored = True
            finally:
                per_account = self._outside.get(key, {})
                entry = per_account.get(mismatch_key)
                if entry is not None and entry[0] is token and (stored or pending is None):
                    del per_account[mismatch_key]
                if self._outside_tail.get(tail_key) is task:
                    del self._outside_tail[tail_key]

        task = self._om.spawn(run())
        self._outside_tail[tail_key] = task

    def note_open(self, key: AdapterKey, mismatch: Mismatch) -> None:
        """A mismatch already stored by a worker job (``pending_absent``): open in memory until
        a later run does not find it again."""
        self._open.setdefault(key, {})[mismatch.key] = mismatch

    async def _persist_outside_run(
        self, key: AdapterKey, mismatch: Mismatch, *, announce: bool
    ) -> None:
        om = self._om
        store = om.store(key)
        now = om.scheduler.now()
        async with store.transaction() as session:
            run_id = await store.latest_run_id(session)
            if run_id is None:
                run_id = await store.insert_run(session, trigger="anomaly", started_at=now)
                await store.finish_run(
                    session, run_id, finished_at=now, ok=False, mismatch_count=1, error=None
                )
            new = await store.record_mismatch(session, run_id, mismatch.stored(), now)
        if announce and new:
            await self._announce(key, [mismatch], {mismatch.key})

    async def _resolve_key(self, key: AdapterKey, mismatch_key: str) -> None:
        om = self._om
        store = om.store(key)
        async with store.transaction() as session:
            rows = await store.open_mismatch_rows(session)
            ids = [row.id for row in rows if row.key == mismatch_key]
            await store.resolve_mismatches(session, ids, om.scheduler.now())


# --------------------------------------------------------------------------- helpers


def _decoded_n(worker: AccountWorker, client_id: str | None, raw: str | None) -> int | None:
    decoded = client_id or worker.decode(raw)
    return int(decoded) if decoded is not None else None


def _changed_after(record: ManagedOrder, start_seq: int, snapshot_start: datetime) -> bool:
    """The sequence guard (D-117): a record changed after the snapshot began is not judged
    from that snapshot."""
    return record.event_seq > start_seq or record.created_at >= snapshot_start


def _order_key(client_id: str, kind: str) -> str:
    return f"order:{client_id}:{kind}"


def _mismatch_for(
    record: ManagedOrder,
    kind: MismatchKind,
    severity: Severity,
    message: str,
    detail: dict[str, Any],
) -> Mismatch:
    grid_ids = (record.owner.grid_id,) if record.owner.grid_id is not None else ()
    return Mismatch(
        kind=kind,
        severity=severity,
        key=_order_key(record.client_id, kind),
        symbol=record.symbol,
        client_id=record.client_id,
        venue_order_id=record.venue_order_id,
        grid_ids=grid_ids,
        message=message,
        detail={"client_id": record.client_id, **detail},
    )


def pending_absent_mismatch(record: ManagedOrder) -> Mismatch:
    """The info mismatch for an unknown order the resolver recorded as ``rejected``."""
    return _mismatch_for(
        record,
        "pending_absent",
        "info",
        f"Order {record.client_id} on {record.symbol} was never found at the venue; it is "
        "recorded as rejected.",
        {},
    )


def _order_mismatch(record: ManagedOrder, order: Order) -> Mismatch | None:
    """Step 4 for one of our orders the venue lists as open."""
    if record.terminal:
        return _mismatch_for(
            record,
            "terminal_but_open",
            "error",
            f"Order {record.client_id} on {record.symbol} was {record.state.value} here but is "
            f"open at the venue ({order.state.value}); it was reopened.",
            {"local_state": record.state.value, "venue_state": order.state.value},
        )
    if record.state == OrderState.PENDING:
        return _mismatch_for(
            record,
            "pending_resolved",
            "info",
            f"Order {record.client_id} on {record.symbol} had an unknown outcome; the venue shows "
            f"it {order.state.value}.",
            {"venue_state": order.state.value},
        )
    differences: list[str] = []
    if order.filled_size != record.filled_size:
        differences.append("filled size")
    if order.price is not None and order.price != record.price:
        differences.append("price")
    if order.size != record.size:
        differences.append("size")
    if order.state != record.state:
        differences.append("state")
    if not differences:
        return None
    severe = "price" in differences or "size" in differences
    return _mismatch_for(
        record,
        "order_field_mismatch",
        "error" if severe else "info",
        f"Order {record.client_id} on {record.symbol} differed from the venue "
        f"({', '.join(differences)}); the venue's version was taken.",
        {"fields": differences},
    )


def _position_key(item: str) -> str:
    return item if item.startswith("spot:") else f"position:{item}"


def _key_symbol(item: str) -> str | None:
    return None if item.startswith("spot:") else item


def _key_label(key: AdapterKey, item: str) -> str:
    name = get_venue(key[0]).name
    if item.startswith("spot:"):
        return f"{item.removeprefix('spot:')} spot balance on {name} {key[1]}"
    return f"{item} on {name} {key[1]}"


def _error_fields(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        names = sorted({str(err["loc"][0]) if err["loc"] else "item" for err in exc.errors()})
        return ", ".join(names)
    return type(exc).__name__
