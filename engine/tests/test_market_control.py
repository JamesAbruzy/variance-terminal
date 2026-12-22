"""ControlBudget: the per-venue pace of the hub's subscribe / unsubscribe calls (control.py)."""

from __future__ import annotations

import asyncio

import pytest

from app.engine.market_data.control import ControlBudget


class Mono:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


async def test_calls_fit_the_sliding_window() -> None:
    mono = Mono()
    budget = ControlBudget(3, window_s=60.0, monotonic=mono)
    assert budget.limited and budget.headroom() == 3
    for _ in range(3):
        budget.enqueue()
        assert await budget.take(lambda: True) is True
        mono.t += 1.0
    assert budget.sent_in_window() == 3 and budget.headroom() == 0
    assert budget.retry_after_s() == pytest.approx(57.0)  # the first call leaves at 1060
    assert budget.retry_after_whole_s() == 57
    mono.t = 1060.0
    assert budget.headroom() == 1  # the first call left the window


async def test_planned_calls_count_against_the_headroom() -> None:
    budget = ControlBudget(2, monotonic=Mono())
    budget.enqueue()
    budget.enqueue()
    assert budget.headroom() == 0 and budget.queued == 2
    assert await budget.take(lambda: False) is False  # no longer needed: nothing is spent
    assert budget.headroom() == 1 and budget.sent_in_window() == 0 and budget.queued == 1


async def test_a_call_waits_for_room_and_is_dropped_when_no_longer_needed() -> None:
    budget = ControlBudget(1, window_s=0.2)
    budget.enqueue()
    assert await budget.take(lambda: True) is True
    wanted = True
    budget.enqueue()
    waiting = asyncio.create_task(budget.take(lambda: wanted))
    await asyncio.sleep(0.05)
    assert not waiting.done()  # the window is full: it waits
    wanted = False  # e.g. the stream was dropped meanwhile
    assert await asyncio.wait_for(waiting, 1.0) is False
    assert budget.queued == 0  # nothing sent for it, and its planned slot is free again
    budget.enqueue()
    assert await budget.take(lambda: True) is True  # the window has room again by now
    budget.enqueue()
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await budget.take(lambda: True) is True  # paced: it went out once the window rolled
    assert loop.time() - started >= 0.1


async def test_unlimited_and_bad_limits() -> None:
    budget = ControlBudget(None)
    assert budget.limited is False and budget.headroom() is None
    budget.enqueue()
    assert await budget.take(lambda: True) is True
    for bad in (0, -1, True):
        with pytest.raises(ValueError):
            ControlBudget(bad)
    with pytest.raises(ValueError):
        ControlBudget(5, window_s=0)
