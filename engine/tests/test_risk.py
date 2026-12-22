"""The risk engine (Phase 4 contract §10.4, D-120): the 16 checks in their fixed order, the
reservations, and N concurrent places against each of the limits 12 to 16 through the real
order manager (exactly the allowed number pass)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from control_fakes import FakeMarket, FakeSupervisor, book, facts
from orders_fakes import build_order_manager, intent
from pydantic import SecretStr

from app.core.config import LighterAccountTier, Settings
from app.domain.enums import Side, TimeInForce, TradingMode, VenueId
from app.engine.risk import CHECK_NAMES, RiskEngine
from app.engine.state import EngineState
from app.orders.manager import OrderManagerConfig, OrderRefused
from app.orders.types import OrderOwner, OrderPurpose, PlaceIntent, Priority

D = Decimal
LIGHTER = VenueId.LIGHTER
QUIET = OrderManagerConfig(reconcile_interval_s=100_000)


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def armed(mode: TradingMode = TradingMode.PAPER) -> EngineState:
    from orders_fakes import T0

    state = EngineState.create(mode, T0)
    state.set_lease(True)
    state.complete_arm(state.begin_arm("ARM"), T0)
    return state


@dataclass
class Rec:
    """A live order record as the risk engine reads it."""

    owner: OrderOwner
    venue: VenueId = LIGHTER
    account: str = "main"
    symbol: str = "SOL-PERP"
    price: Decimal | None = field(default_factory=lambda: D("100.00"))
    size: Decimal = field(default_factory=lambda: D("0.200"))
    filled_size: Decimal = field(default_factory=lambda: D("0"))

    @property
    def remaining(self) -> Decimal:
        return self.size - self.filled_size


class FakeOrders:
    def __init__(self) -> None:
        self.adapters: dict[Any, Any] = {(LIGHTER, "main"): object()}
        self.records: list[Rec] = []
        self.foreign: dict[tuple[VenueId, str, str | None], int] = {}

    def trading_adapters(self) -> dict[Any, Any]:
        return self.adapters

    def open_orders(self) -> list[Any]:
        return list(self.records)

    def foreign_open_count(self, venue: VenueId, account: str, symbol: str | None = None) -> int:
        if symbol is None:
            return sum(n for (v, a, _s), n in self.foreign.items() if (v, a) == (venue, account))
        return self.foreign.get((venue, account, symbol), 0)


@dataclass
class Rig:
    risk: RiskEngine
    state: EngineState
    om: FakeOrders
    supervisor: FakeSupervisor
    market: FakeMarket
    lease: list[bool]


def rig(**setting_overrides: Any) -> Rig:
    state = armed(setting_overrides.pop("mode", TradingMode.PAPER))
    positions_value = setting_overrides.pop("positions_value", None)
    market = FakeMarket()
    market.books[(LIGHTER, "SOL-PERP")] = book()
    lease = [True]
    risk = RiskEngine(
        settings=settings(**setting_overrides),
        state=state,
        market=market,
        lease_held=lambda: lease[0],
        positions_value=positions_value,
    )
    om = FakeOrders()
    supervisor = FakeSupervisor()
    supervisor.default_facts = facts()
    risk.bind(om, supervisor)  # type: ignore[arg-type]
    return Rig(risk, state, om, supervisor, market, lease)


def bid(**kwargs: Any) -> PlaceIntent:
    return intent(**kwargs)


def take_profit(price: str = "101.00", size: str = "0.200", rung: int = 0) -> PlaceIntent:
    return PlaceIntent(
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side=Side.SELL,
        price=D(price),
        size=D(size),
        time_in_force=TimeInForce.POST_ONLY,
        post_only=True,
        reduce_only=True,
        owner=OrderOwner(1, OrderPurpose.TAKE_PROFIT, 0, rung),
        priority=Priority.EXIT,
    )


def stop_exit(price: str, size: str) -> PlaceIntent:
    return PlaceIntent(
        venue=LIGHTER,
        account="main",
        symbol="SOL-PERP",
        side=Side.SELL,
        price=D(price),
        size=D(size),
        time_in_force=TimeInForce.IOC,
        post_only=False,
        reduce_only=True,
        owner=OrderOwner(1, OrderPurpose.STOP_EXIT, None, None),
        priority=Priority.URGENT,
    )


def reason(r: Rig, i: PlaceIntent) -> str | None:
    verdict = r.risk.check_place(i)
    return None if verdict.ok else verdict.reasons[0]


# --------------------------------------------------------------------------- the checks in order


def test_a_good_bid_passes() -> None:
    assert reason(rig(), bid()) is None


def test_check_1_disarmed() -> None:
    r = rig()
    r.state.begin_disarm("x")
    assert reason(r, bid()) == "Engine is DISARMED."
    assert r.risk.refusals["armed"] == 1


def test_check_1_comes_before_the_kill_and_check_2_on_its_own() -> None:
    r = rig()
    r.state.begin_kill(r.state.started_at)
    assert reason(r, bid()) == "Engine is DISARMED."  # check 1 fails first
    # Check 2 alone: armed flags left as they are, kill running (an impossible state the
    # risk engine still refuses).
    r2 = rig()
    r2.state.kill_state = r2.state.kill_state.RUNNING
    assert reason(r2, bid()) == "The kill switch is running."


def test_check_3_live_mode() -> None:
    assert reason(rig(mode=TradingMode.LIVE), bid()) == "Live trading arrives in Phase 5."


def test_check_4_the_lease() -> None:
    r = rig()
    r.lease[0] = False
    assert reason(r, bid()) == "This engine does not hold the trading lease."


def test_unbound_risk_engine_refuses() -> None:
    state = armed()
    risk = RiskEngine(
        settings=settings(), state=state, market=FakeMarket(), lease_held=lambda: True
    )
    assert risk.check_place(bid()).reasons == ("The engine is still starting.",)


def test_check_5_a_trading_adapter() -> None:
    r = rig()
    r.om.adapters = {}
    assert reason(r, bid()) == "No paper account for Lighter main."


def test_check_6_a_live_book() -> None:
    r = rig()
    r.market.books.clear()
    assert reason(r, bid()) == "Lighter SOL-PERP has no live order book: nothing new is placed."


def test_check_7_grid_owner_and_gate() -> None:
    r = rig()
    assert reason(r, bid(grid_id=None)) == "Only grid orders exist in this version."
    r.supervisor.gate = lambda owner: "Grid 1 is paused by a reconciliation mismatch (x)."
    assert reason(r, bid()) == "Grid 1 is paused by a reconciliation mismatch (x)."


def test_check_8_shape() -> None:
    r = rig()
    wrong_side = PlaceIntent(**{**bid().__dict__, "side": Side.SELL})
    assert (reason(r, wrong_side) or "").startswith("Order does not match its purpose (")
    not_post_only = PlaceIntent(
        **{**bid().__dict__, "post_only": False, "time_in_force": TimeInForce.GTC}
    )
    assert (reason(r, not_post_only) or "").startswith("Order does not match its purpose")
    other_symbol = bid(symbol="ETH-PERP")
    r.market.books[(LIGHTER, "ETH-PERP")] = book(symbol="ETH-PERP")
    assert "not the grid's" in (reason(r, other_symbol) or "")
    # A take-profit on a perp must be reduce-only.
    tp = PlaceIntent(**{**take_profit().__dict__, "reduce_only": False})
    r.supervisor.default_facts = facts(held="0.200")
    assert (reason(r, tp) or "").startswith("Order does not match its purpose")
    r.supervisor.default_facts = None
    assert reason(r, bid()) == ("Order does not match its purpose (the grid's rung is not known).")


def test_check_9_bid_provenance() -> None:
    r = rig()
    assert "bid price 100.01" in (reason(r, bid(price="100.01")) or "")
    assert "bid size 0.201" in (reason(r, bid(size="0.201")) or "")
    old_epoch = bid(epoch=0)
    r.supervisor.default_facts = facts(epoch=1)
    assert "epoch 0 is not the current epoch 1" in (reason(r, old_epoch) or "")


def test_check_9_a_settling_rung_places_nothing() -> None:
    r = rig()
    r.supervisor.default_facts = facts(settling=True)
    assert "rung 0 has fills still being applied" in (reason(r, bid()) or "")
    r.supervisor.default_facts = facts(settling=True, held="0.200")
    assert "fills still being applied" in (reason(r, take_profit()) or "")


def test_check_9_one_order_per_rung() -> None:
    r = rig()
    r.om.records.append(Rec(owner=OrderOwner(1, OrderPurpose.BID, 0, 0)))
    assert reason(r, bid(rung=0)) == "Rung 0 already has a live order."
    # A reservation counts too: the second of two concurrent bids for one rung is refused.
    r2 = rig()
    assert r2.risk.reserve(bid(rung=0)).ok
    assert r2.risk.reserve(bid(rung=0)).reasons == ("Rung 0 already has a live order.",)


def test_check_9_take_profit_provenance() -> None:
    r = rig()
    r.supervisor.default_facts = facts(held="0.200", tp_price="101.00")
    assert reason(r, take_profit()) is None
    assert "take-profit price 100.99" in (reason(r, take_profit(price="100.99")) or "")
    wrong_size = reason(r, take_profit(size="0.100")) or ""
    assert "take-profit size 0.1, the rung holds 0.2" in wrong_size
    # Re-tagged lots: never below their break-even floor.
    r.supervisor.default_facts = facts(held="0.200", tp_price="101.00", lot_floor="101.40")
    assert "take-profit price 101)" in (reason(r, take_profit()) or "")
    assert reason(r, take_profit(price="101.50")) is None


def test_check_9_stop_exit_provenance() -> None:
    r = rig()
    r.supervisor.default_facts = facts(open_qty="0.400")
    # best bid 99.00: floor = round DOWN(99.00 × 0.997) = 98.70 (tick 0.01)
    assert reason(r, stop_exit("98.70", "0.400")) is None
    assert "too low" in (reason(r, stop_exit("98.69", "0.400")) or "")
    assert "above the grid's open quantity" in (reason(r, stop_exit("98.70", "0.401")) or "")
    r.market.books[(LIGHTER, "SOL-PERP")] = book(bids=())
    assert "no best bid" in (reason(r, stop_exit("98.70", "0.400")) or "")


def test_check_10_post_only_crossing() -> None:
    r = rig()
    # Best ask 101.50; with a 10 bps cushion a bid must be below 101.3985.
    r.supervisor.default_facts = facts(rung_price="101.40", cushion="10")
    assert reason(r, bid(price="101.40")) == (
        "A post-only buy at 101.4 would cross the book (best ask 101.5)."
    )
    r.supervisor.default_facts = facts(rung_price="101.39", cushion="10")
    assert reason(r, bid(price="101.39")) is None
    # A take-profit must be above the best bid (99.00).
    r.supervisor.default_facts = facts(held="0.200", tp_price="99.00")
    assert reason(r, take_profit(price="99.00")) == (
        "A post-only sell at 99 would cross the book (best bid 99)."
    )


def test_check_11_order_notional_but_not_for_stop_exits() -> None:
    assert reason(rig(risk_max_order_notional_usd="20"), bid()) is None  # 100 × 0.2 = 20: ok
    r = rig(risk_max_order_notional_usd="19.99")
    assert reason(r, bid()) == "Order value $20 is above RISK_MAX_ORDER_NOTIONAL_USD ($19.99)."
    r.supervisor.default_facts = facts(open_qty="0.400")
    assert reason(r, stop_exit("98.70", "0.400")) is None  # stop exits are exempt


def test_check_12_grid_order_cap() -> None:
    r = rig()
    r.supervisor.default_facts = facts(rest_cap=2)
    r.om.records = [
        Rec(owner=OrderOwner(1, OrderPurpose.BID, 0, 5)),
        Rec(owner=OrderOwner(1, OrderPurpose.TAKE_PROFIT, 0, 6)),
    ]
    assert reason(r, bid()) == "Grid 1 already has 2 open orders (its cap is 2)."
    r.supervisor.default_facts = facts(rest_cap=2, open_qty="0.400")
    assert reason(r, stop_exit("98.70", "0.400")) is None  # exempt


def test_check_13_venue_caps_count_foreign_orders() -> None:
    r = rig()  # Lighter Standard: 30 per market, 250 per account
    r.om.records = [Rec(owner=OrderOwner(2, OrderPurpose.BID, 0, i)) for i in range(20)]
    r.om.foreign[(LIGHTER, "main", "SOL-PERP")] = 10
    assert reason(r, bid()) == (
        "Lighter allows at most 30 open orders on SOL-PERP for this account."
    )
    r.om.foreign.clear()
    r.om.foreign[(LIGHTER, "main", "ETH-PERP")] = 230
    assert reason(r, bid()) == "Lighter allows at most 250 open orders for this account."
    premium = rig(lighter_account_tier=LighterAccountTier.PREMIUM)
    premium.om.records = [Rec(owner=OrderOwner(2, OrderPurpose.BID, 0, i)) for i in range(40)]
    assert reason(premium, bid()) is None


def test_check_14_position_cap() -> None:
    r = rig()
    # 0.2 × 100 = 20 for this bid; the cap is 50.
    r.supervisor.default_facts = facts(position_cap="50", held_cost="20", unsettled_buy_cost="5")
    r.om.records = [Rec(owner=OrderOwner(1, OrderPurpose.BID, 0, 4), filled_size=D("0.150"))]
    # held 20 + unsettled 5 + live remaining 0.05 × 100 = 5 + this 20 = 50: allowed (<=)
    assert reason(r, bid()) is None
    r.supervisor.default_facts = facts(position_cap="49.99", held_cost="20", unsettled_buy_cost="5")
    assert reason(r, bid()) == "Grid 1 would hold more than its position cap ($49.99)."
    # Take-profits are never stopped by the position cap.
    r.supervisor.default_facts = facts(position_cap="0", held="0.200")
    assert reason(r, take_profit()) is None


def test_check_15_engine_open_orders() -> None:
    r = rig(risk_max_open_orders=3)
    r.om.records = [Rec(owner=OrderOwner(2, OrderPurpose.BID, 0, i)) for i in range(3)]
    assert reason(r, bid()) == "The engine already has 3 open orders (RISK_MAX_OPEN_ORDERS)."
    r.supervisor.default_facts = facts(open_qty="0.400")
    assert reason(r, stop_exit("98.70", "0.400")) is None  # exempt


def test_check_16_gross_exposure() -> None:
    r = rig(risk_max_gross_exposure_usd="100")
    r.supervisor.inventory_value = D("60")
    r.om.records = [Rec(owner=OrderOwner(2, OrderPurpose.BID, 0, 1))]  # 20 of bids
    assert reason(r, bid()) is None  # 60 + 20 + 20 = 100
    r.supervisor.inventory_value = D("60.01")
    assert reason(r, bid()) == "Total exposure would exceed RISK_MAX_GROSS_EXPOSURE_USD ($100)."


# Review fix, round 2: check 16 undercounted what was already bought.
GROSS_39 = "Total exposure would exceed RISK_MAX_GROSS_EXPOSURE_USD ($39)."


def test_check_16_counts_bought_but_unapplied_inventory() -> None:
    # 0.2 bought @ 100: the bid filled and closed (not live), its fill is on its way to the
    # grid (unsettled, not inventory yet). 20 bought + this 20 bid = 40 > 39.
    r = rig(risk_max_gross_exposure_usd="39")
    r.supervisor.unsettled_buy_cost = D("20")
    assert reason(r, bid()) == GROSS_39
    r.supervisor.unsettled_buy_cost = D("19")
    assert reason(r, bid()) is None  # 39


def test_check_16_counts_positions_no_grid_owns() -> None:
    # A grid deleted with confirm_inventory left 0.2 @ 100 on the paper account: no grid
    # reports it, the paper account does.
    positions = [D("20")]
    r = rig(risk_max_gross_exposure_usd="39", positions_value=lambda: positions[0])
    assert reason(r, bid()) == GROSS_39
    # The larger of the two views, never their sum: the grids' 20 of inventory IS the 20 the
    # paper account holds.
    r = rig(risk_max_gross_exposure_usd="40", positions_value=lambda: positions[0])
    r.supervisor.inventory_value = D("20")
    assert reason(r, bid()) is None  # max(20, 20) + 20 = 40
    positions[0] = D("20.01")
    assert reason(r, bid()) == "Total exposure would exceed RISK_MAX_GROSS_EXPOSURE_USD ($40)."


def test_check_16_refuses_when_exposure_cannot_be_computed() -> None:
    def unpriced() -> Decimal:
        raise ValueError("SOL-PERP has no price")

    r = rig(risk_max_gross_exposure_usd="1000000", positions_value=unpriced)
    assert reason(r, bid()) == (
        "Total exposure could not be computed (the paper positions: SOL-PERP has no price): "
        "no new bid is placed until it can."
    )
    r = rig(risk_max_gross_exposure_usd="1000000")
    # An exposure that reports inventory but cannot say what is still being applied.
    r.supervisor.exposure = lambda: SimpleNamespace(  # type: ignore[method-assign]
        inventory_value_usd=D("0")
    )
    assert reason(r, bid()) == (
        "Total exposure could not be computed (no unsettled buy cost reported): no new bid is "
        "placed until it can."
    )
    # Exits never need it (check 16 is for bids only).
    r.supervisor.default_facts = facts(held="0.200")
    assert reason(r, take_profit()) is None


def test_paper_positions_value() -> None:
    from app.engine.risk import paper_positions_value

    def position(symbol: str, size: str, mark: str | None, entry: str | None) -> Any:
        return SimpleNamespace(
            symbol=symbol,
            size=D(size),
            mark_price=None if mark is None else D(mark),
            entry_price=None if entry is None else D(entry),
        )

    accounts = [
        SimpleNamespace(
            venue=LIGHTER,
            positions=(
                position("SOL-PERP", "0.2", "100.5", "99"),  # at the mark: 20.1
                position("ETH-PERP", "-0.01", "2000", "2100"),  # gross: |size| = 20
                position("BTC-PERP", "0", None, None),  # closed: nothing, needs no price
            ),
        ),
        SimpleNamespace(
            venue=VenueId.BINANCE,
            positions=(position("SOL/USDC", "1", None, "10"),),  # no mark: the entry, 10
        ),
    ]
    broker = SimpleNamespace(accounts=lambda: accounts)
    assert paper_positions_value(broker)() == D("50.1")
    accounts[1].positions = (position("SOL/USDC", "1", None, None),)
    with pytest.raises(ValueError, match="SOL/USDC has no price"):
        paper_positions_value(broker)()


def test_the_first_failing_check_is_the_only_reason() -> None:
    # Fails check 11 (notional) and check 15 (open orders): only 11 is reported.
    r = rig(risk_max_open_orders=1, risk_max_order_notional_usd="1")
    r.om.records = [Rec(owner=OrderOwner(2, OrderPurpose.BID, 0, 1))]
    verdict = r.risk.check_place(bid())
    assert verdict.reasons == ("Order value $20 is above RISK_MAX_ORDER_NOTIONAL_USD ($1).",)


def test_reservations_count_and_release_is_idempotent() -> None:
    r = rig(risk_max_open_orders=2)
    first = r.risk.reserve(bid(rung=0))
    second = r.risk.reserve(bid(rung=1))
    assert first.ok and second.ok
    assert r.risk.reservations == 2
    assert r.risk.reserve(bid(rung=2)).reasons == (
        "The engine already has 2 open orders (RISK_MAX_OPEN_ORDERS).",
    )
    assert first.reservation_id is not None
    r.risk.release(first.reservation_id)
    r.risk.release(first.reservation_id)
    assert r.risk.reservations == 1
    assert r.risk.reserve(bid(rung=2)).ok


def test_amends_are_refused() -> None:
    verdict = rig().risk.check_amend(object(), D("1"), None)  # type: ignore[arg-type]
    assert verdict.reasons == ("Amends are not used in this version.",)


def test_a_check_that_raises_refuses() -> None:
    r = rig()

    def broken(owner: OrderOwner) -> Any:
        raise RuntimeError("bug")

    r.supervisor.rung_facts = broken  # type: ignore[method-assign]
    assert r.risk.check_place(bid()).reasons == ("The risk checks could not be completed.",)


def test_refusals_are_counted_per_check() -> None:
    r = rig()
    r.market.books.clear()
    r.risk.check_place(bid())
    r.risk.check_place(bid())
    assert r.risk.refusals["live_book"] == 2
    assert set(CHECK_NAMES.values()) >= {"armed", "gross_exposure"}


def test_risk_settings_are_decimal_and_reject_floats() -> None:
    with pytest.raises(Exception):  # noqa: B017 - pydantic's ValidationError
        Settings(_env_file=None, risk_max_order_notional_usd=25000.5)
    assert settings(risk_max_order_notional_usd="12.5").risk_max_order_notional_usd == D("12.5")
    assert isinstance(SecretStr, type)


# --------------------------------------------------------------------------- concurrency


async def _concurrent_places(
    tmp_path: Path,
    n: int,
    *,
    setup: Any,
    expect: int,
) -> None:
    """N places at once through the real order manager, its rate gate making them wait
    between the first check and the reservation: exactly ``expect`` are placed."""
    state = armed()
    market = FakeMarket()
    market.books[(LIGHTER, "SOL-PERP")] = book()
    supervisor = FakeSupervisor()
    supervisor.default_facts = facts(rung_price="100.00", position_cap="1000000")
    overrides: dict[str, Any] = {}
    setup(supervisor, overrides)
    risk = RiskEngine(
        settings=settings(**overrides), state=state, market=market, lease_held=lambda: True
    )
    env = await build_order_manager(tmp_path / "risk.db", risk=risk, config=QUIET)  # type: ignore[arg-type]
    try:
        risk.bind(env.om, supervisor)
        # Each rung its own price so provenance passes: the fake facts answer per rung.
        for rung in range(n):
            supervisor.facts[(1, 0, rung)] = facts(
                rung_price="100.00",
                rest_cap=supervisor.default_facts.rest_cap,
                position_cap=str(supervisor.default_facts.position_cap),
            )
        # Exhaust the engine share so every place waits at the gate (after check 1) and the
        # waits end together: their reservations then race.
        gate = env.om.gate((LIGHTER, "main"))
        for _ in range(30):
            gate._windows[0].log.append((env.scheduler.now().timestamp(), 1, "reads"))  # type: ignore[attr-defined]
            gate._windows[0].used += 1  # type: ignore[attr-defined]
        tasks = [asyncio.create_task(env.om.place(intent(rung=i))) for i in range(n)]
        await env.settle()
        assert all(not t.done() for t in tasks)  # all passed check_place, all waiting
        await env.advance(61)
        for _ in range(100):
            if all(t.done() for t in tasks):
                break
            await env.advance(1)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        placed = [r for r in results if not isinstance(r, BaseException)]
        refused = [r for r in results if isinstance(r, OrderRefused)]
        assert len(placed) == expect, results
        assert len(refused) == n - expect
        assert len(env.adapter.submitted) == expect
        assert risk.reservations == 0
    finally:
        await env.close()


async def test_concurrent_places_respect_the_grid_cap(tmp_path: Path) -> None:
    def setup(supervisor: FakeSupervisor, overrides: dict[str, Any]) -> None:
        supervisor.default_facts = facts(rest_cap=3, position_cap="1000000")

    await _concurrent_places(tmp_path, 6, setup=setup, expect=3)


async def test_concurrent_places_respect_the_venue_cap(tmp_path: Path) -> None:
    def setup(supervisor: FakeSupervisor, overrides: dict[str, Any]) -> None:
        overrides["lighter_account_tier"] = LighterAccountTier.STANDARD

    await _concurrent_places(tmp_path, 34, setup=setup, expect=30)


async def test_concurrent_places_respect_the_position_cap(tmp_path: Path) -> None:
    def setup(supervisor: FakeSupervisor, overrides: dict[str, Any]) -> None:
        supervisor.default_facts = facts(position_cap="60")  # three bids of $20

    await _concurrent_places(tmp_path, 5, setup=setup, expect=3)


async def test_concurrent_places_respect_the_engine_open_orders(tmp_path: Path) -> None:
    def setup(supervisor: FakeSupervisor, overrides: dict[str, Any]) -> None:
        overrides["risk_max_open_orders"] = 4

    await _concurrent_places(tmp_path, 7, setup=setup, expect=4)


async def test_concurrent_places_respect_gross_exposure(tmp_path: Path) -> None:
    def setup(supervisor: FakeSupervisor, overrides: dict[str, Any]) -> None:
        overrides["risk_max_gross_exposure_usd"] = "50"  # two bids of $20

    await _concurrent_places(tmp_path, 5, setup=setup, expect=2)
