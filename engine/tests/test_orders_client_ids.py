"""Client ids: the venue encoding (D-041) and the compare-and-set block allocator (D-118, §6.3)."""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers import FakeClock, create_schema, query_db, sqlite_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import TradingMode, VenueId
from app.domain.models import MAX_CLIENT_ID
from app.orders.client_ids import (
    CLIENT_ID_BLOCK,
    ClientIdAllocator,
    ClientIdsExhausted,
    ClientIdsUnavailable,
    decode_client_id,
    encode_client_id,
)

PAPER = TradingMode.PAPER
LIGHTER = VenueId.LIGHTER


# --------------------------------------------------------------------------- encoding

ENCODINGS = [
    (VenueId.LIGHTER, "1", "1"),
    (VenueId.LIGHTER, "281474976710655", "281474976710655"),
    (VenueId.RISEX, "42", "42"),
    (VenueId.OKX, "42", "42"),
    (VenueId.BINANCE, "42", "42"),
    (VenueId.BYBIT, "42", "42"),
    (VenueId.HYPERLIQUID, "3", "0x00000000000000000000000000000003"),
    (VenueId.HYPERLIQUID, "281474976710655", "0x" + "0" * 20 + "f" * 12),  # 2^48 - 1
]


@pytest.mark.parametrize(("venue", "client_id", "raw"), ENCODINGS)
def test_encoding_matches_d041(venue: VenueId, client_id: str, raw: str) -> None:
    assert encode_client_id(venue, client_id) == raw
    assert decode_client_id(venue, raw) == client_id


@pytest.mark.parametrize("bad", ["0", "01", "-1", str(MAX_CLIENT_ID + 1), "", "1.0", " 1"])
def test_encoding_refuses_invalid_ids(bad: str) -> None:
    with pytest.raises(ValueError):
        encode_client_id(VenueId.LIGHTER, bad)


def test_variational_has_no_encoding() -> None:
    with pytest.raises(ValueError, match="no client id encoding"):
        encode_client_id(VenueId.VARIATIONAL, "1")
    assert decode_client_id(VenueId.VARIATIONAL, "1") is None


@pytest.mark.parametrize(
    ("venue", "raw"),
    [
        (VenueId.LIGHTER, "0"),  # placed in Lighter's UI
        (VenueId.LIGHTER, "007"),
        (VenueId.LIGHTER, "1 "),
        (VenueId.LIGHTER, str(MAX_CLIENT_ID + 1)),
        (VenueId.LIGHTER, "abc"),
        (VenueId.LIGHTER, None),
        (VenueId.BINANCE, "autoclose-123"),
        (VenueId.BINANCE, "web_abc"),
        (VenueId.HYPERLIQUID, "0x0000000000000000000000000000000A"),  # upper-case hex
        (VenueId.HYPERLIQUID, "0x00000000000000000000000000000000"),  # 0
        (VenueId.HYPERLIQUID, "0x" + "f" * 32),  # above 48 bits
        (VenueId.HYPERLIQUID, "0x3"),
        (VenueId.HYPERLIQUID, "3"),
    ],
)
def test_decoding_is_strict(venue: VenueId, raw: str | None) -> None:
    assert decode_client_id(venue, raw) is None


def test_decoding_is_the_exact_inverse() -> None:
    rng = random.Random(41)
    venues = [v for v in VenueId if v != VenueId.VARIATIONAL]
    for _ in range(2000):
        n = rng.choice([1, 2, 63, 64, 65, MAX_CLIENT_ID, rng.randint(1, MAX_CLIENT_ID)])
        venue = rng.choice(venues)
        raw = encode_client_id(venue, str(n))
        assert decode_client_id(venue, raw) == str(n)
        # ... and every decodable raw text re-encodes to itself.
        assert encode_client_id(venue, decode_client_id(venue, raw) or "") == raw


# --------------------------------------------------------------------------- the allocator


@pytest.fixture
async def sessionmaker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    db_path = tmp_path / "ids.db"
    create_schema(db_path)
    engine = make_engine(sqlite_url(db_path))
    yield make_sessionmaker(engine)
    await engine.dispose()


def _reserved(tmp_path: Path) -> list[tuple[str, str, str, int]]:
    return query_db(
        tmp_path / "ids.db",
        "SELECT mode, venue, account, reserved_until FROM client_id_counters ORDER BY venue",
    )


async def test_ids_start_at_1_and_a_block_is_committed_first(
    sessionmaker: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    allocator = ClientIdAllocator(sessionmaker, FakeClock())
    assert _reserved(tmp_path) == []
    assert await allocator.next(PAPER, LIGHTER, "main") == "1"
    # The block was committed BEFORE the id was handed out.
    assert _reserved(tmp_path) == [("paper", "lighter", "main", CLIENT_ID_BLOCK)]
    ids = [await allocator.next(PAPER, LIGHTER, "main") for _ in range(70)]
    assert ids == [str(n) for n in range(2, 72)]
    assert _reserved(tmp_path) == [("paper", "lighter", "main", 2 * CLIENT_ID_BLOCK)]


async def test_counters_are_per_mode_venue_and_account(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    allocator = ClientIdAllocator(sessionmaker, FakeClock())
    assert await allocator.next(PAPER, LIGHTER, "main") == "1"
    assert await allocator.next(PAPER, LIGHTER, "grid-sol") == "1"
    assert await allocator.next(PAPER, VenueId.BINANCE, "main") == "1"
    assert await allocator.next(TradingMode.LIVE, LIGHTER, "main") == "1"
    assert await allocator.next(PAPER, LIGHTER, "main") == "2"


async def test_a_boot_skips_the_rest_of_the_last_block(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    first = ClientIdAllocator(sessionmaker, FakeClock())
    used = [await first.next(PAPER, LIGHTER, "main") for _ in range(5)]
    assert used == ["1", "2", "3", "4", "5"]
    # A crash: the allocator is gone. A new one never hands out 6..64 (maybe used already).
    second = ClientIdAllocator(sessionmaker, FakeClock())
    await second.load(PAPER, LIGHTER, "main")
    assert second.boot_reserved_until(PAPER, LIGHTER, "main") == CLIENT_ID_BLOCK
    assert await second.next(PAPER, LIGHTER, "main") == str(CLIENT_ID_BLOCK + 1)


async def test_two_writers_never_share_an_id(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    # Two allocators on one database (two code paths, or a second engine despite the lease):
    # the compare-and-set gives each its own blocks.
    one = ClientIdAllocator(sessionmaker, FakeClock(), block=4)
    two = ClientIdAllocator(sessionmaker, FakeClock(), block=4)
    await one.load(PAPER, LIGHTER, "main")
    await two.load(PAPER, LIGHTER, "main")

    async def take(allocator: ClientIdAllocator, n: int) -> list[str]:
        ids: list[str] = []
        while len(ids) < n:
            try:
                ids.append(await allocator.next(PAPER, LIGHTER, "main"))
            except ClientIdsUnavailable:
                # Lost the compare-and-set 5 times in a row (a slow machine): nothing was handed
                # out, so asking again is safe. This test is about ids never being shared.
                await asyncio.sleep(0)
        return ids

    a, b = await asyncio.wait_for(asyncio.gather(take(one, 30), take(two, 30)), timeout=60)
    assert len(set(a) | set(b)) == 60
    assert all(int(x) >= 1 for x in a + b)


async def test_concurrent_places_in_one_allocator_get_distinct_ids(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    allocator = ClientIdAllocator(sessionmaker, FakeClock(), block=8)
    ids = await asyncio.gather(*(allocator.next(PAPER, LIGHTER, "main") for _ in range(50)))
    assert sorted(int(x) for x in ids) == list(range(1, 51))


async def test_advance_above_skips_ids_seen_at_the_venue(
    sessionmaker: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    allocator = ClientIdAllocator(sessionmaker, FakeClock())
    assert await allocator.next(PAPER, LIGHTER, "main") == "1"
    await allocator.advance_above(PAPER, LIGHTER, "main", 10)  # within the block
    assert await allocator.next(PAPER, LIGHTER, "main") == "11"
    await allocator.advance_above(PAPER, LIGHTER, "main", 500)  # beyond it: a new block
    assert _reserved(tmp_path)[0][3] >= 501
    assert await allocator.next(PAPER, LIGHTER, "main") == "501"
    await allocator.advance_above(PAPER, LIGHTER, "main", 3)  # below: nothing changes
    assert await allocator.next(PAPER, LIGHTER, "main") == "502"


async def test_exhausted_ids_are_refused(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    allocator = ClientIdAllocator(sessionmaker, FakeClock())
    await allocator.advance_above(PAPER, LIGHTER, "main", MAX_CLIENT_ID - 2)
    assert await allocator.next(PAPER, LIGHTER, "main") == str(MAX_CLIENT_ID - 1)
    assert await allocator.next(PAPER, LIGHTER, "main") == str(MAX_CLIENT_ID)
    with pytest.raises(ClientIdsExhausted):
        await allocator.next(PAPER, LIGHTER, "main")


async def test_a_writer_that_keeps_losing_gives_up(
    sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    allocator = ClientIdAllocator(sessionmaker, FakeClock())
    await allocator.next(PAPER, LIGHTER, "main")
    calls = 0

    async def always_lose(*_args: object) -> bool:
        nonlocal calls
        calls += 1
        return False

    monkeypatch.setattr(allocator, "_compare_and_set", always_lose)
    for _ in range(CLIENT_ID_BLOCK - 1):
        await allocator.next(PAPER, LIGHTER, "main")  # still inside the first block
    with pytest.raises(ClientIdsUnavailable):
        await allocator.next(PAPER, LIGHTER, "main")
    assert calls == 5


async def test_a_lost_race_skips_the_other_writers_block(
    sessionmaker: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    mine = ClientIdAllocator(sessionmaker, FakeClock(), block=4)
    assert await mine.next(PAPER, LIGHTER, "main") == "1"
    other = ClientIdAllocator(sessionmaker, FakeClock(), block=100)
    await other.load(PAPER, LIGHTER, "main")
    assert await other.next(PAPER, LIGHTER, "main") == "5"  # reserves 5..104
    for expected in ("2", "3", "4"):
        assert await mine.next(PAPER, LIGHTER, "main") == expected
    # Mine's compare-and-set (4 -> 8) loses; it re-reads 104 and starts after it.
    assert await mine.next(PAPER, LIGHTER, "main") == "105"
