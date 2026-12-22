"""Stream keys, the hub's view of a consumer (``HubSink``), and the coalescing ``Outbox``.

A browser connection is a "sink": the hub pushes WebSocket message models into it, at most at
the throttle rates of the Phase 2 contract §9.4. ``push`` never blocks: if the connection is
slow, its ``Outbox`` keeps only what still matters (D-065):

- for one key, a newer ``book``, forming ``candle`` or ``tickers`` row REPLACES the queued one
  (a slow tab gets the newest state, not a growing backlog);
- ``trades`` accumulate, up to 500 per key (beyond that the oldest are dropped), and go out
  in messages of at most 100;
- a CLOSED candle is never replaced or dropped (charts and later signals need every final bar);
- replies to the client (acks, errors, pongs) use a separate control lane that is always sent
  first, so a ``subscribed`` ack always goes out before that subscription's first data.

    outbox = Outbox()
    outbox.push(key, WsBook(...))       # data lane, coalescing (this is HubSink.push)
    outbox.push_control(WsSubscribed(...))
    message = await outbox.get()        # the connection's sender task sends it
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel

from app.api.schemas import MarketTicker, TradeOut, WsCandle, WsTickers, WsTrades
from app.domain.enums import Timeframe, VenueId

Channel = Literal["book", "trades", "candles", "ticker"]

MAX_QUEUED_TRADES_PER_KEY = 500
MAX_TRADES_PER_MESSAGE = 100
MAX_QUEUED_CONTROL = 200


@dataclass(frozen=True)
class StreamKey:
    channel: Channel
    venue: VenueId
    symbol: str  # canonical, normalised
    timeframe: Timeframe | None = None  # candles only; None for the other channels


class HubSink(Protocol):
    def push(self, key: StreamKey, message: BaseModel) -> None:
        """Queue ``message`` for this consumer. Must never block (see ``Outbox``)."""
        ...


@dataclass
class _QueuedTrades:
    venue: VenueId
    symbol: str
    snapshot: bool
    trades: deque[TradeOut]


class Outbox:
    """The per-connection queue described in the module docstring."""

    def __init__(
        self,
        *,
        max_trades_per_key: int = MAX_QUEUED_TRADES_PER_KEY,
        trades_per_message: int = MAX_TRADES_PER_MESSAGE,
        max_control: int = MAX_QUEUED_CONTROL,
    ) -> None:
        self._max_trades = max_trades_per_key
        self._per_message = trades_per_message
        self._max_control = max_control
        self._control: deque[BaseModel] = deque()
        # Insertion-ordered slots; a replaced slot moves to the end (it is the newest news).
        self._data: OrderedDict[tuple[object, ...], BaseModel | _QueuedTrades] = OrderedDict()
        self._ready = asyncio.Event()
        self._serial = 0
        self.dropped_trades = 0  # trades lost because a slow client let 500 pile up
        self.dropped_control = 0

    def __len__(self) -> int:
        return len(self._control) + len(self._data)

    def _next_serial(self) -> int:
        self._serial += 1
        return self._serial

    def push_control(self, message: BaseModel) -> None:
        if len(self._control) >= self._max_control:
            self._control.popleft()  # a flooding client loses its oldest replies, nothing else
            self.dropped_control += 1
        self._control.append(message)
        self._ready.set()

    def push(self, key: StreamKey, message: BaseModel) -> None:
        if isinstance(message, WsTrades):
            self._push_trades(key, message)
        elif isinstance(message, WsCandle):
            self._push_candle(key, message)
        elif isinstance(message, WsTickers):
            self._push_tickers(message)
        elif key.channel == "book" and getattr(message, "type", None) == "book":
            self._replace(("book", key), message)
        else:  # errors and anything else: queued as is, never merged
            self._data[("other", self._next_serial())] = message
        self._ready.set()

    def _replace(self, slot: tuple[object, ...], message: BaseModel) -> None:
        self._data.pop(slot, None)
        self._data[slot] = message

    def _push_candle(self, key: StreamKey, message: WsCandle) -> None:
        forming_slot = ("candle", key)
        if not message.candle.closed:
            self._replace(forming_slot, message)
            return
        queued = self._data.get(forming_slot)
        if isinstance(queued, WsCandle) and queued.candle.open_time <= message.candle.open_time:
            del self._data[forming_slot]  # the closed version of that bar supersedes it
        self._data[("candle-closed", key, self._next_serial())] = message

    def _push_tickers(self, message: WsTickers) -> None:
        slot = ("tickers",)
        queued = self._data.pop(slot, None)
        rows: dict[tuple[VenueId, str], MarketTicker] = {}
        if isinstance(queued, WsTickers):
            rows = {(row.venue, row.symbol): row for row in queued.tickers}
        for row in message.tickers:
            rows.pop((row.venue, row.symbol), None)
            rows[(row.venue, row.symbol)] = row  # newer row replaces, moves to the end
        self._data[slot] = WsTickers(tickers=list(rows.values()))

    def _push_trades(self, key: StreamKey, message: WsTrades) -> None:
        slot = ("trades", key)
        queued = self._data.get(slot)
        if message.snapshot or not isinstance(queued, _QueuedTrades):
            # A snapshot replaces whatever was queued: the client replaces its list with it.
            entry = _QueuedTrades(message.venue, message.symbol, message.snapshot, deque())
            self._data.pop(slot, None)
            self._data[slot] = entry
        else:
            entry = queued
        for trade in message.trades:
            if len(entry.trades) >= self._max_trades:
                entry.trades.popleft()
                self.dropped_trades += 1
            entry.trades.append(trade)

    def _pop_data(self) -> BaseModel:
        slot, entry = self._data.popitem(last=False)
        if not isinstance(entry, _QueuedTrades):
            return entry
        chunk = [entry.trades.popleft() for _ in range(min(self._per_message, len(entry.trades)))]
        message = WsTrades(
            venue=entry.venue, symbol=entry.symbol, snapshot=entry.snapshot, trades=chunk
        )
        if entry.trades:  # the rest goes next, as a continuation (not a snapshot)
            entry.snapshot = False
            self._data[slot] = entry
            self._data.move_to_end(slot, last=False)
        return message

    def get_nowait(self) -> BaseModel | None:
        """The next message (control lane first), or None when empty."""
        if self._control:
            return self._control.popleft()
        if self._data:
            return self._pop_data()
        return None

    def drain(self) -> list[BaseModel]:
        """Every queued message, in send order (for tests)."""
        out: list[BaseModel] = []
        while (message := self.get_nowait()) is not None:
            out.append(message)
        return out

    async def get(self) -> BaseModel:
        """Wait for the next message (control lane first)."""
        while True:
            message = self.get_nowait()
            if message is not None:
                return message
            self._ready.clear()
            await self._ready.wait()
