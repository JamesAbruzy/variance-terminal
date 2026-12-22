"""Engine-side consumers of market data: market listeners, and the ``MarketView`` protocol.

Browser connections are hub *sinks*: they get books and trades throttled and coalesced (a
book every 250 ms, trades in batches), which is right for a screen and wrong for a matching
engine. The paper venue and the grid runners need EVERY print, in order, the moment it arrives
(D-128). So the hub has a second kind of consumer:

    handle = await hub.add_market_listener(VenueId.LIGHTER, "SOL-PERP", listener)
    ...                                   # listener.on_book / on_trade / on_book_invalid
    hub.remove_market_listener(handle)    # the normal 30 s grace then applies

- Delivery is inline, in the adapter's order, BEFORE the throttled fan-out to browsers, and
  never coalesced. ``on_trade`` also gets the hub's receive time (our clock), which the paper
  venue compares with the time its orders went live (D-106).
- On registration the current book is delivered at once (when the hub holds a live one); past
  trades are never replayed.
- ``on_book_invalid`` says "the last book you got is not the venue's state any more": the
  adapter restarted that book's sync ("book resync") or the venue disconnected ("venue
  disconnected"). A listener drops its book until the next one arrives.
- A listener holds its streams like a watchlist pin (no grace period while registered), and
  engine streams come first: when a channel is at its 50-stream cap, registering a listener
  ends the newest BROWSER stream of that venue and channel. It never ends a pin or another
  listener's stream.
- Listener callbacks must return at once and never do I/O (they run inside the adapter's
  socket reader). One that raises is logged (throttled) and counted; the others still get the
  data.

``MarketView`` is the read side the paper venue and the runners depend on. ``MarketDataHub``
implements it for real; ``app.paper.replay.ReplayMarket`` implements it from recorded tapes,
so tests and replays never touch the network.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Protocol

from app.domain.enums import Timeframe, VenueId
from app.domain.models import Candle, MarketMeta, OrderBook, RateLimitBudget, Ticker, Trade
from app.venues.hyperliquid.constants import MAX_BOOK_LEVELS as HYPERLIQUID_BOOK_LEVELS

# The channels a market listener can follow (candles and tickers have no listener form).
LISTENER_CHANNELS: frozenset[str] = frozenset({"book", "trades"})

# Venues whose books carry fewer levels than the hub asks for (50). Hyperliquid's l2Book has at
# most 20 levels a side (D-077): a price below its 20th bid may still have size the book never
# shows, which the paper venue's queue model must treat as unknown (§8.6).
VENUE_BOOK_LEVELS: Mapping[VenueId, int] = MappingProxyType(
    {VenueId.HYPERLIQUID: HYPERLIQUID_BOOK_LEVELS}
)

REASON_BOOK_RESYNC = "book resync"
REASON_VENUE_DISCONNECTED = "venue disconnected"


class MarketListener(Protocol):
    """An engine consumer of one market's books and trades (see the module docstring)."""

    def on_book(self, book: OrderBook) -> None: ...

    def on_trade(self, trade: Trade, received_at: datetime) -> None:
        """``received_at`` is the hub's clock when the trade arrived."""
        ...

    def on_book_invalid(self, venue: VenueId, symbol: str, reason: str) -> None: ...


@dataclass(frozen=True)
class ListenerHandle:
    """What ``add_market_listener`` returns; pass it to ``remove_market_listener``."""

    id: int
    venue: VenueId
    symbol: str
    channels: frozenset[str]


# (venue, connected, reason): called where the hub writes its debounced connected /
# disconnected event-log entries; ``reason`` is None when connected.
ConnectionListener = Callable[[VenueId, bool, str | None], None]


class MarketView(Protocol):
    """What the paper venue and the grid runners read from market data (Phase 4 §8.2).

    Implemented by ``MarketDataHub`` and by ``app.paper.replay.ReplayMarket``."""

    @property
    def venues(self) -> list[VenueId]:
        """The venues serving market data, in registry order."""
        ...

    def market_meta(self, venue: VenueId, symbol: str) -> MarketMeta: ...

    def markets(self, venue: VenueId) -> list[MarketMeta]: ...

    def live_book(self, venue: VenueId, symbol: str) -> OrderBook | None: ...

    def live_ticker(self, venue: VenueId, symbol: str) -> Ticker | None: ...

    def book_depth_cap(self, venue: VenueId) -> int:
        """How many levels a side a published book of ``venue`` can hold at most."""
        ...

    def rest_budget(self, venue: VenueId) -> RateLimitBudget | None:
        """The market-data REST budget as last read (None before the first read)."""
        ...

    async def add_market_listener(
        self,
        venue: VenueId,
        symbol: str,
        listener: MarketListener,
        *,
        channels: frozenset[str] = LISTENER_CHANNELS,
    ) -> ListenerHandle: ...

    def remove_market_listener(self, handle: ListenerHandle) -> None: ...

    def add_connection_listener(self, callback: ConnectionListener) -> None: ...

    async def candles(
        self,
        venue: VenueId,
        symbol: str,
        timeframe: Timeframe,
        *,
        limit: int = 500,
        end: datetime | None = None,
    ) -> list[Candle]: ...
