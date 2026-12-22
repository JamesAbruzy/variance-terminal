"""Binance's official local order book procedure, one market at a time (no I/O here).

Binance sends only CHANGES on the diff-depth stream, so a correct book needs a REST snapshot
glued to the stream at exactly the right event (docs/venues/binance.md, "Market data
(WebSocket)"):

1. Subscribe to ``<s>@depth@100ms`` and BUFFER the events.
2. Fetch a snapshot (``GET .../depth?limit=1000``), which carries ``lastUpdateId`` (L).
3. Drop buffered events the snapshot already contains.
4. The first event applied must straddle L (futures ``U <= L <= u``; spot ``U <= L+1 <= u``).
5. Every later event must continue the chain (futures ``pu ==`` the previous ``u``; spot
   ``U ==`` the previous ``u + 1``). Anything else means an event was lost: start again.

``DepthSync`` implements those rules and nothing else. The adapter feeds it events and
snapshots and acts on the returned ``Outcome``: fetch a snapshot, publish the book, or
resync (through ``ResyncGuard``). It never publishes anything while syncing, and the adapter
publishes only what ``L2Book.build`` accepts (never a crossed book).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.domain.enums import Side
from app.venues.binance.constants import MAX_BUFFERED_EVENTS, Product
from app.venues.binance.parse import DepthEvent, DepthSnapshot
from app.venues.common.book import L2Book
from app.venues.errors import VenueDataError


@dataclass(frozen=True)
class ChainRules:
    """How one Binance product glues a snapshot to its diff stream (the official steps)."""

    product: Product

    def already_in_snapshot(self, event: DepthEvent, last_update_id: int) -> bool:
        if self.product == Product.FUTURES:
            return event.final_id < last_update_id
        return event.final_id <= last_update_id

    def straddles(self, event: DepthEvent, last_update_id: int) -> bool:
        if self.product == Product.FUTURES:
            return event.first_id <= last_update_id <= event.final_id
        return event.first_id <= last_update_id + 1 <= event.final_id

    def continues(self, event: DepthEvent, previous_final_id: int) -> bool:
        if self.product == Product.FUTURES:
            return event.prev_final_id == previous_final_id
        return event.first_id == previous_final_id + 1


FUTURES_RULES = ChainRules(Product.FUTURES)
SPOT_RULES = ChainRules(Product.SPOT)


class Action(StrEnum):
    NONE = "none"  # buffered or dropped: nothing to do
    FETCH_SNAPSHOT = "fetch_snapshot"  # the first event is buffered: take the snapshot now
    PUBLISH = "publish"  # the book changed and may be published (after L2Book.build)
    RESYNC = "resync"  # continuity broken: start again (through the resync guard)


@dataclass(frozen=True)
class Outcome:
    action: Action
    reason: str = ""
    event: DepthEvent | None = None  # PUBLISH: the newest applied event (its E and u)


NOTHING = Outcome(Action.NONE)


class Phase(StrEnum):
    BUFFERING = "buffering"  # no snapshot yet: events are kept
    AWAIT_FIRST = "await_first"  # snapshot applied; the next event must straddle it
    LIVE = "live"  # in sync: every event must continue the chain
    PAUSED = "paused"  # resting after a break (the guard said wait): events are ignored


class DepthSync:
    def __init__(self, rules: ChainRules, *, max_buffer: int = MAX_BUFFERED_EVENTS) -> None:
        self.rules = rules
        self.max_buffer = max_buffer
        self.book = L2Book()
        self.phase = Phase.BUFFERING
        self._buffer: list[DepthEvent] = []
        self._snapshot_requested = False
        self._last_update_id: int | None = None  # the snapshot's L
        self._previous_final_id: int | None = None  # u of the last applied event

    @property
    def buffered(self) -> int:
        return len(self._buffer)

    @property
    def in_sync(self) -> bool:
        return self.phase == Phase.LIVE

    def reset(self) -> None:
        """Start from scratch: an empty book, buffering, no snapshot asked for yet."""
        self.book.clear()
        self.phase = Phase.BUFFERING
        self._buffer.clear()
        self._snapshot_requested = False
        self._last_update_id = None
        self._previous_final_id = None

    def pause(self) -> None:
        """Stop using the stream until ``reset`` (the resync guard asked us to wait)."""
        self.reset()
        self.phase = Phase.PAUSED

    # --- input ---------------------------------------------------------------------------

    def on_event(self, event: DepthEvent) -> Outcome:
        if self.phase == Phase.PAUSED:
            return NOTHING
        if self.phase == Phase.BUFFERING:
            if len(self._buffer) >= self.max_buffer:
                return Outcome(Action.RESYNC, f"more than {self.max_buffer} events buffered")
            self._buffer.append(event)
            if not self._snapshot_requested:
                # Ask for the snapshot only now: the stream is flowing, so the snapshot cannot
                # be older than everything we buffered.
                self._snapshot_requested = True
                return Outcome(Action.FETCH_SNAPSHOT)
            return NOTHING
        result = self._apply_checked(event)
        if result is not None:
            return result
        return Outcome(Action.PUBLISH, event=event)

    def on_snapshot(self, snapshot: DepthSnapshot) -> Outcome:
        """Glue a snapshot to the buffered events (steps 3-5)."""
        if self.phase != Phase.BUFFERING or not self._snapshot_requested:
            return NOTHING  # a late answer for a sync that was restarted meanwhile
        try:
            self.book.replace(snapshot.bids, snapshot.asks)
        except VenueDataError as exc:
            return Outcome(Action.RESYNC, f"bad snapshot: {exc}")
        self._last_update_id = snapshot.last_update_id
        self.phase = Phase.AWAIT_FIRST
        pending, self._buffer = self._buffer, []
        last_applied: DepthEvent | None = None
        for event in pending:
            result = self._apply_checked(event)
            if result is None:
                last_applied = event
            elif result.action == Action.RESYNC:
                return result
            # else: already in the snapshot (step 3), skipped
        if last_applied is None:
            return NOTHING  # nothing newer than the snapshot yet: publish on the next event
        return Outcome(Action.PUBLISH, event=last_applied)

    # --- rules ---------------------------------------------------------------------------

    def _apply_checked(self, event: DepthEvent) -> Outcome | None:
        """Apply one event in AWAIT_FIRST / LIVE.

        None = applied; NOTHING = skipped (already in the snapshot); RESYNC = broken."""
        if self.phase == Phase.AWAIT_FIRST:
            if self._last_update_id is None:  # cannot happen; fail safe rather than guess
                return Outcome(Action.RESYNC, "no snapshot id")
            if self.rules.already_in_snapshot(event, self._last_update_id):
                return NOTHING  # older than the snapshot: already in it
            if not self.rules.straddles(event, self._last_update_id):
                return Outcome(
                    Action.RESYNC,
                    f"the snapshot ({self._last_update_id}) is older than the stream "
                    f"(first event U={event.first_id})",
                )
        else:
            if self._previous_final_id is None:  # cannot happen; fail safe rather than guess
                return Outcome(Action.RESYNC, "no previous event")
            if not self.rules.continues(event, self._previous_final_id):
                return Outcome(
                    Action.RESYNC,
                    f"gap in the diff stream after u={self._previous_final_id} "
                    f"(next U={event.first_id}, pu={event.prev_final_id})",
                )
        try:
            for price, size in event.bids:
                self.book.set_level(Side.BUY, price, size)  # size 0 deletes the level
            for price, size in event.asks:
                self.book.set_level(Side.SELL, price, size)
        except VenueDataError as exc:  # half applied: the book cannot be trusted any more
            return Outcome(Action.RESYNC, f"bad level: {exc}")
        self._previous_final_id = event.final_id
        self.phase = Phase.LIVE
        return None
