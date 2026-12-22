"""Order state machine: every one of the 36 (current, new) pairs against the table."""

from __future__ import annotations

import itertools

import pytest

from app.domain.enums import OrderState
from app.domain.order_state import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    InvalidOrderTransition,
    can_transition,
    ensure_transition,
)

S = OrderState

# Written out independently of the implementation, straight from the contract (§8.11).
EXPECTED: dict[OrderState, set[OrderState]] = {
    S.PENDING: {S.RESTING, S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.REJECTED},
    S.RESTING: {S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED},
    S.PARTIALLY_FILLED: {S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED},
    S.FILLED: set(),
    S.CANCELLED: set(),
    S.REJECTED: set(),
}

ALL_PAIRS = list(itertools.product(list(OrderState), repeat=2))


def test_there_are_36_pairs() -> None:
    assert len(ALL_PAIRS) == 36


@pytest.mark.parametrize(("current", "new"), ALL_PAIRS, ids=lambda s: str(s))
def test_transition_pair(current: OrderState, new: OrderState) -> None:
    allowed = new in EXPECTED[current]
    assert can_transition(current, new) is allowed
    if allowed:
        ensure_transition(current, new)
    else:
        with pytest.raises(InvalidOrderTransition, match=f"^{current} -> {new}$"):
            ensure_transition(current, new)


def test_table_matches_expected_exactly() -> None:
    assert {state: set(targets) for state, targets in ALLOWED_TRANSITIONS.items()} == EXPECTED


def test_terminal_states() -> None:
    assert {S.FILLED, S.CANCELLED, S.REJECTED} == TERMINAL_STATES
    for state in TERMINAL_STATES:
        assert not ALLOWED_TRANSITIONS[state]


def test_invalid_transition_is_a_value_error() -> None:
    assert issubclass(InvalidOrderTransition, ValueError)


def test_table_is_read_only() -> None:
    with pytest.raises(TypeError):
        ALLOWED_TRANSITIONS[S.FILLED] = frozenset({S.RESTING})  # type: ignore[index]
