"""The pinned merge rule for venue updates of an order (Phase 4 contract §6.2, D-129).

Every venue update of one of our orders (the place answer, the own-order stream, a lookup,
the guarded steps of reconciliation) goes through ``merge_venue_update``; only a
reconciliation REPLACEMENT bypasses it (the venue is the truth there, D-031). In this order:

1. IDs: a missing ``venue_order_id`` / ``venue_client_id`` is taken from the update, whatever
   happens below. That alone gives ``ids_only``.
2. A filled size never goes back: ``stale``.
3. Older than the last venue update applied: ``stale``.
4. Same state and same filled size: a duplicate, ``noop`` (or ``ids_only``).
5. Nothing returns to ``pending``: ``stale``.
6. A terminal record with a different state or fill: ``invalid``.
7. A transition the state machine forbids: ``invalid``.
8. Otherwise ``apply``.

Why each rule: the same order arrives from several paths in any order (the place answer, the
stream, a lookup). A place answer computed before a fill must not overwrite the fill (rules 2,
3, 5); the normal paper sequence (accepted ``pending``, then ``resting``, plus the place answer)
must not look like an anomaly (rule 4); and a terminal order must never quietly come back
(rule 6; only reconciliation may reopen it, and records a mismatch when it does).

``stale`` is counted and logged at debug; ``invalid`` is not applied: the caller logs it,
counts an anomaly and asks for a reconciliation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.domain.enums import OrderState
from app.domain.models import Order
from app.domain.order_state import TERMINAL_STATES, can_transition
from app.orders.records import ManagedOrder

__all__ = ["MergeKind", "MergeResult", "merge_venue_update"]

MergeKind = Literal["noop", "ids_only", "stale", "apply", "invalid"]


@dataclass(frozen=True)
class MergeResult:
    kind: MergeKind
    # The record after the merge. For noop, stale and invalid it is the input record, plus
    # any venue ids rule 1 took (they are taken "whatever happens below").
    record: ManagedOrder
    detail: str | None


def merge_venue_update(record: ManagedOrder, update: Order) -> MergeResult:
    """Merge one venue ``update`` of ``record`` (see the module docstring for the rule)."""
    # 1. IDs: always taken when we did not have them yet.
    merged = record
    if record.venue_order_id is None and update.venue_order_id is not None:
        merged = merged.replace(venue_order_id=update.venue_order_id)
    if record.venue_client_id is None and update.venue_client_id is not None:
        merged = merged.replace(venue_client_id=update.venue_client_id)
    ids_taken = merged is not record

    # 2. A filled size never goes back.
    if update.filled_size < record.filled_size:
        return MergeResult(
            "stale",
            merged,
            f"filled size {update.filled_size} is below the {record.filled_size} already known",
        )
    # 3. An update older than the last one applied.
    if record.venue_updated_at is not None and update.updated_at < record.venue_updated_at:
        return MergeResult("stale", merged, "older than the last venue update applied")
    # 4. A duplicate (a pending update on a pending record is this case).
    if update.state == record.state and update.filled_size == record.filled_size:
        return MergeResult("ids_only" if ids_taken else "noop", merged, None)
    # 5. Nothing returns to pending.
    if update.state == OrderState.PENDING:
        return MergeResult("stale", merged, f"pending after {record.state}")
    # 6. Terminal stays terminal.
    if record.state in TERMINAL_STATES:
        return MergeResult(
            "invalid",
            merged,
            f"{record.state} order updated to {update.state} "
            f"(filled {update.filled_size} of {update.size})",
        )
    # 7. The state machine.
    if not can_transition(record.state, update.state):
        return MergeResult("invalid", merged, f"{record.state} -> {update.state}")
    # 8. Apply.
    applied = merged.replace(
        state=update.state,
        filled_size=update.filled_size,
        avg_fill_price=update.avg_fill_price,
        price=update.price if update.price is not None else merged.price,
        size=update.size,
        reject_reason=(
            update.reject_reason if update.reject_reason is not None else merged.reject_reason
        ),
        venue_updated_at=update.updated_at,
        acked_at=merged.acked_at if merged.acked_at is not None else update.updated_at,
        closed_at=update.updated_at if update.state in TERMINAL_STATES else merged.closed_at,
        # The outcome is known once the venue reports anything but pending.
        unknown_since=None,
    )
    return MergeResult("apply", applied, None)
