"""Saving a running grid and market-rule changes: what a reload may and may not do (Phase 4
contract §9.2, §9.8, §9.10; D-114, D-127, D-133).

Three Phase 4 review findings, each pinned here against the real paper venue, order manager
and supervisor (``runner_fakes.build_world``):

1. **A save never fires the stop loss by itself.** The stop used to be anchored to the NEW
   ladder's lowest rung at once, so dragging a range above the price, shifting bins up or
   re-saving a trailed dynamic grid sold the whole position although the price had not moved.
   The current ladder now counts only once it has exposure of its own or the price has been at
   or above its lowest rung; every lot keeps the stop of the ladder it was BOUGHT on (a dust
   re-tag does not move it, also across a restart).
2. **A failed reload never returns to ACTIVE unchecked.** Every failure branch (bids that will
   not cancel, fills in transit, no market rules, a ladder that cannot be built, a ladder with
   error issues) ends in ERROR with the reason; a grid already in ERROR keeps its first error.
   ``rt.error`` is cleared only by an arm check that has just passed, or by switching the grid
   on again.
3. **A market-rules reload that fails runs once.** It enters ERROR with one alert and is not
   retried until the rules change again, the operator saves, or switches the grid off and on.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from runner_fakes import (
    GRID_SOL,
    GridWorld,
    build_world,
    crash_world,
    record_modes,
    rules_unavailable,
    save_settings,
    set_rules,
    sol_grid_config,
)
from sqlalchemy import select

from app.db.models import EventLogRow, GridLotRow, GridRuntimeRow
from app.domain.enums import Side
from app.grid.config import GridConfig
from app.grid.store import get_grid, update_grid
from app.orders.types import OrderPurpose
from app.strategies.grid import runner as runner_module
from app.strategies.grid.status import RunnerMode

D = Decimal
STOP_100 = {"stop_loss_bps": "100"}
STOP_300 = {"stop_loss_bps": "300"}
ABOVE = {"min_price": "105", "max_price": "115"}  # entirely above the price (about 99.9)
EPOCH_0_STOP = D("93.12")  # the first ladder's lowest rung (96) x 0.97


# --------------------------------------------------------------------------- helpers


async def switched_on(world: GridWorld, config: GridConfig, *, arm: bool = True) -> int:
    grid_id = await world.create_grid(config)
    await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
    result = await world.enable(grid_id)
    assert result.ok, result
    if arm:
        world.arm()
    await world.advance(1)
    return grid_id


async def hold_rung_2(world: GridWorld, grid_id: int, *, size: str = "2") -> None:
    """A print at 99.900 fills rung 2's bid (99.919 x 1.000, or part of it)."""
    await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
    await world.feed(world.trade("h1", price="99.900", size=size, side=Side.SELL))
    await world.advance(1)


def bid_orders(world: GridWorld, grid_id: int) -> list[Any]:
    return [o for o in world.all_orders(grid_id) if o.owner.purpose == OrderPurpose.BID]


def assert_stop_untouched(world: GridWorld, grid_id: int, *, held: Decimal, stop: Any) -> None:
    runner = world.runner(grid_id)
    assert runner.rt.stop_state == "none"
    assert runner.open_qty() == held
    assert world.position(GRID_SOL.venue, GRID_SOL.symbol) == held
    assert runner.current_stop() == stop
    assert runner.mode not in (RunnerMode.STOP_EXIT, RunnerMode.STOPPED)
    assert not [o for o in world.all_orders(grid_id) if o.owner.purpose == OrderPurpose.STOP_EXIT]
    assert "grid_stop_loss" not in world.alerts.kinds()


def bin_config(lo: int, hi: int) -> GridConfig:
    return sol_grid_config(
        grid_type="bin",
        range=None,
        bins={"anchor_price": "100", "bin_step_bps": 50, "lo": lo, "hi": hi},
        ladder={"rungs": None, "spacing": "auto", "spacing_bps": None, "placement": 0},
        risk=STOP_300,
    )


# --------------------------------------------------------------------------- 1. the stop


async def test_dragging_the_range_above_the_price_never_fires_the_stop(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(risk=STOP_300))
        runner = world.runner(grid_id)
        await hold_rung_2(world, grid_id)
        assert runner.current_stop() == EPOCH_0_STOP
        (exit_before,) = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        await save_settings(world, grid_id, sol_grid_config(range=ABOVE, risk=STOP_300))
        await world.advance(30)
        # The new ladder's own stop would be 105 x 0.97 = 101.85, above the price 99.915: it
        # bought nothing and rests nothing, so it is not the stop. The lot keeps its own.
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
        assert (runner.rt.ladder_epoch, runner.mode) == (1, RunnerMode.ACTIVE)
        exits = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        assert [o.row_id for o in exits] == [exit_before.row_id]  # the exit keeps resting
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []  # out of range

        # Still a real stop: the price comes up into the new ladder (it counts from now on),
        # the bid at 105 buys, then the price falls below 101.85: it fires and sells it all.
        await world.feed(world.book(bids=[("106.000", "50")], asks=[("106.010", "50")]))
        await world.advance(2)
        assert runner.current_stop() == D("101.85")
        assert [o.price for o in world.live_by_purpose(grid_id, OrderPurpose.BID)] == [D("105.000")]
        await world.feed(world.book(bids=[("104.990", "50")], asks=[("105.010", "50")]))
        await world.feed(world.trade("p1", price="104.990", size="5", side=Side.SELL))
        await world.advance(2)
        assert runner.open_qty() == D("1.952")  # 1.000 from the first ladder + 0.952 at 105
        await world.feed(world.book(bids=[("101.500", "50")], asks=[("101.510", "50")]))
        await world.advance(3)
        assert runner.mode == RunnerMode.STOPPED
        assert runner.rt.stop_state == "hit"
        assert runner.open_qty() == 0
        assert world.position(GRID_SOL.venue, GRID_SOL.symbol) == 0
    finally:
        await world.close()


async def test_shifting_bins_up_never_fires_the_stop(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, bin_config(-8, 2))
        runner = world.runner(grid_id)
        assert runner.ladder is not None
        lowest = runner.ladder.rungs[0].price
        top_bid = max(o.price for o in world.live_by_purpose(grid_id, OrderPurpose.BID))
        await world.feed(world.book(bids=[("99.490", "50")], asks=[("99.510", "50")]))
        await world.feed(world.trade("h1", price="99.490", size="5", side=Side.SELL))
        await world.advance(1)
        held = runner.open_qty()
        assert held > 0
        assert top_bid == D("99.502")
        stop = runner.current_stop()
        assert stop == lowest * D("0.97")
        # Shift the whole ladder up by 12 bins (lowest bin about 102.01: its stop, about
        # 98.95, would be above the price 99.5).
        await save_settings(world, grid_id, bin_config(4, 14))
        await world.advance(30)
        assert runner.ladder is not None and runner.ladder.rungs[0].price > D("102")
        assert_stop_untouched(world, grid_id, held=held, stop=stop)
    finally:
        await world.close()


async def test_switching_on_with_a_saved_range_above_the_price_never_fires_the_stop(
    tmp_path: Path,
) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(risk=STOP_300))
        runner = world.runner(grid_id)
        await hold_rung_2(world, grid_id)
        await world.disable(grid_id)
        await world.advance(5)
        assert runner.mode == RunnerMode.STOPPED
        # Saved while switched off: applied when the grid is switched on again.
        await save_settings(world, grid_id, sol_grid_config(range=ABOVE, risk=STOP_300))
        assert runner.rt.ladder_epoch == 0
        result = await world.enable(grid_id)
        assert result.ok, result
        await world.advance(30)
        assert runner.rt.ladder_epoch == 1
        assert runner.rt.config_revision == 2
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
        assert runner.mode == RunnerMode.ACTIVE
    finally:
        await world.close()


async def test_saving_while_disarmed_never_fires_the_stop_before_or_after_arming(
    tmp_path: Path,
) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(risk=STOP_300))
        runner = world.runner(grid_id)
        await hold_rung_2(world, grid_id)
        await world.disarm()
        await world.advance(2)
        await save_settings(world, grid_id, sol_grid_config(range=ABOVE, risk=STOP_300))
        await world.advance(10)
        assert runner.mode == RunnerMode.OBSERVE
        assert runner.rt.ladder_epoch == 1
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
        world.arm()
        await world.advance(30)
        assert runner.mode == RunnerMode.ACTIVE
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
    finally:
        await world.close()


async def test_a_dust_lot_re_tagged_by_a_reload_keeps_the_stop_of_the_ladder_it_was_bought_on(
    tmp_path: Path,
) -> None:
    """0.020 SOL (below the 0.050 minimum) is bought on rung 2; the reload re-tags it to the
    new ladder's nearest rung (D-136). Its stop stays the first ladder's, also after a crash
    (the origin is read back from the fill that bought it)."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await switched_on(world, sol_grid_config(risk=STOP_300))
    runner = world.runner(grid_id)
    await hold_rung_2(world, grid_id, size="0.020")
    assert runner.open_qty() == D("0.020")
    await save_settings(world, grid_id, sol_grid_config(range=ABOVE, risk=STOP_300))
    await world.advance(10)
    (lot,) = runner.lots
    assert (lot.ladder_epoch, lot.rung_index) == (1, 0)  # re-tagged onto the new ladder
    assert_stop_untouched(world, grid_id, held=D("0.020"), stop=EPOCH_0_STOP)
    crash_at = world.now
    await crash_world(world)

    world = await build_world(db, create=False, start=crash_at + timedelta(seconds=2))
    try:
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await world.advance(5)
        async with world.sessionmaker() as session:
            rows = (
                await session.scalars(select(GridLotRow).where(GridLotRow.grid_id == grid_id))
            ).all()
        assert [(r.ladder_epoch, r.rung_index) for r in rows] == [(1, 0)]
        assert_stop_untouched(world, grid_id, held=D("0.020"), stop=EPOCH_0_STOP)  # OBSERVE
        world.arm()
        await world.advance(10)
        assert runner.mode == RunnerMode.ACTIVE
        assert_stop_untouched(world, grid_id, held=D("0.020"), stop=EPOCH_0_STOP)
    finally:
        await world.close()


async def test_the_supervisor_stop_check_reports_a_stop_that_would_fire(tmp_path: Path) -> None:
    """``GridSupervisor.stop_check`` (for the API's save and switch-on answers): would the
    settings put the stop at or above the price now, while the grid holds inventory?"""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config())  # no stop loss
        await hold_rung_2(world, grid_id)
        # The price falls to 94 with no print (nothing fills, nothing is sold: no stop).
        await world.feed(world.book(bids=[("94.000", "50")], asks=[("94.010", "50")]))
        await world.advance(2)
        record = await get_grid(world.sessionmaker, grid_id)
        supervisor = world.supervisor

        def with_config(config: GridConfig) -> Any:
            return dataclasses.replace(record, config=config, revision=record.revision + 1)

        # A 100 bps stop on the ladder the lot was bought on: 96 x 0.99 = 95.04 >= 94.005.
        message = supervisor.stop_check(grid_id, with_config(sol_grid_config(risk=STOP_100)))
        assert message == (
            f"Grid {grid_id}: with these settings the stop loss would be 95.04, at or above "
            "the price 94.005: it would fire at once and sell the 1 SOL the grid holds."
        )
        # 1000 bps: 86.4, below the price.
        wide = sol_grid_config(risk={"stop_loss_bps": "1000"})
        assert supervisor.stop_check(grid_id, with_config(wide)) is None
        # A new ladder above the price does not count (no exposure of its own yet).
        above = sol_grid_config(range=ABOVE, risk={"stop_loss_bps": "1000"})
        assert supervisor.stop_check(grid_id, with_config(above)) is None
    finally:
        await world.close()


async def test_the_stop_check_of_a_switched_off_grid_reads_the_price_now(tmp_path: Path) -> None:
    """Regression (round-2 review): a switched-off runner does not tick, so its last price is
    from before it was switched off. Switching it on with a stop saved meanwhile must be checked
    against the market NOW, or a stop that fires at once is missed."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config())  # no stop loss
        await hold_rung_2(world, grid_id)
        await world.disable(grid_id)
        await world.advance(2)
        runner = world.runner(grid_id)
        assert runner.mode == RunnerMode.STOPPED
        stale = runner._ref
        assert stale is not None and stale > D("99")
        # The market falls to 94 while the grid is off: the stopped runner never sees it.
        await world.feed(world.book(bids=[("94.000", "50")], asks=[("94.010", "50")]))
        await world.advance(2)
        assert runner._ref == stale
        record = await get_grid(world.sessionmaker, grid_id)
        stop_100 = dataclasses.replace(
            record, config=sol_grid_config(risk=STOP_100), revision=record.revision + 1
        )
        message = world.supervisor.stop_check(grid_id, stop_100)
        assert message is not None and "at or above the price 94.005" in message
    finally:
        await world.close()


async def test_the_stop_check_fails_closed_without_a_price_or_on_an_error(
    tmp_path: Path,
) -> None:
    """While the grid holds something, "could not tell" is never "would not fire": no live
    price raises ``StopPriceUnknown``, and an error in the check propagates (the API turns both
    into a question for the operator)."""
    from app.strategies.grid.stoploss import StopPriceUnknown

    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config())
        await hold_rung_2(world, grid_id)
        runner = world.runner(grid_id)
        record = await get_grid(world.sessionmaker, grid_id)
        stop_100 = dataclasses.replace(
            record, config=sol_grid_config(risk=STOP_100), revision=record.revision + 1
        )
        no_stop = dataclasses.replace(record, revision=record.revision + 1)
        runner._live_book = lambda: None  # type: ignore[method-assign]
        runner._live_ticker = lambda: None  # type: ignore[method-assign]
        with pytest.raises(StopPriceUnknown):
            world.supervisor.stop_check(grid_id, stop_100)
        # No stop loss in the settings: nothing can fire, with or without a price.
        assert world.supervisor.stop_check(grid_id, no_stop) is None

        def broken(_record: Any) -> Any:
            raise RuntimeError("boom")

        runner.stop_preview = broken  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            world.supervisor.stop_check(grid_id, stop_100)
    finally:
        await world.close()


# --------------------------------------------------------------------------- 2. failed reloads


async def test_a_grid_in_error_stays_in_error_through_market_rule_changes(
    tmp_path: Path,
) -> None:
    """ERROR from the arm check (the maker fee rose to 30 bps: a 50 bps take-profit no longer
    covers both sides, D-095); then the venue changes min_notional (the reload fails on the
    same fee issue), then changes it back. The grid stays in ERROR with its message, and never
    places a bid."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(), arm=False)
        runner = world.runner(grid_id)
        world.fees.maker_fee = lambda venue, market_type: D("0.003")  # type: ignore[method-assign]
        result = world.arm()[grid_id]
        assert not result.ok
        assert runner.mode == RunnerMode.ERROR
        first_error = runner.rt.error
        assert first_error is not None and "take-profit" in first_error
        modes = record_modes(runner)
        original = world.spec()
        set_rules(world, min_notional="11")
        await world.advance(30)
        assert runner.mode == RunnerMode.ERROR
        assert runner.rt.error is not None and runner.rt.error.startswith(first_error)
        set_rules(world, original)
        await world.advance(30)
        assert runner.mode == RunnerMode.ERROR
        assert runner.rt.error is not None and runner.rt.error.startswith(first_error)
        assert RunnerMode.ACTIVE not in {new for _old, new in modes}
        assert bid_orders(world, grid_id) == []
        async with world.sessionmaker() as session:
            stored = await session.get(GridRuntimeRow, grid_id)
            assert stored is not None and stored.error == runner.rt.error
    finally:
        await world.close()


async def test_a_save_without_market_rules_keeps_a_collateral_error(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(), arm=False)
        runner = world.runner(grid_id)
        accounts = world.supervisor.accounts
        real_available = accounts.available
        accounts.available = lambda venue, account, asset: D("10")  # type: ignore[method-assign]
        assert not world.arm()[grid_id].ok
        assert runner.mode == RunnerMode.ERROR
        assert runner.rt.error is not None and "needs $500.00 of USDC" in runner.rt.error
        modes = record_modes(runner)
        with rules_unavailable(world):
            await save_settings(world, grid_id, sol_grid_config(take_profit_bps="60"))
            await world.advance(5)
        assert runner.mode == RunnerMode.ERROR
        assert "needs $500.00 of USDC" in (runner.rt.error or "")
        assert "Applying the new settings failed" in (runner.rt.error or "")
        await world.advance(30)  # the rules are back: still no unchecked ACTIVE
        assert runner.mode == RunnerMode.ERROR
        assert RunnerMode.ACTIVE not in {new for _old, new in modes}
        assert bid_orders(world, grid_id) == []
        # Switching the grid off and on is the operator's retry: with the money back it trades.
        accounts.available = real_available  # type: ignore[method-assign]
        await world.disable(grid_id)
        await world.advance(5)
        assert (await world.enable(grid_id)).ok
        await world.advance(10)
        assert runner.mode == RunnerMode.ACTIVE
        assert runner.rt.error is None
    finally:
        await world.close()


def _hold_fills_in_transit(world: GridWorld, grid_id: int) -> Callable[[], None]:
    runner = world.runner(grid_id)
    runner.has_unsettled = lambda: True  # type: ignore[method-assign]

    def undo() -> None:
        del runner.has_unsettled

    return undo


def _bids_never_gone(world: GridWorld, grid_id: int) -> Callable[[], None]:
    """The bids' cancels never complete (as if the venue never answered)."""
    runner = world.runner(grid_id)
    runner._bids_gone = lambda reason: False  # type: ignore[method-assign]

    def undo() -> None:
        del runner._bids_gone

    return undo


def _break_the_ladder(monkeypatch: pytest.MonkeyPatch) -> None:
    """``build_ladder`` raises for the new settings only (take_profit_bps 61)."""
    real = runner_module.build_ladder

    def build(config: GridConfig, *args: Any) -> Any:
        if config.take_profit_bps == D("61"):
            raise ArithmeticError("a ladder that cannot be built")
        return real(config, *args)

    monkeypatch.setattr(runner_module, "build_ladder", build)


FAILURES = {
    "bids_stay_live": ("its bids could not be cancelled", sol_grid_config(take_profit_bps="60")),
    "fills_in_transit": ("fills still in transit", sol_grid_config(take_profit_bps="60")),
    "no_market_rules": (
        "The market's rules are not loaded yet.",
        sol_grid_config(take_profit_bps="60"),
    ),
    "build_error": ("the ladder could not be built", sol_grid_config(take_profit_bps="61")),
    "error_issue": ("below the minimum order", sol_grid_config(total_usd="20")),
}


@pytest.mark.parametrize("start", ["active", "observe", "error"])
@pytest.mark.parametrize("failure", sorted(FAILURES))
async def test_every_failed_reload_ends_in_error_never_in_an_unchecked_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, failure: str
) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(), arm=start != "observe")
        runner = world.runner(grid_id)
        before_error: str | None = None
        if start == "error":
            runner._enter_error("An earlier error.")
            await world.advance(2)
            before_error = runner.rt.error
        expected_mode = {"active": RunnerMode.ACTIVE, "observe": RunnerMode.OBSERVE}.get(
            start, RunnerMode.ERROR
        )
        assert runner.mode == expected_mode
        bids_before = len(bid_orders(world, grid_id))
        why, config = FAILURES[failure]
        modes = record_modes(runner)
        undo: Callable[[], None] | None = None
        if failure == "fills_in_transit":
            undo = _hold_fills_in_transit(world, grid_id)
        if failure == "build_error":
            _break_the_ladder(monkeypatch)
        if failure == "bids_stay_live":
            undo = _bids_never_gone(world, grid_id)
        if failure == "no_market_rules":
            with rules_unavailable(world):
                await save_settings(world, grid_id, config, max_s=60)
        else:
            await save_settings(world, grid_id, config, max_s=60)
        await world.advance(35)
        if undo is not None:
            undo()
        await world.advance(5)
        assert runner.mode == RunnerMode.ERROR, modes
        assert RunnerMode.ACTIVE not in {new for old, new in modes if old != RunnerMode.ACTIVE}
        error = runner.rt.error or ""
        assert "Applying the new settings failed" in error
        assert why in error
        if before_error is not None:
            assert error.startswith(before_error)  # the first error is kept, one note added
        assert runner.rt.config_revision == 1  # nothing of the new settings applied
        assert runner.rt.ladder_epoch == 0
        # No bid placed after the failure; the bids it had were cancelled.
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        if start != "active":
            assert len(bid_orders(world, grid_id)) == bids_before
    finally:
        await world.close()


async def test_an_arm_that_needs_a_reload_which_fails_ends_in_error(tmp_path: Path) -> None:
    """The settings were saved but the engine stopped before the reload committed: at the next
    boot the grid's revision is ahead of the one it ran. Arming reloads first; that reload
    fails (rungs below the venue's minimum order value): ERROR, never an unchecked ACTIVE."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await switched_on(world, sol_grid_config(), arm=False)
    record = await get_grid(world.sessionmaker, grid_id)
    await update_grid(
        world.sessionmaker, grid_id, record.revision, sol_grid_config(total_usd="20"), world.now
    )
    crash_at = world.now
    await crash_world(world)

    world = await build_world(db, create=False, start=crash_at + timedelta(seconds=2))
    try:
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        await world.advance(1)
        runner = world.runner(grid_id)
        assert runner.mode == RunnerMode.OBSERVE
        modes = record_modes(runner)
        world.arm()
        await world.advance(10)
        assert runner.mode == RunnerMode.ERROR
        assert RunnerMode.ACTIVE not in {new for _old, new in modes}
        assert "below the minimum order" in (runner.rt.error or "")
        assert bid_orders(world, grid_id) == []
    finally:
        await world.close()


# --------------------------------------------------------------------------- 3. no reload loop


@pytest.mark.parametrize("armed", [True, False])
async def test_a_market_rule_change_that_does_not_fit_reloads_once(
    tmp_path: Path, armed: bool
) -> None:
    """The venue raises min_notional to $150: the $100 rungs no longer fit. One reload, one
    ERROR with one alert, the bids cancelled; no retry while the rules stay as they are."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(), arm=armed)
        runner = world.runner(grid_id)
        if armed:
            assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
        modes = record_modes(runner)
        alerts_before = len(world.alerts.alerts)
        set_rules(world, min_notional="150")
        await world.advance(60)
        start = RunnerMode.ACTIVE if armed else RunnerMode.OBSERVE
        assert modes == [
            (start, RunnerMode.REBALANCING),
            (RunnerMode.REBALANCING, RunnerMode.ERROR),
        ]
        assert runner.rt.error == (
            "SOL-PERP's market rules changed and the saved settings no longer fit: Rung 1 at "
            "96 would be a $99.93 order, below the minimum order value of $150 on SOL-PERP."
        )
        new_alerts = world.alerts.alerts[alerts_before:]
        assert [a.kind for a in new_alerts] == ["grid_error"]
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        async with world.sessionmaker() as session:
            messages = (await session.scalars(select(EventLogRow.message))).all()
        assert messages.count(f"Grid {grid_id}: SOL-PERP's market rules changed") == 1
        # The operator switches it off and on: the arm check refuses with the same issue (the
        # grid stays off), until the venue's rules fit again.
        await world.disable(grid_id)
        await world.advance(5)
        refused = await world.enable(grid_id)
        assert not refused.ok
        assert {issue.code for issue in refused.issues} == {"rung_below_min_notional"}
        assert runner.mode == RunnerMode.STOPPED
        set_rules(world, GRID_SOL)
        await world.advance(2)
        assert (await world.enable(grid_id)).ok
        await world.advance(5)
        assert runner.mode == (RunnerMode.ACTIVE if armed else RunnerMode.OBSERVE)
        assert runner.rt.error is None
        assert [a.kind for a in world.alerts.alerts[alerts_before:]].count("grid_error") == 1
    finally:
        await world.close()


async def test_a_rule_change_while_the_runner_is_busy_plans_no_bid_from_the_old_rules(
    tmp_path: Path,
) -> None:
    """While the reload cannot start (the runner's lock is held), no bid is planned from the
    ladder of rules the venue no longer has."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config())
        runner = world.runner(grid_id)
        assert len(world.live_by_purpose(grid_id, OrderPurpose.BID)) == 3
        lock = runner.run_in_lock()
        await lock.acquire()
        try:
            set_rules(world, min_size="0.060")
            await world.advance(1)
            assert runner.mode == RunnerMode.ACTIVE  # the reload waits for the lock
            # The bids go (as a venue might cancel them); none is planned again from the
            # ladder of the old rules while the reload cannot start.
            for order in world.live_by_purpose(grid_id, OrderPurpose.BID):
                runner._cancel(order, runner_module.CancelReason.DROP)
            await world.advance(1)
            placed = len(bid_orders(world, grid_id))
            await world.advance(10)
            assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
            assert len(bid_orders(world, grid_id)) == placed
        finally:
            lock.release()
        await world.advance(10)
        assert runner.mode == RunnerMode.ACTIVE  # the reload ran once the lock was free
        assert runner.rt.ladder_epoch == 1
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert len(bids) == 3 and {o.owner.ladder_epoch for o in bids} == {1}
    finally:
        await world.close()


async def test_a_rules_reload_that_succeeds_in_error_stays_in_error(tmp_path: Path) -> None:
    """ERROR from the arm check (not enough paper collateral); the venue changes a rule and the
    reload with the same settings succeeds. Only the operator takes a grid out of ERROR: it
    stays in ERROR with its message, and places nothing."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config(), arm=False)
        runner = world.runner(grid_id)
        world.supervisor.accounts.available = (  # type: ignore[method-assign]
            lambda venue, account, asset: D("10")
        )
        assert not world.arm()[grid_id].ok
        error = runner.rt.error
        assert error is not None and "needs $500.00 of USDC" in error
        modes = record_modes(runner)
        set_rules(world, min_size="0.060")
        await world.advance(10)
        assert runner.rt.ladder_epoch == 1  # reloaded with the venue's new rules
        assert modes == [
            (RunnerMode.ERROR, RunnerMode.REBALANCING),
            (RunnerMode.REBALANCING, RunnerMode.ERROR),
        ]
        assert runner.rt.error == error
        assert bid_orders(world, grid_id) == []
        async with world.sessionmaker() as session:
            stored = await session.get(GridRuntimeRow, grid_id)
            assert stored is not None and stored.error == error
    finally:
        await world.close()


# --------------------------------------------------------------------------- 4. after a restart
#
# Phase 4 review, round 2: after a restart the current ladder was rebuilt from the NEWEST saved
# settings, not the ones it was built with. A grid saved while switched off (or a crash between
# a save and its reload) then had its stop jump to the new settings' lowest rung (it fired and
# sold at market), its held rung priced from another rung (or with no spec at all: never a
# take-profit), and market rules changed while the engine was down never started a reload.
# Each replay below must give the same result as the run without a restart.

LIVE_EXIT = (D("100.419"), D("1.000"))  # rung 2's take-profit on the first ladder


async def restart(world: GridWorld, db: Path, **kwargs: Any) -> GridWorld:
    crash_at = world.now
    await crash_world(world)
    return await build_world(db, create=False, start=crash_at + timedelta(seconds=2), **kwargs)


def exits_of(world: GridWorld, grid_id: int) -> list[tuple[Any, ...]]:
    return [
        (o.owner.ladder_epoch, o.owner.rung_index, o.price, o.size)
        for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        if not o.cancel_wanted
    ]


@pytest.mark.parametrize("stop", [STOP_300, {"stop_loss_bps": None}])
async def test_settings_saved_while_off_then_a_restart_keep_the_stop_and_the_exit(
    tmp_path: Path, stop: dict[str, Any]
) -> None:
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await switched_on(world, sol_grid_config(risk=stop))
    await hold_rung_2(world, grid_id)
    assert [
        (o.price, o.size) for o in world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
    ] == [LIVE_EXIT]
    await world.disable(grid_id)
    await world.advance(5)
    await save_settings(world, grid_id, sol_grid_config(range=ABOVE, risk=stop))
    assert world.supervisor.stop_check(grid_id) is None
    world = await restart(world, db)
    try:
        runner = world.runner(grid_id)
        assert not runner.ladder_known()  # revision 1 ran; revision 2 is saved
        world.arm()
        await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await world.advance(2)
        assert world.supervisor.stop_check(grid_id) is None
        # Held rung 2 keeps the spec it bought with (not the saved ladder's rung 2).
        spec = runner.rung_spec((0, 2))
        assert spec is not None and (spec.price, spec.tp_price) == (D("99.919"), D("100.419"))
        # The views show the ladder that traded (its stored range), not the saved one.
        detail = world.supervisor.detail(grid_id)
        assert [(r.index, r.held) for r in detail.rungs] == [(2, D("1"))]
        assert (detail.summary.range_min, detail.summary.range_max) == (D("96"), D("104"))
        result = await world.enable(grid_id)
        assert result.ok, result
        await world.advance(30)
        expected = EPOCH_0_STOP if stop == STOP_300 else None
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=expected)
        assert (runner.rt.ladder_epoch, runner.rt.config_revision) == (1, 2)
        assert runner.mode == RunnerMode.ACTIVE and runner.ladder_known()
        # The carried-over rung rests its own take-profit, at its own price.
        assert exits_of(world, grid_id) == [(0, 2, *LIVE_EXIT)]
        world.check_invariants()
    finally:
        await world.close()


async def test_fewer_rungs_saved_while_off_then_a_restart_keep_the_held_rungs_exit(
    tmp_path: Path,
) -> None:
    """The saved settings have 2 rungs; the held rung was rung 2 of 5. After the restart it
    still has its spec: it carries over and rests its 1.000 take-profit (it had none)."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await switched_on(world, sol_grid_config())
    await hold_rung_2(world, grid_id)
    await world.disable(grid_id)
    await world.advance(5)
    two = sol_grid_config(ladder={"rungs": 2, "spacing": "auto", "spacing_bps": None})
    await save_settings(world, grid_id, two)
    world = await restart(world, db)
    try:
        runner = world.runner(grid_id)
        world.arm()
        await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await world.advance(2)
        assert (await world.enable(grid_id)).ok
        await world.advance(30)
        assert runner.rt.ladder_epoch == 1 and runner.ladder is not None
        assert len(runner.ladder.rungs) == 2
        assert exits_of(world, grid_id) == [(0, 2, *LIVE_EXIT)]
        assert runner.summary().status.value == "running"
        world.check_invariants()
    finally:
        await world.close()


async def test_a_crash_between_a_save_and_its_reload_never_fires_the_stop(tmp_path: Path) -> None:
    """A switched-on grid: the save's ``update_grid`` committed, the process died before the
    reload committed its epoch. After the restart (DISARMED, then armed) the stop stays the
    ladder the lot was bought on, and the exit keeps resting."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await switched_on(world, sol_grid_config(risk=STOP_300))
    await hold_rung_2(world, grid_id)
    (exit_before,) = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
    record = await get_grid(world.sessionmaker, grid_id)
    new = await update_grid(
        world.sessionmaker,
        grid_id,
        record.revision,
        sol_grid_config(range=ABOVE, risk=STOP_300),
        world.now,
    )
    assert world.supervisor.stop_check(grid_id, new) is None  # what the API asked
    world = await restart(world, db)
    try:
        runner = world.runner(grid_id)
        assert runner.mode == RunnerMode.OBSERVE
        await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await world.advance(5)
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
        assert runner.mode == RunnerMode.OBSERVE
        world.arm()
        await world.advance(30)
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
        assert (runner.rt.ladder_epoch, runner.rt.config_revision) == (1, 2)
        assert runner.mode == RunnerMode.ACTIVE
        exits = world.live_by_purpose(grid_id, OrderPurpose.TAKE_PROFIT)
        assert [o.row_id for o in exits] == [exit_before.row_id]  # the same order rests on
    finally:
        await world.close()


async def test_a_failed_reload_then_a_restart_never_fires_the_stop(tmp_path: Path) -> None:
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await switched_on(world, sol_grid_config(risk=STOP_300))
    runner = world.runner(grid_id)
    await hold_rung_2(world, grid_id)
    with rules_unavailable(world):
        await save_settings(world, grid_id, sol_grid_config(range=ABOVE, risk=STOP_300))
        await world.advance(5)
    assert runner.mode == RunnerMode.ERROR
    assert (runner.rt.config_revision, runner.rt.ladder_epoch) == (1, 0)
    world = await restart(world, db)
    try:
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await world.advance(5)
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
        world.arm()
        await world.advance(30)
        assert_stop_untouched(world, grid_id, held=D("1.000"), stop=EPOCH_0_STOP)
        assert (runner.rt.ladder_epoch, runner.rt.config_revision) == (1, 2)
        assert exits_of(world, grid_id) == [(0, 2, *LIVE_EXIT)]
    finally:
        await world.close()


async def test_market_rules_changed_while_down_reload_the_ladder(tmp_path: Path) -> None:
    """The venue moved SOL-PERP from a 0.001 tick and lot to 0.01 while the engine was down.
    The ladder rebuilt at boot no longer matches the bids it left resting: no bid is planned
    from it, and a market-rules reload runs (a new epoch), whose bids follow the new rules."""
    db = tmp_path / "engine.db"
    world = await build_world(db)
    grid_id = await switched_on(world, sol_grid_config())
    before = sorted((o.price, o.size) for o in world.live_by_purpose(grid_id, OrderPurpose.BID))
    assert before == [
        (D("96.000"), D("1.041")),
        (D("97.940"), D("1.021")),
        (D("99.919"), D("1.000")),
    ]
    new_rules = dataclasses.replace(GRID_SOL, tick="0.01", lot="0.01")
    world = await restart(world, db, specs=[new_rules])
    try:
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
        await world.advance(2)
        # As without a restart (§9.4 step 2 runs in OBSERVE too): the rules reload ran, while
        # DISARMED, and nothing was placed from the stale ladder.
        assert runner.rt.ladder_epoch == 1 and runner.mode == RunnerMode.OBSERVE
        assert world.live_by_purpose(grid_id, OrderPurpose.BID) == []
        world.arm()
        await world.advance(30)
        assert runner.rt.ladder_epoch == 1
        assert runner.mode == RunnerMode.ACTIVE
        ladder = runner.ladder
        assert ladder is not None
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert bids and {o.owner.ladder_epoch for o in bids} == {1}
        for order in bids:
            rung = ladder.rungs[order.owner.rung_index or 0]
            assert (order.price, order.size) == (rung.price, rung.size)
            assert order.price is not None and order.price == order.price.quantize(D("0.01"))
        old = [o for o in bid_orders(world, grid_id) if o.owner.ladder_epoch == 0]
        assert old and all(o.terminal for o in old)
        assert {o.cancel_reason.value for o in old if o.cancel_reason is not None} == {"reload"}
    finally:
        await world.close()


# --------------------------------------------------------------------------- 5. held prices


async def test_a_take_profit_edit_never_bids_again_at_a_held_price(tmp_path: Path) -> None:
    """Phase 4 review, round 2: the reload carries the held rung over with its exit, and the new
    ladder's rung at exactly that price bid again: two rungs' worth bought at one level."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config())
        runner = world.runner(grid_id)
        await hold_rung_2(world, grid_id)
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        await world.advance(2)
        await save_settings(world, grid_id, sol_grid_config(take_profit_bps="60"))
        await world.advance(10)
        assert runner.rt.ladder_epoch == 1
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert sorted(o.price for o in bids) == [D("96.000"), D("97.940")]  # not 99.919
        assert exits_of(world, grid_id) == [(0, 2, *LIVE_EXIT)]
        # The price dips through 99.919 again: still one rung's worth held there.
        await world.feed(world.book(bids=[("99.900", "50")], asks=[("99.930", "50")]))
        await world.feed(world.trade("h2", price="99.900", size="5", side=Side.SELL))
        await world.advance(2)
        assert runner.open_qty() == D("1.000")
        # Its exit sells: the carry-over is gone, and the new ladder's rung bids there again.
        await world.feed(world.book(bids=[("100.410", "50")], asks=[("100.430", "50")]))
        await world.feed(world.trade("u1", price="100.430", size="5", side=Side.BUY))
        await world.advance(2)
        assert runner.rt.cycles == 1 and runner.open_qty() == 0
        await world.feed(world.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
        await world.advance(2)
        prices = {
            (o.owner.ladder_epoch, o.price)
            for o in world.live_by_purpose(grid_id, OrderPurpose.BID)
        }
        assert (1, D("99.919")) in prices
        world.check_invariants()
    finally:
        await world.close()


async def test_adding_a_far_bin_never_bids_again_at_a_held_bin(tmp_path: Path) -> None:
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, bin_config(-8, 2))
        runner = world.runner(grid_id)
        await world.feed(world.book(bids=[("99.490", "50")], asks=[("99.510", "50")]))
        await world.feed(world.trade("h1", price="99.490", size="5", side=Side.SELL))
        await world.advance(2)
        await world.feed(world.book(bids=[("99.590", "50")], asks=[("99.610", "50")]))
        await world.advance(2)
        held = runner.open_qty()
        assert held > 0
        await save_settings(world, grid_id, bin_config(-9, 2))  # one bin more, at the bottom
        await world.advance(10)
        assert runner.rt.ladder_epoch == 1
        bids = world.live_by_purpose(grid_id, OrderPurpose.BID)
        assert bids and not [o for o in bids if o.price == D("99.502")]
        assert runner.open_qty() == held
        world.check_invariants()
    finally:
        await world.close()


# --------------------------------------------------------------------------- 6. saves never lost


@pytest.mark.parametrize("through", ["guard", "direct"])
async def test_a_save_during_a_market_rules_reload_is_applied(tmp_path: Path, through: str) -> None:
    """Phase 4 review, round 2: a save that landed after a market-rules reload had switched to
    REBALANCING but before its task took the runner's lock was parked as pending, then the
    rules reload cleared it: the editor showed the new settings, the grid traded the old ones.
    ``guard``: the API's path (``reload_guard`` now waits for that task). ``direct``: the
    runner's own rule (a newer pending save survives the reload and is applied after it)."""
    world = await build_world(tmp_path / "engine.db")
    try:
        grid_id = await switched_on(world, sol_grid_config())
        await world.advance(1)
        runner = world.runner(grid_id)
        record = await get_grid(world.sessionmaker, grid_id)
        saved = await update_grid(
            world.sessionmaker,
            grid_id,
            record.revision,
            sol_grid_config(take_profit_bps="80"),
            world.now,
        )
        set_rules(world, min_notional="11")
        runner._run_tick()  # the tick sees the new rules: REBALANCING, the reload task spawned
        assert runner.mode == RunnerMode.REBALANCING
        if through == "guard":
            # The guard waits for the spawned reload like for a move: it is the runner's
            # "move task" until it is done (it used to be invisible to the guard, so a save
            # could take the runner's lock before that task did).
            assert runner.move_task() is not None

            async def save() -> None:
                async with world.supervisor.reload_guard(grid_id):
                    await world.supervisor.reload(grid_id, saved)

            await world.wait(asyncio.get_running_loop().create_task(save()))
        else:
            await runner.reload_locked(saved)  # the lock is free: parked as pending
            assert runner.pending_record is not None
        await world.advance(30)
        assert runner.record.revision == saved.revision
        assert runner.rt.config_revision == saved.revision
        assert runner.record.config.take_profit_bps == D("80")
        assert runner.pending_record is None
        assert runner.mode == RunnerMode.ACTIVE
    finally:
        await world.close()
