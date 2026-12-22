"""A local level-2 order book, and the guard that paces its resyncs (Phase 2 contract §7.6).

Venues send a snapshot, then diffs ("level 109.66 is now 3.2", "level 109.70 is gone"). An
adapter applies them to an ``L2Book`` and publishes ONLY what ``build`` returns: the top
``depth`` levels per side as an ``OrderBook``. ``build`` turns an impossible result (crossed,
locked, a zero size) into ``BookOutOfSync``, so a broken book is resynced, never published:
the grid preview, the arbitrage spread and the Phase 4 paper fills all trust a published book.

    book = L2Book()
    book.replace(bids=[(Decimal("109.65"), Decimal("12.4"))],
                 asks=[(Decimal("109.66"), Decimal("8.1"))])
    book.set_level(Side.BUY, Decimal("109.64"), Decimal("3.02"))   # size 0 deletes the level
    snapshot = book.build(venue=..., symbol="SOL-PERP", depth=50, ts=..., received_at=..., seq=7)

    guard = ResyncGuard()
    wait = guard.may_resync("SOL-PERP")   # 0 = resync now, else seconds to wait
    guard.note_resync("SOL-PERP")
"""

from __future__ import annotations

import heapq
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import Decimal

from pydantic import ValidationError

from app.domain.enums import Side, VenueId
from app.domain.models import BookLevel, OrderBook
from app.venues.errors import BookOutOfSync, VenueDataError

logger = logging.getLogger(__name__)

Level = tuple[Decimal, Decimal]  # (price, size)


class L2Book:
    """Price -> size per side. Prices are dict keys BY VALUE: Decimal("109.66") and
    Decimal("109.660") are the same level (they compare and hash equal)."""

    def __init__(self) -> None:
        self._bids: dict[Decimal, Decimal] = {}
        self._asks: dict[Decimal, Decimal] = {}

    def _side(self, side: Side) -> dict[Decimal, Decimal]:
        return self._bids if Side(side) == Side.BUY else self._asks

    def __len__(self) -> int:
        return len(self._bids) + len(self._asks)

    def clear(self) -> None:
        self._bids.clear()
        self._asks.clear()

    def set_level(self, side: Side, price: Decimal, size: Decimal) -> None:
        """Set one level; a size of 0 deletes it (deleting a level we do not have is normal)."""
        if not price.is_finite() or price <= 0:
            raise VenueDataError(f"price {price} must be above 0", field="book.price")
        if not size.is_finite() or size < 0:
            raise VenueDataError(f"size {size} cannot be negative", field="book.size")
        levels = self._side(side)
        if size == 0:
            levels.pop(price, None)
        else:
            levels[price] = size

    def replace(self, bids: Iterable[Level], asks: Iterable[Level]) -> None:
        """Start again from a full snapshot (zero sizes in it are skipped)."""
        self.clear()
        for price, size in bids:
            self.set_level(Side.BUY, price, size)
        for price, size in asks:
            self.set_level(Side.SELL, price, size)

    def top(self, side: Side, depth: int) -> list[Level]:
        """The best ``depth`` levels of one side, best first. heapq, not a full sort: a
        Lighter book can hold thousands of levels and this runs on every update."""
        if depth <= 0:
            return []
        levels = self._side(side)
        pick = heapq.nlargest if Side(side) == Side.BUY else heapq.nsmallest
        return pick(depth, levels.items(), key=lambda level: level[0])

    def build(
        self,
        *,
        venue: VenueId,
        symbol: str,
        depth: int,
        ts: datetime,
        received_at: datetime,
        seq: int | None,
    ) -> OrderBook:
        """The top ``depth`` levels per side as a validated ``OrderBook``.

        Raises ``BookOutOfSync`` when the result is not a possible book (crossed, locked,
        unsorted or a zero size): the caller marks the symbol as syncing and resyncs."""
        try:
            return OrderBook(
                venue=venue,
                symbol=symbol,
                bids=tuple(BookLevel(price=p, size=s) for p, s in self.top(Side.BUY, depth)),
                asks=tuple(BookLevel(price=p, size=s) for p, s in self.top(Side.SELL, depth)),
                ts=ts,
                received_at=received_at,
                seq=seq,
            )
        except ValidationError as exc:
            reason = exc.errors()[0].get("msg", "invalid book") if exc.errors() else "invalid book"
            raise BookOutOfSync(symbol, str(reason), venue=venue) from None


class ResyncGuard:
    """Paces resyncs per symbol so a broken stream cannot hammer the venue.

    - at least ``min_interval_s`` between two resyncs of one symbol;
    - after ``max_resyncs`` in ``window_s``, the symbol rests (stays unpublished) for
      ``cooldown_s`` and one warning is logged; then it gets a fresh allowance.
    """

    def __init__(
        self,
        *,
        min_interval_s: float = 2.0,
        max_resyncs: int = 5,
        window_s: float = 60.0,
        cooldown_s: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
        label: str = "",
    ) -> None:
        self.min_interval_s = min_interval_s
        self.max_resyncs = max_resyncs
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self.label = label  # for the warning, e.g. "lighter"
        self._monotonic = monotonic
        self._history: dict[str, deque[float]] = {}
        self._cooldown_until: dict[str, float] = {}

    def may_resync(self, symbol: str) -> float:
        """0 = resync now; otherwise the seconds to wait before asking again."""
        now = self._monotonic()
        until = self._cooldown_until.get(symbol)
        if until is not None:
            if now < until:
                return until - now
            del self._cooldown_until[symbol]  # rested: a fresh allowance
        history = self._history.setdefault(symbol, deque())
        while history and history[0] <= now - self.window_s:
            history.popleft()
        if len(history) >= self.max_resyncs:
            history.clear()
            self._cooldown_until[symbol] = now + self.cooldown_s
            logger.warning(
                "%s %s order book: %d resyncs in %.0f s; not published for %.0f s, then retried",
                self.label or "venue",
                symbol,
                self.max_resyncs,
                self.window_s,
                self.cooldown_s,
            )
            return self.cooldown_s
        if history and now - history[-1] < self.min_interval_s:
            return history[-1] + self.min_interval_s - now
        return 0.0

    def note_resync(self, symbol: str) -> None:
        self._history.setdefault(symbol, deque()).append(self._monotonic())
