"""The pinned merge rule (Part 5 §6.2, D-129): every row, plus the delivery orders that must
not look like anomalies."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.enums import (
    OrderState,
    OrderType,
    Side,
    TimeInForce,
    TradingMode,
    VenueId,
)
from app.domain.models import Order
from app.domain.order_state import ALLOWED_TRANSITIONS, TERMINAL_STATES
from app.orders.merge import merge_venue_update
from app.orders.records import ManagedOrder
from app.orders.types import OrderOwner, OrderPurpose

D = Decimal
T0 = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
SIZE = D("0.200")


def record(**changes: object) -> ManagedOrder:
    base = ManagedOrder(
        row_id=1,
        mode=TradingMode.PAPER,
        venue=VenueId.LIGHTER,
        account="main",
        symbol="SOL-PERP",
        client_id="17",
        side=Side.BUY,
        price=D("100.00"),
        size=SIZE,
        time_in_force=TimeInForce.POST_ONLY,
        post_only=True,
        reduce_only=False,
        owner=OrderOwner(grid_id=3, purpose=OrderPurpose.BID, ladder_epoch=0, rung_index=1),
        state=OrderState.PENDING,
        filled_size=D("0"),
        avg_fill_price=None,
        venue_order_id=None,
        venue_client_id=None,
        reject_reason=None,
        created_at=T0,
        sent_at=T0,
        acked_at=None,
        closed_at=None,
        updated_at=T0,
        venue_updated_at=None,
        unknown_since=None,
        resolve_absent_after=T0 + timedelta(seconds=30),
        cancel_requested_at=None,
        cancel_reason=None,
        cancel_attempts=0,
        last_cancel_at=None,
        amend_unconfirmed=False,
        event_seq=0,
    )
    return base.replace(**changes)


def update(state: OrderState, filled: str = "0", *, at: float = 1.0, **changes: object) -> Order:
    values: dict[str, object] = {
        "client_id": "17",
        "venue": VenueId.LIGHTER,
        "account": "main",
        "symbol": "SOL-PERP",
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "time_in_force": TimeInForce.POST_ONLY,
        "price": D("100.00"),
        "size": SIZE,
        "filled_size": D(filled),
        "avg_fill_price": D("100.00") if D(filled) > 0 else None,
        "state": state,
        "post_only": True,
        "reduce_only": False,
        "venue_order_id": "v9",
        "venue_client_id": "17",
        "created_at": T0,
        "updated_at": T0 + timedelta(seconds=at),
    }
    values.update(changes)
    return Order.model_validate(values)


def apply_record(state: OrderState, filled: str = "0", at: float = 1.0) -> ManagedOrder:
    """A record that already had a venue update at ``at`` seconds."""
    return record(
        state=state,
        filled_size=D(filled),
        avg_fill_price=D("100.00") if D(filled) > 0 else None,
        venue_order_id="v9",
        venue_client_id="17",
        venue_updated_at=T0 + timedelta(seconds=at),
        acked_at=T0 + timedelta(seconds=at),
    )


# --------------------------------------------------------------------------- rule 1: ids


def test_ids_alone_give_ids_only() -> None:
    result = merge_venue_update(record(), update(OrderState.PENDING))
    assert result.kind == "ids_only"
    assert (result.record.venue_order_id, result.record.venue_client_id) == ("v9", "17")
    assert result.record.state == OrderState.PENDING


def test_ids_are_taken_whatever_happens_below() -> None:
    # A stale update still teaches us the venue order id.
    rec = apply_record(OrderState.PARTIALLY_FILLED, "0.100", at=5).replace(venue_order_id=None)
    result = merge_venue_update(rec, update(OrderState.RESTING, at=1))
    assert result.kind == "stale"
    assert result.record.venue_order_id == "v9"
    assert result.record.state == OrderState.PARTIALLY_FILLED


def test_known_ids_are_never_overwritten() -> None:
    rec = apply_record(OrderState.RESTING)
    result = merge_venue_update(rec, update(OrderState.RESTING, venue_order_id="other"))
    assert result.kind == "noop"
    assert result.record.venue_order_id == "v9"


# --------------------------------------------------------------------------- rules 2 to 5


def test_filled_size_never_goes_back() -> None:
    rec = apply_record(OrderState.PARTIALLY_FILLED, "0.100")
    result = merge_venue_update(rec, update(OrderState.PARTIALLY_FILLED, "0.050", at=9))
    assert result.kind == "stale"
    assert result.record == rec


def test_an_older_update_is_stale() -> None:
    rec = apply_record(OrderState.RESTING, at=5)
    result = merge_venue_update(rec, update(OrderState.PARTIALLY_FILLED, "0.050", at=4))
    assert result.kind == "stale"
    assert result.record == rec


def test_a_duplicate_is_a_noop() -> None:
    rec = apply_record(OrderState.RESTING)
    result = merge_venue_update(rec, update(OrderState.RESTING, at=3))
    assert result.kind == "noop"
    assert result.record == rec


def test_a_pending_update_on_a_pending_record_is_a_duplicate() -> None:
    rec = record(venue_order_id="v9", venue_client_id="17")
    assert merge_venue_update(rec, update(OrderState.PENDING)).kind == "noop"


@pytest.mark.parametrize("state", [OrderState.RESTING, OrderState.PARTIALLY_FILLED])
def test_nothing_returns_to_pending(state: OrderState) -> None:
    filled = "0.100" if state == OrderState.PARTIALLY_FILLED else "0"
    rec = apply_record(state, filled)
    result = merge_venue_update(rec, update(OrderState.PENDING, at=9))
    assert result.kind == "stale"
    assert result.record.state == state


# --------------------------------------------------------------------------- rules 6, 7, 8


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STATES))
def test_terminal_stays_terminal(terminal: OrderState) -> None:
    filled = "0.200" if terminal == OrderState.FILLED else "0"
    rec = apply_record(terminal, filled)
    other = OrderState.RESTING
    result = merge_venue_update(rec, update(other, at=9))
    # A filled record: any other state means less filled, so rule 2 (stale) answers first.
    assert result.kind == ("stale" if terminal == OrderState.FILLED else "invalid")
    assert result.record.state == terminal


def test_a_forbidden_transition_is_invalid() -> None:
    # partially filled -> resting is not in the state machine (the filled size would go back
    # as well, so use a size that does not: impossible for resting). Use rejected instead.
    rec = apply_record(OrderState.RESTING)
    result = merge_venue_update(rec, update(OrderState.REJECTED, at=9))
    assert result.kind == "invalid"
    assert result.record.state == OrderState.RESTING


def test_apply_takes_the_venue_fields() -> None:
    rec = record()
    result = merge_venue_update(rec, update(OrderState.PARTIALLY_FILLED, "0.050", at=2))
    assert result.kind == "apply"
    merged = result.record
    assert merged.state == OrderState.PARTIALLY_FILLED
    assert merged.filled_size == D("0.050")
    assert merged.avg_fill_price == D("100.00")
    assert merged.venue_updated_at == T0 + timedelta(seconds=2)
    assert merged.acked_at == T0 + timedelta(seconds=2)  # first known
    assert merged.closed_at is None
    later = merge_venue_update(merged, update(OrderState.FILLED, "0.200", at=3)).record
    assert later.state == OrderState.FILLED
    assert later.acked_at == T0 + timedelta(seconds=2)  # kept
    assert later.closed_at == T0 + timedelta(seconds=3)


def test_apply_clears_an_unknown_outcome() -> None:
    rec = record(unknown_since=T0)
    merged = merge_venue_update(rec, update(OrderState.RESTING)).record
    assert merged.state == OrderState.RESTING and merged.unknown_since is None


def test_every_allowed_transition_applies_and_every_other_does_not() -> None:
    for old, new in itertools.product(list(OrderState), list(OrderState)):
        old_filled = {"filled": "0.200", "partially_filled": "0.050"}.get(old.value, "0")
        new_filled = {"filled": "0.200", "partially_filled": "0.100"}.get(new.value, old_filled)
        if new == OrderState.CANCELLED:
            new_filled = old_filled if old_filled != "0.200" else "0.100"
        if new in (OrderState.RESTING, OrderState.REJECTED, OrderState.PENDING):
            new_filled = "0"
        rec = apply_record(old, old_filled, at=1) if old != OrderState.PENDING else record()
        result = merge_venue_update(rec, update(new, new_filled, at=2))
        if D(new_filled) < D(old_filled) or (new == OrderState.PENDING and old != new):
            assert result.kind == "stale", (old, new)
        elif new == old and D(new_filled) == D(old_filled):
            assert result.kind in ("noop", "ids_only"), (old, new)
        elif old in TERMINAL_STATES:
            assert result.kind == "invalid", (old, new)
        elif new in ALLOWED_TRANSITIONS[old]:
            assert result.kind == "apply", (old, new)
        else:
            assert result.kind == "invalid", (old, new)


# --------------------------------------------------------------------------- delivery orders


def _deliver(updates: list[Order]) -> tuple[ManagedOrder, list[str]]:
    rec = record()
    kinds = []
    for item in updates:
        result = merge_venue_update(rec, item)
        kinds.append(result.kind)
        rec = result.record
    return rec, kinds


def test_stream_pending_stream_resting_and_place_answer_in_either_order() -> None:
    pending = update(OrderState.PENDING, at=1)
    resting = update(OrderState.RESTING, at=2)
    answer = update(OrderState.RESTING, at=2)
    for order in (
        [pending, resting, answer],
        [answer, pending, resting],
        [pending, answer, resting],
    ):
        final, kinds = _deliver(order)
        assert final.state == OrderState.RESTING
        assert "invalid" not in kinds  # the normal paper sequence never looks like an anomaly


def test_a_late_resting_answer_after_a_filled_stream_is_stale() -> None:
    final, kinds = _deliver(
        [update(OrderState.FILLED, "0.200", at=3), update(OrderState.RESTING, at=2)]
    )
    assert kinds == ["apply", "stale"]
    assert final.state == OrderState.FILLED


def test_a_late_resting_answer_with_the_same_time_is_stale_by_size() -> None:
    final, kinds = _deliver(
        [update(OrderState.PARTIALLY_FILLED, "0.100", at=2), update(OrderState.RESTING, at=2)]
    )
    assert kinds == ["apply", "stale"]
    assert final.filled_size == D("0.100")
