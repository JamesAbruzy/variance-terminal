"""The rate gate (Part 5 §6.10, D-119): every window, priorities, URGENT's bound and the
market-data reduction."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from app.core.config import LighterAccountTier
from app.core.scheduler import VirtualScheduler
from app.domain.enums import VenueId
from app.orders.limits import RateLimitSpec, RateWindow, rate_limit_spec
from app.orders.rate import OrderRateGate
from app.orders.types import Priority, RequestKind

T0 = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
PLACE, CANCEL, LOOKUP = RequestKind.PLACE, RequestKind.CANCEL, RequestKind.LOOKUP
URGENT, EXIT, ENTRY = Priority.URGENT, Priority.EXIT, Priority.ENTRY


def small_spec(*, engine: int = 2, venue: int = 4, shared: bool = False) -> RateLimitSpec:
    return RateLimitSpec(
        windows=(RateWindow("w", 10.0, engine, venue, shared),),
        costs={kind: {"w": 1} for kind in RequestKind},
    )


def gate(
    scheduler: VirtualScheduler,
    spec: RateLimitSpec | None = None,
    market: int | None = 0,
    venue: VenueId = VenueId.LIGHTER,
) -> OrderRateGate:
    return OrderRateGate(
        venue,
        "main",
        spec or small_spec(),
        scheduler=scheduler,
        monotonic=lambda: scheduler.now().timestamp(),
        market_usage=lambda window: market,
    )


async def _start(coro: object) -> asyncio.Task[None]:
    task = asyncio.create_task(coro)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    return task


async def test_within_the_engine_share_requests_go_at_once() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler)
    await g.acquire(PLACE, ENTRY)
    await g.acquire(PLACE, EXIT)
    assert g.remaining() == 0
    assert g.waiting() == 0


async def test_a_full_window_waits_until_units_expire() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler)
    await g.acquire(PLACE, ENTRY)
    await scheduler.advance(4)
    await g.acquire(PLACE, ENTRY)
    third = await _start(g.acquire(PLACE, ENTRY))
    assert not third.done()
    assert g.waiting() == 1
    await scheduler.advance(5.9)  # the first unit expires at 10 s
    assert not third.done()
    await scheduler.advance(0.2)
    assert third.done()
    assert g.waiting() == 0


async def test_exit_waiters_go_before_entry_and_fifo_within_a_priority() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, small_spec(engine=1, venue=1))
    await g.acquire(PLACE, ENTRY)
    order: list[str] = []

    async def take(name: str, priority: Priority) -> None:
        await g.acquire(PLACE, priority)
        order.append(name)

    tasks = [
        await _start(take("entry-1", ENTRY)),
        await _start(take("exit-1", EXIT)),
        await _start(take("entry-2", ENTRY)),
        await _start(take("exit-2", EXIT)),
    ]
    for _ in range(4):
        await scheduler.advance(10.1)
    await asyncio.gather(*tasks)
    assert order == ["exit-1", "exit-2", "entry-1", "entry-2"]


async def test_a_new_entry_never_jumps_a_waiting_exit() -> None:
    scheduler = VirtualScheduler(T0)
    spec = RateLimitSpec(
        windows=(RateWindow("w", 10.0, 2, 2, False),),
        costs={PLACE: {"w": 1}, LOOKUP: {"w": 2}},
    )
    g = gate(scheduler, spec)
    await g.acquire(PLACE, ENTRY)
    lookup = await _start(g.acquire(LOOKUP, EXIT))  # needs 2: waits
    entry = await _start(g.acquire(PLACE, ENTRY))  # 1 would fit, but an EXIT waits ahead
    assert not lookup.done() and not entry.done()
    await scheduler.advance(10.1)
    assert lookup.done()
    assert not entry.done()  # the lookup took the whole window
    await scheduler.advance(10.1)
    assert entry.done()


async def test_urgent_may_use_the_venue_reserve_but_never_beyond_it() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, small_spec(engine=2, venue=4))
    for _ in range(2):
        await g.acquire(PLACE, ENTRY)
    await g.acquire(CANCEL, URGENT)  # 3 > the engine's 2, within the venue's 4
    await g.acquire(CANCEL, URGENT)
    fifth = await _start(g.acquire(CANCEL, URGENT))
    assert not fifth.done()  # past the venue's own limit the venue would only answer 429
    entry = await _start(g.acquire(PLACE, ENTRY))
    await scheduler.advance(10.1)
    assert fifth.done()
    assert entry.done()
    assert g.remaining() == 0


async def test_urgent_goes_ahead_of_waiting_entries() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, small_spec(engine=1, venue=3))
    await g.acquire(PLACE, ENTRY)
    entry = await _start(g.acquire(PLACE, ENTRY))
    await g.acquire(CANCEL, URGENT)  # does not wait behind the ENTRY waiter
    assert not entry.done()


@pytest.mark.parametrize(("market", "allowed"), [(0, 4), (1, 3), (3, 1), (10, 0), (None, 2)])
async def test_urgent_in_a_shared_window_leaves_market_datas_use(
    market: int | None, allowed: int
) -> None:
    # Venue limit 4, engine share 2. Market data used `market` units; unknown (None) counts
    # as its whole share (venue - engine = 2).
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, small_spec(engine=2, venue=4, shared=True), market=market)
    granted = 0
    for _ in range(6):
        task = await _start(g.acquire(CANCEL, URGENT))
        await asyncio.sleep(0)
        if not task.done():
            task.cancel()
            break
        granted += 1
    assert granted == allowed


async def test_costs_per_kind_follow_the_spec() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, rate_limit_spec(VenueId.HYPERLIQUID, None), venue=VenueId.HYPERLIQUID)
    await g.acquire(RequestKind.CANCEL_ALL, URGENT)  # 21
    await g.acquire(RequestKind.READ_OPEN_ORDERS, EXIT)  # 20
    await g.acquire(RequestKind.LOOKUP, EXIT)  # 2
    await g.acquire(PLACE, ENTRY)  # 1
    snap = g.snapshot(scheduler.now())
    (window,) = snap.windows
    assert (window.name, window.used, window.limit, window.venue_limit) == (
        "ip_weight",
        44,
        600,
        1200,
    )
    assert window.used_by == {"orders": 1, "cancels": 21, "reads": 22}
    assert window.remaining == 556
    assert window.window_seconds == 60
    assert g.remaining() == 556


async def test_lighter_standard_counts_everything_in_one_minute() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, rate_limit_spec(VenueId.LIGHTER, LighterAccountTier.STANDARD), market=30)
    for _ in range(10):
        await g.acquire(PLACE, ENTRY)
    for _ in range(20):
        await g.acquire(LOOKUP, EXIT)
    assert g.remaining() == 0
    blocked = await _start(g.acquire(PLACE, ENTRY))
    assert not blocked.done()  # the engine's 30 a minute, places and reads together
    # Market data used its 30, so even a cancel has no room in the 60.
    cancel = await _start(g.acquire(CANCEL, URGENT))
    assert not cancel.done()
    await scheduler.advance(60.1)
    assert cancel.done() and blocked.done()
    snapshot = g.snapshot(scheduler.now())
    names = [w.name for w in snapshot.windows]
    assert names == ["requests", "single_cancels"]


async def test_waiting_counts_and_cancelled_waiters_leave() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, small_spec(engine=1, venue=1))
    await g.acquire(PLACE, ENTRY)
    first = await _start(g.acquire(PLACE, ENTRY))
    await scheduler.advance(2)
    second = await _start(g.acquire(PLACE, ENTRY))
    assert g.waiting() == 2
    assert g.oldest_wait_s() == pytest.approx(2.0)
    first.cancel()
    await asyncio.sleep(0)
    assert g.waiting() == 1
    await scheduler.advance(8.1)
    assert second.done()
    assert g.waiting() == 0
    assert g.oldest_wait_s() is None
    snap = g.snapshot(scheduler.now())
    assert (snap.venue, snap.account, snap.waiting) == (VenueId.LIGHTER, "main", 0)


async def test_a_cost_above_the_limit_waits_instead_of_spinning() -> None:
    scheduler = VirtualScheduler(T0)
    spec = RateLimitSpec(windows=(RateWindow("w", 10.0, 1, 1, False),), costs={LOOKUP: {"w": 5}})
    g = gate(scheduler, spec)
    task = await _start(g.acquire(LOOKUP, EXIT))
    await scheduler.advance(30)
    assert not task.done()  # never fits as configured; it waits, it does not loop
    assert scheduler.pending() >= 1
    task.cancel()
    await asyncio.sleep(0)


async def test_a_first_request_goes_ahead_of_waiting_urgent_ones() -> None:
    # The kill switch's cancel-all (1 request) must not wait behind the individual cancels it
    # makes unnecessary: ``first`` queues ahead of every waiter, URGENT ones included, and
    # still respects URGENT's limit (D-132).
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, small_spec(engine=2, venue=2))
    await g.acquire(PLACE, ENTRY)
    await g.acquire(PLACE, ENTRY)
    cancels = [await _start(g.acquire(CANCEL, URGENT)) for _ in range(3)]
    cancel_all = await _start(g.acquire(RequestKind.CANCEL_ALL, URGENT, first=True))
    assert g.waiting() == 4 and not cancel_all.done()  # the window is full: everyone waits
    await scheduler.advance(10.1)  # two units free up
    assert cancel_all.done()  # first, although it arrived last
    assert [task.done() for task in cancels] == [True, False, False]
    await scheduler.advance(10.1)
    assert all(task.done() for task in cancels)  # the others follow in arrival order


async def test_only_an_urgent_request_can_go_first() -> None:
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler)
    with pytest.raises(ValueError, match="URGENT"):
        await g.acquire(PLACE, EXIT, first=True)
    assert g.remaining() == 2  # nothing was counted


async def test_admits_now_tells_whether_a_request_would_wait_and_counts_nothing() -> None:
    # The kill switch asks before it queues single cancels behind a full window.
    scheduler = VirtualScheduler(T0)
    g = gate(scheduler, small_spec(engine=2, venue=3))
    assert g.admits_now(CANCEL, URGENT) and g.admits_now(PLACE, ENTRY)
    await g.acquire(PLACE, ENTRY)
    await g.acquire(PLACE, ENTRY)
    assert not g.admits_now(PLACE, ENTRY)  # the engine's share is used up
    assert g.admits_now(CANCEL, URGENT)  # URGENT still has the venue's reserve
    assert g.remaining() == 0 and g.waiting() == 0  # asking counted nothing
    await g.acquire(CANCEL, URGENT)
    assert not g.admits_now(CANCEL, URGENT)  # the venue's own limit
    await scheduler.advance(10.1)
    assert g.admits_now(CANCEL, URGENT)
    # Someone at least as urgent waiting ahead: a new request would queue behind it, even
    # when it would fit by itself (here a cancel-all costs 3, a cancel 1).
    spec = RateLimitSpec(
        windows=(RateWindow("w", 10.0, 2, 3, False),),
        costs={kind: {"w": 3 if kind == RequestKind.CANCEL_ALL else 1} for kind in RequestKind},
    )
    g = gate(scheduler, spec)
    await g.acquire(CANCEL, URGENT)
    first = await _start(g.acquire(RequestKind.CANCEL_ALL, URGENT, first=True))
    assert not first.done()  # 1 + 3 > 3
    assert not g.admits_now(CANCEL, URGENT)  # 1 + 1 fits, but the cancel-all is ahead
    assert not g.admits_now(PLACE, ENTRY)
    await scheduler.advance(10.1)
    assert first.done()
