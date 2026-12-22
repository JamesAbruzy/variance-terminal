"""Resolving orders whose outcome is unknown (Phase 4 contract §6.8, D-131).

An order is ``pending`` with ``unknown_since`` set when its place call timed out, raised an
unclear error, answered "pending", or when it was loaded at boot (a crash may have happened
between its row's commit and the send). It is NEVER re-sent, and its rung stays blocked. Every
second, each such order whose next lookup is due gets one:

1. ``get_order`` (rate gate ``LOOKUP`` at ``EXIT``), with a backoff per order of 1, 2, 5, 10,
   30 s, then every 30 s;
2. an ``Order``: merged (the pinned merge rule);
3. ``None`` while the order's ``resolve_absent_after`` is unset or in the future: stay pending
   (the venue may still execute it: a Lighter transaction can sit in the sequencer);
4. ``None`` after it, AND absent from a ``get_open_orders`` read started after it, AND no fill
   references it, AND no place call for it is still running: ``rejected``, mismatch
   ``pending_absent`` (info);
5. an exception: stay pending; retry.

One unresolved for 60 s raises the alert ``order_unknown`` (warning), once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from app.core.scheduler import Cancellable
from app.domain.enums import OrderState
from app.orders.reconcile import pending_absent_mismatch
from app.orders.records import ManagedOrder
from app.orders.types import Priority, RequestKind
from app.orders.worker import ApplyLookup, ResolveAbsent
from app.venues.registry import get_venue

if TYPE_CHECKING:
    from app.orders.manager import OrderManager
    from app.venues.base import AdapterKey

logger = logging.getLogger(__name__)

__all__ = ["LOOKUP_BACKOFF_S", "UnknownResolver"]

LOOKUP_BACKOFF_S: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)  # then every 30 s
TICK_S = 1.0
ALERT_AFTER_S = 60.0


@dataclass
class _Lookups:
    # The ``unknown_since`` of the unknown episode this state belongs to. A record that was
    # resolved and then reopened by reconciliation (§6.8, ``terminal_but_open``) is a NEW
    # episode: it gets a fresh backoff and its own alert, however soon it was reopened.
    since: datetime | None = None
    done: int = 0
    next_due: datetime | None = None
    running: bool = False
    alerted: bool = False


def lookup_priority(record: ManagedOrder) -> Priority:
    """``EXIT`` for an unknown-outcome lookup, but ``URGENT`` while the order has a pending
    cancel request: the lookup then decides whether that cancel is still needed, so it is
    cancel work. Why: cancels re-sent to an order the venue never received ("not open" every
    5 s) are URGENT and can keep a shared window above the engine's share; an EXIT lookup would
    then never get a slot, and the order (and the kill switch waiting for it) never resolve."""
    return Priority.URGENT if record.cancel_wanted else Priority.EXIT


class UnknownResolver:
    def __init__(self, manager: OrderManager) -> None:
        self._om = manager
        self._state: dict[tuple[AdapterKey, int], _Lookups] = {}
        self._timer: Cancellable | None = None
        self._stopped = True

    def start(self) -> None:
        self._stopped = False
        self._arm()

    def stop(self) -> None:
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm(self) -> None:
        if self._stopped:
            return
        scheduler = self._om.scheduler
        self._timer = scheduler.call_at(scheduler.now() + timedelta(seconds=TICK_S), self._tick)

    def _tick(self) -> None:
        self._timer = None
        try:
            self.scan()
        finally:
            self._arm()

    def scan(self) -> None:
        """Start a lookup for every unknown order whose next one is due (and alert once for
        any unresolved for 60 s)."""
        now = self._om.scheduler.now()
        seen: set[tuple[AdapterKey, int]] = set()
        for key, worker in self._om.workers().items():
            for record in worker.live_records():
                if record.state != OrderState.PENDING or record.unknown_since is None:
                    continue
                state_key = (key, record.row_id)
                seen.add(state_key)
                state = self._state.get(state_key)
                if state is None or (not state.running and state.since != record.unknown_since):
                    # First seen, or a new unknown episode: an order resolved and reopened
                    # before a scan could forget its old state would otherwise inherit that
                    # episode's 30 s backoff and its "already alerted".
                    state = _Lookups(since=record.unknown_since)
                    self._state[state_key] = state
                if state.next_due is None:
                    state.next_due = record.unknown_since + timedelta(seconds=LOOKUP_BACKOFF_S[0])
                if not state.alerted and now - record.unknown_since >= timedelta(
                    seconds=ALERT_AFTER_S
                ):
                    state.alerted = True
                    self._alert(record)
                if state.running or now < state.next_due:
                    continue
                state.running = True
                self._om.spawn(self._resolve(key, record.row_id, state))
        # Forget orders that are resolved (or left memory).
        for gone in [k for k in self._state if k not in seen and not self._state[k].running]:
            del self._state[gone]

    def _alert(self, record: ManagedOrder) -> None:
        name = get_venue(record.venue).name
        grid = f" (grid {record.owner.grid_id})" if record.owner.grid_id is not None else ""
        self._om.alerts.alert(
            "order_unknown",
            "warning",
            f"Order {record.client_id} on {name} has an unknown outcome",
            f"{record.side.value} {record.size} {record.symbol}{grid}: its place answer was "
            "unclear 60 s ago and the venue has not confirmed it either way yet. It is never "
            "sent again; its rung stays blocked until it is resolved.",
            key=f"order_unknown:{record.venue.value}:{record.account}:{record.client_id}",
            grid_id=record.owner.grid_id,
        )

    async def _resolve(self, key: AdapterKey, row_id: int, state: _Lookups) -> None:
        try:
            await self._resolve_once(key, row_id)
        except Exception as exc:  # stay pending; the next lookup retries (fail closed)
            logger.info("Lookup of an unknown order failed (%s); retrying", type(exc).__name__)
        finally:
            state.running = False
            state.done += 1
            index = min(state.done, len(LOOKUP_BACKOFF_S) - 1)
            state.next_due = self._om.scheduler.now() + timedelta(seconds=LOOKUP_BACKOFF_S[index])

    async def _resolve_once(self, key: AdapterKey, row_id: int) -> None:
        om = self._om
        worker = om.workers()[key]
        record = worker.get(row_id)
        if record is None or record.state != OrderState.PENDING:
            return
        adapter = om.trading_adapters()[key]
        gate = om.gate(key)
        priority = lookup_priority(record)
        await gate.acquire(RequestKind.LOOKUP, priority)
        order = await adapter.get_order(record.symbol, client_id=record.client_id)
        if order is not None:
            await worker.run(ApplyLookup(row_id=row_id, order=order))
            return
        record = worker.get(row_id)
        if record is None or record.state != OrderState.PENDING:
            return
        now = om.scheduler.now()
        after = record.resolve_absent_after
        if after is None or now < after:
            return  # never automatic, or the venue may still execute it
        if om.send_in_flight(row_id):
            return
        read_started_at: datetime = om.scheduler.now()
        await gate.acquire(RequestKind.READ_OPEN_ORDERS, priority)
        open_orders = await adapter.get_open_orders(record.symbol)
        for venue_order in open_orders:
            client_id = venue_order.client_id or worker.decode(venue_order.venue_client_id)
            same_venue_id = (
                record.venue_order_id is not None
                and venue_order.venue_order_id == record.venue_order_id
            )
            if client_id == record.client_id or same_venue_id:
                await worker.run(ApplyLookup(row_id=row_id, order=venue_order))
                return
        mismatch = pending_absent_mismatch(record)
        resolved = await worker.run(
            ResolveAbsent(
                row_id=row_id, read_started_at=read_started_at, mismatch=mismatch.stored()
            )
        )
        if resolved:
            om.reconciler.note_open(key, mismatch)
