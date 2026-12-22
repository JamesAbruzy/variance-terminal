"""The grid runner's pure functions (Phase 4 contract §13 item 1): the bid plan, take-profit
prices, the stop loss, dynamic moves, inventory and PnL, funding, rung phases, the status and
the arm check. Every money expectation is a hand-computed Decimal, never a float."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from grid_helpers import HL_BTC_META, SOL_META, grid_config, meta

from app.core.precision import signed_amount
from app.domain.enums import (
    Liquidity,
    MarketType,
    OrderState,
    Side,
    TimeInForce,
    TradingMode,
    VenueId,
)
from app.domain.models import FundingRate, Ticker, Trade
from app.grid.maths import build_ladder
from app.grid.status import GridStatus
from app.orders.records import FillRecord, ManagedOrder
from app.orders.types import OrderOwner, OrderPurpose
from app.paper.fees import PaperFeeRow
from app.strategies.grid.checks import ArmCheckInputs, arm_check
from app.strategies.grid.dynamic import rebalance_due, recentre
from app.strategies.grid.funding import GridFundingTracker, funding_entry
from app.strategies.grid.inventory import (
    Insufficient,
    Lot,
    apply_buy,
    apply_sell,
    avg_entry,
    held_cost,
    open_lot_fees,
    open_qty,
    unrealised,
)
from app.strategies.grid.planner import (
    ExitSlotView,
    PlanInputs,
    RungView,
    bid_plan,
    exit_slots,
    plan_bids,
    position_cap,
)
from app.strategies.grid.prices import lot_floor, post_only_floor, tp_order_price
from app.strategies.grid.rungs import RungPhase, derive_phase, placeable, unsettled
from app.strategies.grid.status import (
    ALLOWED_TRANSITIONS,
    STOP_PENDING_NOTE,
    RunnerMode,
    StatusInputs,
    derive_status,
)
from app.strategies.grid.stoploss import epoch_stop, grid_stop_price, stop_triggered

D = Decimal
T = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
REF = D("110.2995")  # §7.12: bid 110.299, ask 110.300
ASK = D("110.300")


# --------------------------------------------------------------------------- the bid plan


def reference_ladder(**changes):  # type: ignore[no-untyped-def]
    return build_ladder(grid_config(**changes), SOL_META, 30, D("0"))


def fresh_views(ladder, **overrides):  # type: ignore[no-untyped-def]
    views = {r.index: RungView(r.index, True, False) for r in ladder.rungs}
    views.update(overrides)
    return views


def plan(ladder, *, ask=ASK, ref=REF, views=None, slots=0, held=D("0")):  # type: ignore[no-untyped-def]
    return plan_bids(
        PlanInputs(
            ladder=ladder,
            ask=ask,
            ref=ref,
            rungs=views if views is not None else fresh_views(ladder),
            slots_taken=slots,
            held_cost=held,
        )
    )


def test_a_fresh_plan_is_the_previews_resting_set() -> None:
    ladder = reference_ladder()
    result = plan(ladder)
    assert result.rungs == frozenset({1, 2, 3, 4, 5})  # §7.12's "resting" rows
    assert result.stopped_by is None
    assert result.reasons[0] == "band"  # 104.15 is below 110.2995 x 0.95
    assert result.reasons[6] == "above_price"
    assert bid_plan(PlanInputs(ladder, ASK, REF, fresh_views(ladder), 0, D(0))) == result.rungs


def test_exit_slots_count_toward_the_order_cap_first() -> None:
    ladder = reference_ladder()  # max open orders 8
    result = plan(ladder, slots=6)
    assert result.rungs == frozenset({4, 5})
    assert result.stopped_by == "order_cap"
    assert [result.reasons[i] for i in (3, 2, 1)] == ["order_cap"] * 3


def test_held_inventory_counts_toward_the_position_cap() -> None:
    ladder = reference_ladder()
    # 450 held + 41.631408 (rung 5) = 491.631408 <= 500; + 41.604384 (rung 4) > 500.
    result = plan(ladder, held=D("450"))
    assert result.rungs == frozenset({5})
    assert result.stopped_by == "position_cap" and result.position_capped
    assert [result.reasons[i] for i in (4, 3, 2, 1)] == ["position_cap"] * 4


def test_max_position_is_the_cap_when_set() -> None:
    ladder = reference_ladder(risk={"max_position_usd": "100"})
    assert position_cap(ladder.config) == D("100")
    assert position_cap(grid_config()) == D("500")  # unset: the total size
    # 41.631408 + 41.604384 = 83.235792 <= 100; + 41.572586 > 100.
    assert plan(ladder).rungs == frozenset({4, 5})


def test_a_live_bid_keeps_its_place_above_the_price_and_the_cushion() -> None:
    ladder = reference_ladder()
    views = fresh_views(ladder, **{"6": RungView(6, False, True)})
    views = {int(k): v for k, v in views.items()}
    assert plan(ladder, views=views).rungs == frozenset({1, 2, 3, 4, 5, 6})
    # A print lowered the ask to 110.000: rung 5 (110.136) may not be placed new...
    assert plan(ladder, ask=D("110.000")).rungs == frozenset({1, 2, 3, 4})
    assert plan(ladder, ask=D("110.000")).reasons[5] == "cushion"
    # ...but a live bid there stays.
    live5 = fresh_views(ladder)
    live5[5] = RungView(5, False, True)
    assert plan(ladder, ask=D("110.000"), views=live5).rungs == frozenset({1, 2, 3, 4, 5})


def test_occupied_settling_and_unknown_rungs_are_skipped() -> None:
    ladder = reference_ladder()
    views = fresh_views(ladder)
    views[5] = RungView(5, False, False)  # holds an exit, or is settling
    del views[4]  # not described: fail closed
    result = plan(ladder, views=views)
    assert result.rungs == frozenset({1, 2, 3})
    assert (result.reasons[5], result.reasons[4]) == ("occupied", "unknown")


def test_each_exit_slot_counts_once() -> None:
    """D-139: a rung that needs an exit slot takes ONE, whatever combination applies."""
    at_the_gate = ExitSlotView(  # HOLDING, its take-profit waiting at the rate gate (no row)
        has_live_exit=False,
        exit_action=True,
        holding=True,
        parked_due=False,
        settling_without_order=False,
    )
    pending_row = ExitSlotView(  # its pending record exists, its action still in flight
        has_live_exit=True,
        exit_action=True,
        holding=False,
        parked_due=False,
        settling_without_order=False,
    )
    unparking = ExitSlotView(  # PARKED and due, its unpark in flight
        has_live_exit=False,
        exit_action=True,
        holding=False,
        parked_due=True,
        settling_without_order=False,
    )
    no_longer_due = ExitSlotView(  # an unpark in flight whose rung stopped being due meanwhile
        has_live_exit=False,
        exit_action=True,
        holding=False,
        parked_due=False,
        settling_without_order=False,
    )
    settling = ExitSlotView(False, False, False, False, True)
    idle = ExitSlotView(False, False, False, False, False)
    assert exit_slots(0, [at_the_gate]) == 1
    assert exit_slots(1, [pending_row]) == 1  # the live record is the slot
    assert exit_slots(0, [unparking]) == 1
    # §9.5: no phase term covers it, but its order may land at any moment: still one slot.
    assert exit_slots(0, [no_longer_due]) == 1
    assert exit_slots(0, [settling]) == 1
    assert exit_slots(0, [idle]) == 0
    assert exit_slots(1, [at_the_gate, pending_row, unparking, settling, idle]) == 4
    # With a cap of 3, a take-profit at the gate takes one slot: two bids are planned.
    ladder = reference_ladder(risk={"max_open_orders": 3})
    result = plan(ladder, slots=exit_slots(0, [at_the_gate]))
    assert result.rungs == frozenset({4, 5})


def test_a_partly_filled_live_bid_adds_only_what_it_can_still_buy() -> None:
    """D-139: held_cost already has what the bid bought; the walk adds its remaining notional
    (risk check 14 counts the same). Counting the full rung again stopped the walk early."""
    ladder = reference_ladder(risk={"max_position_usd": "125"})
    # 41.631408 + 41.604384 + 41.572586 = 124.808378 <= 125.
    assert plan(ladder).rungs == frozenset({3, 4, 5})
    rung5 = ladder.rungs[5]
    filled = D("0.100")
    bought = rung5.price * filled
    left = rung5.price * (rung5.size - filled)
    assert bought + left == rung5.notional
    views = fresh_views(ladder)
    views[5] = RungView(5, False, True, bid_remaining_notional=left)
    result = plan(ladder, views=views, held=bought)
    assert result.rungs == frozenset({3, 4, 5})
    # A bid action whose record does not exist yet (None) adds the rung's full notional.
    views[5] = RungView(5, False, True)
    assert plan(ladder, views=views, held=bought).rungs == frozenset({4, 5})


def test_a_partly_filled_bid_under_the_default_cap_with_a_curve_shape() -> None:
    """The default cap is total_usd ($500). Price just under the top rung: every other rung
    rests, and with a Curve shape the unused top rung is thin. A partly filled bid on rung 10
    must not push the plan over the cap (it would if its filled part counted twice)."""
    ladder = reference_ladder(
        capital={"shape": "curve", "weighting": 0, "concentration": 0},
        risk={"max_open_orders": None, "activation_band_bps": None},
    )
    top = ladder.rungs[-1]
    ref, ask = top.price - D("0.010"), top.price - D("0.005")
    fresh = plan(ladder, ref=ref, ask=ask)
    assert fresh.rungs == frozenset(range(11))
    rung10 = ladder.rungs[10]
    filled = rung10.size - D("0.001")  # all but one lot
    bought = rung10.price * filled
    assert bought > top.notional  # counted twice, it would not fit under $500
    views = fresh_views(ladder)
    views[10] = RungView(10, False, True, bid_remaining_notional=rung10.price * D("0.001"))
    result = plan(ladder, ref=ref, ask=ask, views=views, held=bought)
    assert result.rungs == frozenset(range(11))
    assert not result.position_capped
    views[10] = RungView(10, False, True)
    doubled = plan(ladder, ref=ref, ask=ask, views=views, held=bought)
    assert doubled.position_capped and 0 not in doubled.rungs


def test_outside_the_range_or_a_stopped_ladder_plans_nothing() -> None:
    ladder = reference_ladder()
    result = plan(ladder, ref=D("120"), ask=D("120.01"))
    assert result.rungs == frozenset() and set(result.reasons.values()) == {"out_of_range"}
    stopped = build_ladder(grid_config(symbol="BTC-PERP"), SOL_META, 30, D("0"))
    assert stopped.stopped
    assert plan(stopped).rungs == frozenset()


# --------------------------------------------------------------------------- take-profit prices


def test_the_post_only_floor_is_strictly_above_the_bid() -> None:
    assert post_only_floor(D("100.000"), D("0"), SOL_META) == D("100.001")  # cushion 0
    assert post_only_floor(D("100.000"), D("1"), SOL_META) == D("100.010")  # 100.01
    # Hyperliquid: 5 significant figures: at 83002 the step is 1 (not the 0.1 tick).
    assert post_only_floor(D("83002"), D("1"), HL_BTC_META) == D("83011")  # 83010.3002 up


def lot(price: str, qty: str, *, fee: str = "0", rung: tuple[int, int] = (0, 3), n: int = 1) -> Lot:
    return Lot(
        id=n,
        ladder_epoch=rung[0],
        rung_index=rung[1],
        fill_row_id=n,
        adopted=False,
        qty=D(qty),
        qty_open=D(qty),
        price=D(price),
        fee=D(fee),
        fee_open=D(fee),
        opened_at=T + timedelta(seconds=n),
    )


def test_the_lot_floor_applies_only_to_lots_bought_above_the_rung() -> None:
    assert lot_floor([lot("99.5", "1")], D("100"), D("50"), D("0.0002"), SOL_META) is None
    # cost = 101 x 0.5 + 0.01 = 50.51; be = 50.51 / (0.5 x 0.9998) = 101.0402080416...;
    # x 1.005 = 101.5454090818... -> up to the tick: 101.546.
    above = lot("101", "0.5", fee="0.01")
    assert lot_floor([above], D("100"), D("50"), D("0.0002"), SOL_META) == D("101.546")
    # Every open lot of the rung counts once one is above: cost 101 x 0.5 + 99 x 0.5 + 0.01 =
    # 100.01 over 1.0; 100.01 / 0.9998 = 100.0300060012...; x 1.005 = 100.5301560312... -> 100.531.
    mixed = [above, lot("99", "0.5", n=2)]
    assert lot_floor(mixed, D("100"), D("50"), D("0.0002"), SOL_META) == D("100.531")


def test_the_take_profit_order_price_is_the_highest_of_three() -> None:
    cushion = D("1")
    assert tp_order_price(D("100.419"), None, D("99.900"), cushion, SOL_META) == D("100.419")
    assert tp_order_price(D("100.419"), D("101.546"), D("99.9"), cushion, SOL_META) == D("101.546")
    # The market moved above the take-profit: the floor above the best bid wins.
    assert tp_order_price(D("100.419"), None, D("100.500"), cushion, SOL_META) == D("100.511")
    assert tp_order_price(D("100.419"), None, None, cushion, SOL_META) == D("100.419")


# --------------------------------------------------------------------------- the stop loss


def trade(price: str) -> Trade:
    return Trade(
        venue=VenueId.LIGHTER, symbol="SOL-PERP", price=D(price), size=D("1"), side=Side.SELL, ts=T
    )


def test_the_stop_is_anchored_to_the_highest_ladder_with_inventory() -> None:
    assert epoch_stop(D("100"), D("100")) == D("99.0000")
    # current lowest 95, older ladders with lots at 98 and 96, 10 %: max(85.5, 88.2, 86.4).
    assert grid_stop_price(D("95"), [D("98"), D("96")], D("1000")) == D("88.2")
    assert grid_stop_price(D("95"), [], D("1000")) == D("85.5")
    assert grid_stop_price(None, [], D("1000")) is None
    assert grid_stop_price(D("95"), [D("98")], None) is None


def test_when_the_stop_fires() -> None:
    stop = D("95.04")
    assert stop_triggered(stop, D("95.04"), None, [], has_exposure=True)  # ref at the stop
    assert not stop_triggered(stop, D("95.05"), None, [], has_exposure=True)
    assert not stop_triggered(stop, D("95.00"), None, [], has_exposure=False)
    assert not stop_triggered(None, D("1"), None, [], has_exposure=True)
    # A print at the stop fires only with the best bid within 10 bps above it (95.13504).
    assert stop_triggered(stop, D("95.30"), D("95.13"), [trade("95.04")], has_exposure=True)
    assert not stop_triggered(stop, D("95.30"), D("95.20"), [trade("95.04")], has_exposure=True)
    assert not stop_triggered(stop, D("95.30"), D("95.13"), [trade("95.05")], has_exposure=True)


# --------------------------------------------------------------------------- dynamic grids


def dyn(mode: str = "trailing", **changes: object):  # type: ignore[no-untyped-def]
    values = {
        "mode": mode,
        "trailing_trigger_bps": "50",
        "exit_grace_seconds": 300,
        "schedule_minutes": 240,
        "schedule_min_move_bps": "100",
        "cooldown_seconds": 600,
        "max_rebalances_per_day": 12,
    }
    values.update(changes)
    return grid_config(grid_type="dynamic", dynamic=values).dynamic


def test_recentre_keeps_the_width_in_percent() -> None:
    # sqrt(102 / 98) = 1.02020406...: 100 / s = 98.0196 -> down 98.019; 100 x s -> up 102.021.
    assert recentre(D("100"), D("98"), D("102"), SOL_META) == (D("98.019"), D("102.021"))
    assert recentre(D("97.035"), D("98"), D("102"), SOL_META) == (D("95.113"), D("98.996"))


def due(dynamic, ref: str, **kwargs):  # type: ignore[no-untyped-def]
    values = {
        "outside_since": None,
        "last_schedule_at": None,
        "last_rebalance_at": None,
        "rebalances_today": 0,
    }
    values.update(kwargs)
    return rebalance_due(dynamic, ref=D(ref), lo=D("98"), hi=D("102"), now=T, **values)


def test_trailing_moves_beyond_the_trigger() -> None:
    d = dyn()
    assert not due(d, "102.50").due  # 102 x 1.005 = 102.51
    assert due(d, "102.52").due and due(d, "102.52").reason == "trailing"
    assert due(d, "97.50").due  # below 98 x 0.995 = 97.51
    blocked = due(d, "103", last_rebalance_at=T - timedelta(seconds=599))
    assert (blocked.due, blocked.blocked) == (False, "cooldown")
    assert due(d, "103", last_rebalance_at=T - timedelta(seconds=600)).due
    capped = due(d, "103", rebalances_today=12)
    assert (capped.due, capped.blocked) == (False, "daily_cap")


def test_rebalance_on_exit_waits_for_its_grace() -> None:
    d = dyn("rebalance_on_exit", exit_grace_seconds=60)
    first = due(d, "103")
    assert (first.due, first.outside_since) == (False, T)
    assert not due(d, "103", outside_since=T - timedelta(seconds=59)).due
    assert due(d, "103", outside_since=T - timedelta(seconds=60)).due
    back = due(d, "100", outside_since=T - timedelta(seconds=600))
    assert (back.due, back.outside_since) == (False, None)


def test_schedule_moves_when_the_price_moved_enough() -> None:
    d = dyn("schedule", schedule_minutes=60, schedule_min_move_bps="100")
    assert due(d, "103").last_schedule_at == T  # first sight: the schedule starts now
    early = due(d, "103", last_schedule_at=T - timedelta(minutes=59))
    assert not early.due and early.last_schedule_at == T - timedelta(minutes=59)
    # The centre is sqrt(98 x 102) = 99.9799...: 100.9 is 92 bps away, 101.0 is 102 bps.
    small = due(d, "100.9", last_schedule_at=T - timedelta(minutes=60))
    assert (small.due, small.last_schedule_at) == (False, T)
    assert due(d, "101.0", last_schedule_at=T - timedelta(minutes=60)).due


# --------------------------------------------------------------------------- inventory and PnL


def fill(
    side: Side,
    price: str,
    size: str,
    *,
    fee: str = "0",
    purpose: OrderPurpose = OrderPurpose.BID,
    rung: tuple[int, int] = (0, 3),
    n: int = 1,
) -> FillRecord:
    return FillRecord(
        row_id=n,
        mode=TradingMode.PAPER,
        venue=VenueId.LIGHTER,
        account="main",
        symbol="SOL-PERP",
        fill_id=f"f{n}",
        order_row_id=n,
        client_id=str(n),
        venue_order_id=None,
        side=side,
        price=D(price),
        size=D(size),
        fee=D(fee),
        fee_asset="USDC",
        liquidity=Liquidity.MAKER,
        ts=T + timedelta(seconds=n),
        received_at=T + timedelta(seconds=n),
        owner=OrderOwner(1, purpose, rung[0], rung[1]),
        attributed_at=T,
    )


def test_a_take_profit_sells_its_rungs_lots_first_in_first_out() -> None:
    lots = apply_buy([], fill(Side.BUY, "100", "1", fee="0.03"), new_id=1)
    lots = apply_buy(lots, fill(Side.BUY, "99", "1", fee="0.03", n=2), new_id=2)
    lots = apply_buy(lots, fill(Side.BUY, "98", "2", rung=(0, 2), n=3), new_id=3)
    sell = fill(Side.SELL, "100.5", "1.5", fee="0.045", purpose=OrderPurpose.TAKE_PROFIT, n=4)
    result = apply_sell(lots, sell)
    assert not isinstance(result, Insufficient)
    after, sale = result
    # Lot 1 (100 x 1) whole, then 0.5 of lot 2 (99): cost 149.5; buy fees 0.03 + 0.015.
    assert sale.proceeds == D("150.75")
    assert sale.cost == D("149.5")
    assert sale.buy_fees == D("0.045")
    assert sale.realized == D("150.75") - D("149.5") - D("0.045") - D("0.045")  # 1.16
    assert [(x.id, x.qty_open, x.fee_open) for x in after] == [
        (1, D("0"), D("0")),
        (2, D("0.5"), D("0.015")),
        (3, D("2"), D("0")),  # another rung's lot is never touched
    ]


def test_a_sell_bigger_than_its_lots_is_held_back() -> None:
    lots = apply_buy([], fill(Side.BUY, "100", "1"), new_id=1)
    sell = fill(Side.SELL, "101", "1.5", purpose=OrderPurpose.TAKE_PROFIT, n=2)
    assert apply_sell(lots, sell) == Insufficient(needed=D("1.5"), available=D("1"))


def test_a_stop_exit_sells_every_lot_oldest_first() -> None:
    lots = apply_buy([], fill(Side.BUY, "100", "1", rung=(0, 3)), new_id=1)
    lots = apply_buy(lots, fill(Side.BUY, "98", "1", rung=(1, 2), n=2), new_id=2)
    sell = fill(Side.SELL, "95", "1.5", purpose=OrderPurpose.STOP_EXIT, rung=(1, 0), n=3)
    result = apply_sell(lots, sell)
    assert not isinstance(result, Insufficient)
    after, sale = result
    assert sale.realized == D("142.5") - (D("100") + D("49"))  # -6.5
    assert [x.qty_open for x in after] == [D("0"), D("0.5")]


def test_buy_fees_split_exactly_over_three_sales() -> None:
    lots = apply_buy([], fill(Side.BUY, "100", "0.3", fee="0.01"), new_id=1)
    total = D("0")
    for n in range(3):
        sell = fill(Side.SELL, "101", "0.1", purpose=OrderPurpose.TAKE_PROFIT, n=n + 2)
        result = apply_sell(lots, sell)
        assert not isinstance(result, Insufficient)
        lots, sale = result
        total += sale.buy_fees
    assert total == D("0.01")  # the pieces add up to the fee exactly
    assert lots[0].fee_open == 0


def test_derived_figures() -> None:
    lots = [lot("100", "1", fee="0.02"), lot("98", "0.5", fee="0.01", n=2)]
    assert open_qty(lots) == D("1.5")
    assert held_cost(lots) == D("149")
    assert open_lot_fees(lots) == D("0.03")
    # (101 - 100) x 1 + (101 - 98) x 0.5 - 0.03 = 2.47: net of the buy fees already paid
    assert unrealised(lots, D("101")) == D("2.47")
    # 149 / 1.5 at the grid maths' 50 digits
    assert avg_entry(lots) == D("99.333333333333333333333333333333333333333333333333")
    assert avg_entry([]) is None


# --------------------------------------------------------------------------- funding


def ticker(rate: str, at: datetime, funding_time: datetime, mark: str = "100") -> Ticker:
    return Ticker(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        mark=D(mark),
        funding=FundingRate(
            venue=VenueId.BINANCE,
            symbol="SOL-PERP",
            rate=D(rate),
            interval_hours=8,
            next_funding_time=funding_time,
            ts=at,
            unit_confirmed=True,
        ),
        ts=at,
    )


def test_funding_is_recorded_once_with_a_fresh_rate() -> None:
    tracker = GridFundingTracker(VenueId.BINANCE, "SOL-PERP")
    funding_time = T + timedelta(minutes=10)
    tracker.observe(ticker("0.0001", T, funding_time), T)  # 600 s before: too early
    assert tracker.due(funding_time) == []
    tracker.observe(ticker("0.0001", T, funding_time), funding_time - timedelta(seconds=30))
    assert tracker.due(funding_time - timedelta(seconds=1)) == []
    (seen,) = tracker.due(funding_time)
    assert tracker.due(funding_time + timedelta(seconds=5)) == []  # once
    # Held 3 now; 1 was bought after the funding time: 2 pay. -2 x 100 x 0.0001 = -0.02.
    entry = funding_entry(
        seen,
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        open_qty_now=D("3"),
        applied_fills=[
            (Side.BUY, D("2"), funding_time - timedelta(seconds=60)),
            (Side.BUY, D("1"), funding_time + timedelta(seconds=1)),
        ],
    )
    assert entry is not None
    assert (entry.qty, entry.amount, entry.simulated) == (D("2"), D("-0.02"), True)
    lighter = funding_entry(
        seen, venue=VenueId.LIGHTER, symbol="SOL-PERP", open_qty_now=D("1"), applied_fills=[]
    )
    assert lighter is not None and lighter.simulated is False  # an estimate (D-107)
    assert lighter.amount == signed_amount(-D("1") * D("100") * D("0.0001"))
    assert (
        funding_entry(
            seen, venue=VenueId.BINANCE, symbol="SOL-PERP", open_qty_now=D(0), applied_fills=[]
        )
        is None
    )


# --------------------------------------------------------------------------- rung phases


def order(purpose: OrderPurpose, state: OrderState, filled: str = "0", n: int = 1) -> ManagedOrder:
    return ManagedOrder(
        row_id=n,
        mode=TradingMode.PAPER,
        venue=VenueId.LIGHTER,
        account="main",
        symbol="SOL-PERP",
        client_id=str(n),
        side=Side.BUY if purpose == OrderPurpose.BID else Side.SELL,
        price=D("100"),
        size=D("1"),
        time_in_force=TimeInForce.POST_ONLY,
        post_only=True,
        reduce_only=False,
        owner=OrderOwner(1, purpose, 0, 3),
        state=state,
        filled_size=D(filled),
        avg_fill_price=None,
        venue_order_id=None,
        venue_client_id=None,
        reject_reason=None,
        created_at=T,
        sent_at=T,
        acked_at=None,
        closed_at=None,
        updated_at=T,
        venue_updated_at=None,
        unknown_since=None,
        resolve_absent_after=None,
        cancel_requested_at=None,
        cancel_reason=None,
        cancel_attempts=0,
        last_cancel_at=None,
        amend_unconfirmed=False,
        event_seq=0,
    )


def test_rung_phases_in_their_order() -> None:
    bid = order(OrderPurpose.BID, OrderState.RESTING)
    exit_order = order(OrderPurpose.TAKE_PROFIT, OrderState.RESTING, n=2)
    filled = order(OrderPurpose.BID, OrderState.FILLED, "1", n=3)

    def phase(orders, applied=None, held="0", parked=False, can_place=False):  # type: ignore[no-untyped-def]
        return derive_phase(orders, applied or {}, held=D(held), parked=parked, can_place=can_place)

    assert phase([filled]) == RungPhase.SETTLING  # filled 1, applied 0
    assert phase([filled], {3: D("1")}, held="1", can_place=True) == RungPhase.HOLDING
    assert phase([bid]) == RungPhase.BIDDING
    assert phase([exit_order], held="1") == RungPhase.EXITING
    assert phase([], held="1", parked=True) == RungPhase.PARKED
    assert phase([], held="0.01") == RungPhase.DUST
    assert phase([]) == RungPhase.IDLE
    assert unsettled(filled, D("0.4")) == D("0.6")
    assert unsettled(filled, D("2")) == 0


def test_placeable_needs_the_minimums() -> None:
    m = meta()  # min size 0.050, min notional 10
    assert placeable(D("0.1"), D("100"), m)
    assert not placeable(D("0.049"), D("1000"), m)
    assert not placeable(D("0.09"), D("100"), m)  # $9 < $10
    assert not placeable(D("0"), D("100"), meta(min_size="0", min_notional="0"))


# --------------------------------------------------------------------------- status


def status_of(**changes: object) -> tuple[GridStatus, str | None]:
    values: dict[str, object] = {
        "enabled": True,
        "mode": RunnerMode.ACTIVE,
        "armed": True,
        "error": None,
        "stop_state": "none",
        "blocking_mismatch": None,
        "market_live": True,
        "rate_waiting_s": None,
        "live_orders": 3,
        "disarm_cancelling": False,
        "position_capped": False,
        "in_range": True,
    }
    values.update(changes)
    return derive_status(StatusInputs(**values))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"mode": RunnerMode.ERROR, "stop_state": "hit"}, GridStatus.ERROR),
        ({"stop_state": "exiting", "blocking_mismatch": "fills_missing"}, GridStatus.STOP_LOSS_HIT),
        (
            {"blocking_mismatch": "position_mismatch", "market_live": False},
            GridStatus.RECONCILE_MISMATCH,
        ),
        ({"market_live": False, "rate_waiting_s": 5.0}, GridStatus.VENUE_DOWN),
        ({"rate_waiting_s": 1.5, "position_capped": True}, GridStatus.RATE_LIMITED),
        ({"enabled": False, "mode": RunnerMode.STOPPING}, GridStatus.STOPPING),
        ({"disarm_cancelling": True, "armed": False}, GridStatus.STOPPING),
        ({"position_capped": True, "in_range": False}, GridStatus.MAX_POSITION),
        ({"in_range": False}, GridStatus.OUT_OF_RANGE),
        ({"mode": RunnerMode.REBALANCING, "in_range": False}, GridStatus.REBALANCING),
        ({}, GridStatus.RUNNING),
        ({"armed": False, "mode": RunnerMode.OBSERVE, "live_orders": 0}, GridStatus.DISARMED),
        (
            {"enabled": False, "armed": False, "mode": RunnerMode.STOPPED, "live_orders": 0},
            GridStatus.STOPPED,
        ),
    ],
)
def test_the_status_is_the_first_matching_legend_row(
    changes: dict[str, object], expected: GridStatus
) -> None:
    assert status_of(**changes)[0] == expected


def test_an_error_with_a_pending_stop_exit_says_so() -> None:
    """A stop that fired in ERROR is not hidden behind the error's own sentence."""
    status, reason = status_of(mode=RunnerMode.ERROR, error="Boom.", stop_state="exiting")
    assert status == GridStatus.ERROR
    assert reason == f"Boom. {STOP_PENDING_NOTE}"
    assert status_of(mode=RunnerMode.ERROR, error="Boom.")[1] == "Boom."


def test_error_can_reach_a_stop_exit() -> None:
    """D-114: a stop that fired in ERROR sells (set_mode adds the armed check)."""
    assert RunnerMode.STOP_EXIT in ALLOWED_TRANSITIONS[RunnerMode.ERROR]
    assert RunnerMode.ACTIVE not in ALLOWED_TRANSITIONS[RunnerMode.ERROR]
    assert RunnerMode.OBSERVE not in ALLOWED_TRANSITIONS[RunnerMode.ERROR]


# --------------------------------------------------------------------------- the arm check


def inputs(**changes: object) -> ArmCheckInputs:
    values: dict[str, object] = {
        "grid_id": 3,
        "config": grid_config(),
        "trading_mode": TradingMode.PAPER,
        "lease_held": True,
        "meta": SOL_META,
        "meta_error": None,
        "has_paper_adapter": True,
        "other_enabled": (),
        "venue_order_cap": 30,
        "maker_fee": D("0"),
        "max_order_notional": D("25000"),
        "held_cost": D("0"),
        "available": D("10000"),
    }
    values.update(changes)
    return ArmCheckInputs(**values)  # type: ignore[arg-type]


def test_the_arm_check_passes_a_good_grid() -> None:
    result = arm_check(inputs())
    assert (result.ok, result.reasons, result.issues, result.warnings) == (True, (), (), ())


def test_the_arm_check_collects_every_reason_in_order() -> None:
    result = arm_check(
        inputs(
            trading_mode=TradingMode.LIVE,
            lease_held=False,
            has_paper_adapter=False,
            other_enabled=[(7, grid_config())],
            max_order_notional=D("41"),
            available=D("100"),
        )
    )
    assert not result.ok
    assert result.reasons[0] == "Grids run on paper only in this version (TRADING_MODE=paper)."
    assert result.reasons[1].startswith("This engine does not hold the trading lease")
    assert result.reasons[2] == "No paper account for Lighter main."
    assert result.reasons[3].startswith("Grid 7 already trades SOL-PERP on Lighter")
    assert result.reasons[4] == "Rung 1 is a $41.66 order, above RISK_MAX_ORDER_NOTIONAL_USD ($41)."
    assert result.reasons[-1] == (
        "Grid 3 needs $500.00 of USDC for its bids, but the paper account has $100.00 available."
    )


def test_the_arm_check_counts_the_grids_own_resting_bids_as_its_own() -> None:
    """Phase 4 review: the paper venue reserves every resting bid's notional, the grid's own
    included (they rest across a restart, D-103). Arming again must not refuse the grid for
    the money its own bids hold."""
    # $500 needed; $300 free on the account and $250 held by the grid's own resting bids.
    ok = arm_check(inputs(available=D("300"), own_bids_reserved=D("250")))
    assert ok.ok, ok.reasons
    short = arm_check(inputs(available=D("200"), own_bids_reserved=D("250")))
    assert not short.ok
    assert short.reasons == (
        "Grid 3 needs $500.00 of USDC for its bids, but the paper account has $200.00 "
        "available (plus $250.00 its own resting bids already hold).",
    )
    # What the grid already holds needs no money: $500 - $300 held = $200 <= $200.
    assert arm_check(inputs(available=D("200"), held_cost=D("300"))).ok


def test_the_arm_check_refuses_a_take_profit_below_fees() -> None:
    result = arm_check(inputs(maker_fee=D("0.0005")))  # 5 bps a side, 10 bps take-profit
    assert not result.ok
    assert [issue.code for issue in result.issues] == ["take_profit_below_fees"]
    unknown = arm_check(inputs(maker_fee=None))
    assert not unknown.ok
    assert "maker fee for this account is unknown" in unknown.reasons[0]


def test_the_arm_check_on_spot_counts_the_base_asset() -> None:
    spot = grid_config(
        symbol="LIT/USDC", market_type="spot", range={"min_price": "3", "max_price": "4"}
    )
    other = grid_config(
        symbol="LIT/USDT", market_type="spot", range={"min_price": "3", "max_price": "4"}
    )
    lit = meta(
        symbol="LIT/USDC",
        market_type="spot",
        base="LIT",
        tick_size="0.0001",
        lot_size="0.1",
        min_size="1",
        min_notional="5",
        max_leverage=None,
    )
    result = arm_check(inputs(config=spot, meta=lit, other_enabled=[(9, other)]))
    assert any("Grid 9 already trades LIT spot on Lighter" in r for r in result.reasons)


def test_the_arm_check_warnings() -> None:
    result = arm_check(
        inputs(
            config=grid_config(leverage=3),
            fee_rows=[
                PaperFeeRow(VenueId.LIGHTER, MarketType.PERP, D("0"), D("0"), True, False),
            ],
        )
    )
    assert result.ok
    assert result.warnings == (
        "Paper reserves margin at 1x and never liquidates: the 3x leverage is stored but not "
        "simulated.",
    )
    below = arm_check(
        inputs(
            config=grid_config(venue="lighter"),
            fee_rows=[
                PaperFeeRow(VenueId.LIGHTER, MarketType.PERP, D("-0.0001"), D("0"), True, True),
            ],
        )
    )
    assert below.warnings and "below its base tier" in below.warnings[0]


def test_an_unpark_whose_rung_is_no_longer_due_still_takes_its_slot() -> None:
    """§9.5, D-139: the one case no phase term covers. An unpark waited at the rate gate and
    its rung stopped being due meanwhile: not HOLDING, not PARKED-due, not SETTLING, but its
    place is still in flight, so it still takes one exit slot."""
    in_flight_only = ExitSlotView(
        has_live_exit=False,
        exit_action=True,
        holding=False,
        parked_due=False,
        settling_without_order=False,
    )
    assert exit_slots(0, [in_flight_only]) == 1
    assert exit_slots(2, [in_flight_only]) == 3
