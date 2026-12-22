"""Backoff, AttemptLimiter and WeightBudget (reconnect pacing and REST budgets, D-058, D-064)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.enums import VenueId
from app.venues.common.backoff import AttemptLimiter, Backoff
from app.venues.common.budget import WeightBudget
from app.venues.errors import VenueRateLimited

NOW = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)


class Mono:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


# --------------------------------------------------------------------------- Backoff


def test_backoff_doubles_to_the_cap_without_jitter() -> None:
    backoff = Backoff(random=lambda: 0.5)  # jitter factor 0.8 + 0.4 * 0.5 = 1.0
    delays = [backoff.next_delay() for _ in range(9)]
    assert delays == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
    assert backoff.attempt == 9


def test_backoff_jitter_bounds() -> None:
    assert Backoff(random=lambda: 0.0).next_delay() == pytest.approx(0.4)
    assert Backoff(random=lambda: 1.0).next_delay() == pytest.approx(0.6)


def test_backoff_reset() -> None:
    backoff = Backoff(random=lambda: 0.5)
    for _ in range(4):
        backoff.next_delay()
    backoff.reset()
    assert backoff.next_delay() == 0.5


def test_backoff_validates_its_arguments() -> None:
    with pytest.raises(ValueError):
        Backoff(base_s=0)
    with pytest.raises(ValueError):
        Backoff(jitter=(1.2, 0.8))


# --------------------------------------------------------------------------- AttemptLimiter


def test_attempt_limiter_allows_ten_a_minute() -> None:
    mono = Mono()
    limiter = AttemptLimiter(10, monotonic=mono)
    for _ in range(10):
        assert limiter.seconds_until_allowed() == 0
        limiter.record()
    assert limiter.seconds_until_allowed() == pytest.approx(60.0)
    mono.t += 45
    assert limiter.seconds_until_allowed() == pytest.approx(15.0)
    mono.t += 15
    assert limiter.seconds_until_allowed() == 0


async def test_attempt_limiter_acquire_waits() -> None:
    mono = Mono()
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        mono.t += seconds

    limiter = AttemptLimiter(2, monotonic=mono, sleep=fake_sleep)
    await limiter.acquire()
    await limiter.acquire()
    await limiter.acquire()  # the third waits for the first to leave the window
    assert slept == [pytest.approx(60.0)]


# --------------------------------------------------------------------------- WeightBudget


async def test_budget_takes_weight_and_rolls_over() -> None:
    mono = Mono()
    budget = WeightBudget(100, window_s=60, monotonic=mono)
    await budget.acquire(40)
    mono.t += 10
    await budget.acquire(50)
    assert budget.remaining() == 10
    mono.t += 50  # the first 40 leave the window
    assert budget.remaining() == 50
    mono.t += 10
    assert budget.remaining() == 100


async def test_budget_waits_when_the_wait_is_short() -> None:
    budget = WeightBudget(10, window_s=0.2)  # the real clock: a short window
    await budget.acquire(10)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await budget.acquire(5, max_wait_s=1.0)
    assert loop.time() - started >= 0.15


async def test_budget_raises_when_the_wait_is_long() -> None:
    mono = Mono()
    budget = WeightBudget(100, monotonic=mono, venue=VenueId.HYPERLIQUID)
    await budget.acquire(100)
    mono.t += 30
    with pytest.raises(VenueRateLimited) as exc:
        await budget.acquire(1, max_wait_s=5.0)
    assert exc.value.retry_after_s == pytest.approx(30.0)
    assert exc.value.venue == VenueId.HYPERLIQUID


async def test_budget_refuses_impossible_weights() -> None:
    budget = WeightBudget(10)
    with pytest.raises(ValueError):
        await budget.acquire(11)
    with pytest.raises(ValueError):
        await budget.acquire(-1)


async def test_note_server_usage_empties_the_budget_for_a_window() -> None:
    mono = Mono()
    budget = WeightBudget(1200, monotonic=mono, venue=VenueId.BINANCE)
    budget.note_server_usage(used=1900, server_limit=2400)  # 79 %: fine
    assert budget.remaining() == 1200
    budget.note_server_usage(used=1921, server_limit=2400)  # above 80 % of the venue's limit
    assert budget.remaining() == 0
    with pytest.raises(VenueRateLimited):
        await budget.acquire(1)
    mono.t += 60
    assert budget.remaining() == 1200
    await budget.acquire(1)


async def test_snapshot() -> None:
    mono = Mono()
    budget = WeightBudget(600, monotonic=mono)
    await budget.acquire(20)
    snap = budget.snapshot(VenueId.HYPERLIQUID, NOW)
    assert (snap.venue, snap.limit, snap.remaining, snap.window_seconds) == (
        VenueId.HYPERLIQUID,
        600,
        580,
        60,
    )
    assert snap.resets_at is None
    assert snap.updated_at == NOW
    budget.note_server_usage(used=590, server_limit=600)
    blocked = budget.snapshot(VenueId.HYPERLIQUID, NOW)
    assert blocked.remaining == 0
    assert blocked.resets_at == NOW + timedelta(seconds=60)
