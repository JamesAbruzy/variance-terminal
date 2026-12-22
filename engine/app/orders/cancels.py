"""The cancel keeper: a cancel request is kept until the order is terminal (§6.5, D-130).

The first ``cancel()`` of a live order persists the request on the order's row
(``cancel_requested_at``). From then on the order manager KEEPS sending it, whatever any single
attempt answered, until the order is terminal:

- after an attempt that returned normally ("acknowledged"): the next one after
  ``cancel_ack_wait_s`` (5 s) if the order is still not terminal (the acknowledgement does not
  prove the order is gone: it may fill first, or the venue may have queued it);
- after ``not_open`` or ``unknown``: after 0.5, 1, 2, then 5 s, then every 5 s, measured from
  the previous attempt; and AT ONCE when the worker applies a venue update showing the order
  live (a place that was still on its way has landed);
- after 6 attempts without a terminal state, a reconciliation (trigger ``anomaly``) runs.

The keeper resumes at boot for every loaded live record with a request, so a restart never
forgets a cancel. It also takes a request back whenever it was not tracking one it should
(``resume``): a record that reconciliation REOPENED (``terminal_but_open``) still carries the
request it had before it went terminal, and an idempotent re-request (``cancel()`` on a record
that already has one) heals a request nobody is sending any more.

Why so persistent: a cancel sent while the place was still on its way answers "not open"; the
place then lands and rests. Without the keeper, a switched-off grid would keep a live bid and a
disarm would wait for ever. Re-sending a cancel cannot add exposure (the worst answer is
``OrderNotOpen``, D-034).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from app.core.scheduler import Cancellable, Scheduler
from app.domain.enums import OrderState
from app.orders.records import ManagedOrder

__all__ = ["CANCEL_RETRY_DELAYS_S", "AttemptOutcome", "CancelKeeper"]

AttemptOutcome = Literal["acknowledged", "not_open", "unknown"]
# Delays before the 2nd, 3rd, 4th and 5th attempt after a not_open / unknown answer; then the
# last one repeats ("0, 0.5, 1, 2 and 5 s, then every 5 s", the first attempt being at 0).
CANCEL_RETRY_DELAYS_S: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0)
RECONCILE_AFTER_ATTEMPTS = 6

KeeperKey = tuple[object, int]  # (account key, row id)


@dataclass
class _Pending:
    attempts: int = 0
    last_outcome: AttemptOutcome | None = None
    last_at: datetime | None = None
    timer: Cancellable | None = None
    triggered: bool = False  # an immediate re-send was already started for a live update


class CancelKeeper:
    """Schedules every cancel attempt after the first; the order manager makes the attempts.

    ``attempt(account_key, row_id)`` starts one attempt (the manager runs it as a task and calls
    ``attempt_done`` with its outcome). ``reconcile(account_key)`` asks for a reconciliation.
    """

    def __init__(
        self,
        *,
        scheduler: Scheduler,
        attempt: Callable[[object, int], None],
        reconcile: Callable[[object], None],
        ack_wait_s: float = 5.0,
    ) -> None:
        self._scheduler = scheduler
        self._attempt = attempt
        self._reconcile = reconcile
        self._ack_wait_s = ack_wait_s
        self._pending: dict[KeeperKey, _Pending] = {}
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True
        for state in self._pending.values():
            if state.timer is not None:
                state.timer.cancel()
        self._pending.clear()

    def tracked(self) -> int:
        """How many orders have a cancel being kept (for tests and System Monitoring)."""
        return len(self._pending)

    def attempts(self, account_key: object, row_id: int) -> int:
        state = self._pending.get((account_key, row_id))
        return state.attempts if state is not None else 0

    def is_tracking(self, account_key: object, row_id: int) -> bool:
        """Does the keeper hold this order's request (its next attempt is scheduled, or one is
        running)? False before the first attempt has finished, and after the record went
        terminal."""
        return (account_key, row_id) in self._pending

    # --- the schedule ----------------------------------------------------------------------

    def resume(self, account_key: object, records: list[ManagedOrder]) -> None:
        """Take back the request of every live record that has one, with an attempt at once:
        at boot (every loaded record), for a record reconciliation reopened, and for a request
        found untracked by ``cancel()``. The order manager runs at most one attempt per order
        at a time, so a resume that races another attempt sends nothing twice."""
        for record in records:
            if record.cancel_wanted:
                self._pending.setdefault((account_key, record.row_id), _Pending())
                self._attempt(account_key, record.row_id)

    def attempt_done(
        self, account_key: object, record: ManagedOrder | None, outcome: AttemptOutcome
    ) -> None:
        """One attempt finished with ``outcome``: schedule the next one (if still needed)."""
        if self._stopped or record is None:
            return
        key = (account_key, record.row_id)
        if not record.cancel_wanted:  # terminal (or no request): nothing more to send
            self._drop(key)
            return
        state = self._pending.setdefault(key, _Pending())
        state.attempts += 1
        state.last_outcome = outcome
        state.last_at = self._scheduler.now()
        state.triggered = False
        if state.attempts % RECONCILE_AFTER_ATTEMPTS == 0:
            self._reconcile(account_key)
        if outcome == "acknowledged":
            delay = self._ack_wait_s
        else:
            index = min(state.attempts - 1, len(CANCEL_RETRY_DELAYS_S) - 1)
            delay = CANCEL_RETRY_DELAYS_S[index]
        self._schedule(key, state, state.last_at + timedelta(seconds=delay))

    def on_record(self, account_key: object, record: ManagedOrder, venue_update: bool) -> None:
        """A committed change of ``record``. Terminal: forget it. Shown live by the venue after a
        ``not_open`` / ``unknown`` attempt: send the cancel again at once."""
        key = (account_key, record.row_id)
        state = self._pending.get(key)
        if not record.cancel_wanted:
            if state is not None:
                self._drop(key)
            return
        if state is None or not venue_update or state.triggered:
            return
        shows_live = record.state != OrderState.PENDING or record.venue_order_id is not None
        if shows_live and state.last_outcome in ("not_open", "unknown"):
            state.triggered = True
            if state.timer is not None:
                state.timer.cancel()
                state.timer = None
            self._attempt(account_key, record.row_id)

    def _schedule(self, key: KeeperKey, state: _Pending, when: datetime) -> None:
        if state.timer is not None:
            state.timer.cancel()
        account_key, row_id = key

        def fire() -> None:
            state.timer = None
            if not self._stopped and key in self._pending:
                self._attempt(account_key, row_id)

        state.timer = self._scheduler.call_at(when, fire)

    def _drop(self, key: KeeperKey) -> None:
        state = self._pending.pop(key, None)
        if state is not None and state.timer is not None:
            state.timer.cancel()
