"""Client ids: the venue encoding (D-041) and the block allocator (D-118, §6.3).

Every order the engine sends carries a client id ``n`` (1 .. 2^48 - 1) that maps reversibly to
each venue's own field, so an order whose outcome is unknown can always be found again:

    Lighter client_order_index = n        RISEx client_order_id = str(n)
    OKX clOrdId = str(n)                  Binance / Bybit = str(n)
    Hyperliquid cloid = "0x" + format(n, "032x")

Ids come from a counter per (mode, venue, account). It is never reused, even across a crash:

- ids are handed out from blocks of 64; a block is RESERVED with a compare-and-set UPDATE and
  committed BEFORE any id in it is used;
- a boot starts after the last reserved block (the rest of it is skipped);
- a lost compare-and-set (another writer) re-reads the counter and tries again (5 times).

Decoding is not proof of ownership: an order is ours only when its id has a row in ``orders``
(the order manager's one ownership rule, §6.3).
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.db.models import ClientIdCounterRow
from app.domain.enums import TradingMode, VenueId
from app.domain.models import MAX_CLIENT_ID, is_valid_client_id

__all__ = [
    "CLIENT_ID_BLOCK",
    "ClientIdAllocator",
    "ClientIdsExhausted",
    "ClientIdsUnavailable",
    "decode_client_id",
    "encode_client_id",
]

CLIENT_ID_BLOCK = 64  # ids reserved per database write
CAS_ATTEMPTS = 5  # compare-and-set retries before giving up (another writer keeps winning)

_HEX_CLOID_RE = re.compile(r"0x[0-9a-f]{32}")
_DECIMAL_ID_RE = re.compile(r"[1-9][0-9]{0,14}")
# Venues whose client id is the decimal digits of n.
_DECIMAL_VENUES = frozenset(
    {VenueId.LIGHTER, VenueId.RISEX, VenueId.OKX, VenueId.BINANCE, VenueId.BYBIT}
)


class ClientIdsExhausted(Exception):
    """Every id up to MAX_CLIENT_ID was used for this (mode, venue, account)."""


class ClientIdsUnavailable(Exception):
    """A block could not be reserved: another writer kept winning the compare-and-set."""


def encode_client_id(venue: VenueId, client_id: str) -> str:
    """Our client id as ``venue`` writes it (D-041). ValueError for an invalid id, or for a
    venue without a trading API (Variational)."""
    if not is_valid_client_id(client_id):
        raise ValueError(f"client id {client_id!r} is not a whole number from 1 to {MAX_CLIENT_ID}")
    venue = VenueId(venue)
    n = int(client_id)
    if venue == VenueId.HYPERLIQUID:
        return "0x" + format(n, "032x")
    if venue in _DECIMAL_VENUES:
        return str(n)
    raise ValueError(f"{venue} has no client id encoding (no trading API)")


def decode_client_id(venue: VenueId, raw: str | None) -> str | None:
    """The exact inverse of ``encode_client_id``: our id, or None for anything that does not
    decode to 1 .. MAX_CLIENT_ID (Lighter's "0" = placed in its UI, a foreign cloid, junk).

    Exact means ``encode_client_id(venue, decode_client_id(venue, raw)) == raw`` whenever the
    result is not None: no other spelling (upper-case hex, leading zeros, spaces) decodes.
    """
    if not isinstance(raw, str):
        return None
    try:
        venue = VenueId(venue)
    except ValueError:
        return None
    if venue == VenueId.HYPERLIQUID:
        if _HEX_CLOID_RE.fullmatch(raw) is None:
            return None
        n = int(raw[2:], 16)
    elif venue in _DECIMAL_VENUES:
        if _DECIMAL_ID_RE.fullmatch(raw) is None:
            return None
        n = int(raw)
    else:
        return None
    if not 1 <= n <= MAX_CLIENT_ID:
        return None
    return str(n)


CounterKey = tuple[TradingMode, VenueId, str]


@dataclass
class _Counter:
    next: int  # the next id to hand out
    reserved_until: int  # the last id of the newest committed block (0 = none)
    boot_reserved_until: int  # reserved_until as read at boot (ownership rule, §6.3)
    row_exists: bool
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ClientIdAllocator:
    """Hands out client ids per (mode, venue, account) from committed blocks.

    One ``asyncio.Lock`` per key keeps two concurrent places from taking the same id; the
    compare-and-set keeps two writers (two code paths, or a second engine despite the trading
    lease) from reserving the same block.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        *,
        block: int = CLIENT_ID_BLOCK,
    ) -> None:
        if block < 1:
            raise ValueError("block must be at least 1")
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._block = block
        self._counters: dict[CounterKey, _Counter] = {}
        self._load_lock = asyncio.Lock()

    # --- reading -------------------------------------------------------------------------

    async def load(self, mode: TradingMode, venue: VenueId, account: str) -> None:
        """Read the counter (at boot): the next id is after the last reserved block, so the
        rest of a block a crashed run had reserved is never handed out."""
        key = (TradingMode(mode), VenueId(venue), account)
        async with self._load_lock:
            if key in self._counters:
                return
            stored = await self._read(key)
            reserved = stored if stored is not None else 0
            self._counters[key] = _Counter(
                next=reserved + 1,
                reserved_until=reserved,
                boot_reserved_until=reserved,
                row_exists=stored is not None,
            )

    def boot_reserved_until(self, mode: TradingMode, venue: VenueId, account: str) -> int:
        """``reserved_until`` as read at boot (0 when never loaded or never used). A decodable
        id above it with no ``orders`` row is an ``unknown_own_order`` (§6.3)."""
        counter = self._counters.get((TradingMode(mode), VenueId(venue), account))
        return counter.boot_reserved_until if counter is not None else 0

    def peek_next(self, mode: TradingMode, venue: VenueId, account: str) -> int | None:
        """The next id that would be handed out (for tests and diagnostics), or None."""
        counter = self._counters.get((TradingMode(mode), VenueId(venue), account))
        return counter.next if counter is not None else None

    # --- handing out ---------------------------------------------------------------------

    async def next(self, mode: TradingMode, venue: VenueId, account: str) -> str:
        """The next unused id. Reserves (and commits) a new block first when the current one
        is used up. Raises ClientIdsExhausted or ClientIdsUnavailable; a database error
        propagates (nothing was handed out)."""
        counter = await self._counter(mode, venue, account)
        async with counter.lock:
            if counter.next > counter.reserved_until:
                await self._reserve((TradingMode(mode), VenueId(venue), account), counter)
            n = counter.next
            if n > MAX_CLIENT_ID or n > counter.reserved_until:
                raise ClientIdsExhausted(f"client ids for {venue} {account} are exhausted")
            counter.next = n + 1
            return str(n)

    async def advance_above(self, mode: TradingMode, venue: VenueId, account: str, n: int) -> None:
        """Make sure every id handed out from now on is above ``n`` (an id seen at the venue:
        boot reconciliation, D-117). Reserves a new block by compare-and-set when ``n`` lies
        beyond the current one."""
        counter = await self._counter(mode, venue, account)
        async with counter.lock:
            if counter.next > n:
                return
            counter.next = n + 1
            if counter.next > counter.reserved_until:
                await self._reserve((TradingMode(mode), VenueId(venue), account), counter)

    # --- internals -----------------------------------------------------------------------

    async def _counter(self, mode: TradingMode, venue: VenueId, account: str) -> _Counter:
        key = (TradingMode(mode), VenueId(venue), account)
        if key not in self._counters:
            await self.load(*key)
        return self._counters[key]

    async def _reserve(self, key: CounterKey, counter: _Counter) -> None:
        """Reserve the block starting at ``counter.next`` with compare-and-set, committed before
        returning. On a lost race: re-read, skip past the other writer's block, retry."""
        for _attempt in range(CAS_ATTEMPTS):
            start = max(counter.next, counter.reserved_until + 1)
            if start > MAX_CLIENT_ID:
                raise ClientIdsExhausted(f"client ids for {key[1]} {key[2]} are exhausted")
            new = min(start - 1 + self._block, MAX_CLIENT_ID)
            if await self._compare_and_set(key, counter, new):
                counter.reserved_until = new
                counter.row_exists = True
                counter.next = start
                return
            # Another writer moved the counter: start after whatever it reserved.
            stored = await self._read(key)
            counter.row_exists = stored is not None
            counter.reserved_until = stored if stored is not None else 0
            counter.next = max(counter.next, counter.reserved_until + 1)
        raise ClientIdsUnavailable(f"client ids for {key[1]} {key[2]} could not be reserved")

    async def _compare_and_set(self, key: CounterKey, counter: _Counter, new: int) -> bool:
        mode, venue, account = key
        now: datetime = self._clock()
        async with self._sessionmaker() as session:
            try:
                async with session.begin():
                    if not counter.row_exists:
                        # A missing row is inserted; a conflict means another writer created
                        # it first (the zero-row case).
                        session.add(_counter_row(mode, venue, account, reserved_until=new, now=now))
                        await session.flush()
                        return True
                    result = await session.execute(
                        update(ClientIdCounterRow)
                        .where(
                            ClientIdCounterRow.mode == mode.value,
                            ClientIdCounterRow.venue == venue.value,
                            ClientIdCounterRow.account == account,
                            ClientIdCounterRow.reserved_until == counter.reserved_until,
                        )
                        .values(reserved_until=new, updated_at=now)
                    )
                    return bool(result.rowcount == 1)  # type: ignore[attr-defined]
            except IntegrityError:
                return False

    async def _read(self, key: CounterKey) -> int | None:
        mode, venue, account = key
        async with self._sessionmaker() as session:
            value = await session.scalar(
                select(ClientIdCounterRow.reserved_until).where(
                    ClientIdCounterRow.mode == mode.value,
                    ClientIdCounterRow.venue == venue.value,
                    ClientIdCounterRow.account == account,
                )
            )
        return int(value) if value is not None else None


def _counter_row(
    mode: TradingMode, venue: VenueId, account: str, *, reserved_until: int, now: datetime
) -> ClientIdCounterRow:
    return ClientIdCounterRow(
        mode=mode.value,
        venue=venue.value,
        account=account,
        reserved_until=reserved_until,
        updated_at=now,
    )
