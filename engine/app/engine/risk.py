"""The risk engine: the last check before an order may be sent (contract §10.4, D-120).

The order manager calls it twice per place (§6.4):

1. ``check_place(intent)``: read-only, before waiting for the rate gate;
2. ``reserve(intent)``: the SAME checks again and, when they pass, a reservation, in ONE
   synchronous call (no ``await`` in between). Concurrent places from several runners
   therefore cannot all pass a limit against the same snapshot: the second one already sees
   the first one's reservation. The order manager releases the reservation once the order's
   row is visible (both may count for a moment; never neither).

The 16 checks, in a fixed order; the first failure is the only reason returned:

    1 armed            5 trading adapter    9 provenance         13 venue order caps
    2 no kill running  6 live order book   10 post-only crossing 14 position cap (bids)
    3 PAPER mode       7 grid gate         11 order notional     15 engine open orders
    4 trading lease    8 shape             12 grid order cap     16 gross exposure (bids)

Every count and sum includes the reservations as live orders with their notional. It reads
memory only (no I/O). The grid supervisor provides the facts only it knows: the rung's prices
and sizes, the grid's inventory and caps (``RungFacts``) and the inventory value of every grid
(``GridExposure``); the runner's classes of the same names provide them.

Check 16 (gross exposure, review fix round 2) counts what is already bought from two sides and
takes the larger: the grids' view (their inventory value plus their bought-but-not-yet-applied
buy cost) and the paper accounts' view (every position on every paper account at its mark,
``paper_positions_value``). The accounts' view also covers a position no grid owns any more,
for example one left by a grid deleted with ``confirm_inventory``; the grids' view covers a
position the accounts cannot value yet. Either alone undercounted.

Every refusal is logged (throttled per grid and check) and counted per check for System
Monitoring.
"""

from __future__ import annotations

import itertools
import logging
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from app.core.config import Settings
from app.core.money import computed_notional, round_computed_price_to_tick
from app.domain.enums import MarketType, RoundingMode, Side, TimeInForce, TradingMode, VenueId
from app.domain.models import MarketMeta, OrderBook
from app.engine.state import ArmState, EngineState, KillState
from app.grid.maths import ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS
from app.grid.numeric import BPS, canon, grid_context, snap
from app.orders.limits import venue_order_caps
from app.orders.records import ManagedOrder
from app.orders.types import OrderOwner, OrderPurpose, PlaceIntent, RiskVerdict
from app.paper.matching import best_opposite_estimate
from app.venues.common.logthrottle import ThrottledLog
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "CHECK_NAMES",
    "GridExposure",
    "RiskEngine",
    "RungFacts",
]

# Check number -> short name (System Monitoring's refusal counters).
CHECK_NAMES: Mapping[int, str] = {
    0: "starting",
    1: "armed",
    2: "kill",
    3: "paper_mode",
    4: "lease",
    5: "trading_adapter",
    6: "live_book",
    7: "grid_gate",
    8: "shape",
    9: "provenance",
    10: "post_only_cross",
    11: "order_notional",
    12: "grid_order_cap",
    13: "venue_order_cap",
    14: "position_cap",
    15: "engine_open_orders",
    16: "gross_exposure",
}

MSG_STARTING = "The engine is still starting."
MSG_DISARMED = "Engine is DISARMED."
MSG_KILL = "The kill switch is running."
MSG_LIVE = "Live trading arrives in Phase 5."
MSG_LEASE = "This engine does not hold the trading lease."
MSG_NO_ACCOUNT = "No paper account for {venue} {account}."
MSG_NO_BOOK = "{venue} {symbol} has no live order book: nothing new is placed."
MSG_NOT_GRID = "Only grid orders exist in this version."
MSG_SHAPE = "Order does not match its purpose ({detail})."
MSG_PROVENANCE = "Order price or size is not the grid's ({detail})."
MSG_RUNG_BUSY = "Rung {n} already has a live order."
MSG_CROSS = "A post-only {side} at {price} would cross the book (best {which} {x})."
MSG_NOTIONAL = "Order value ${v} is above RISK_MAX_ORDER_NOTIONAL_USD (${max})."
MSG_GRID_CAP = "Grid {id} already has {n} open orders (its cap is {cap})."
MSG_MARKET_CAP = "{venue} allows at most {cap} open orders on {symbol} for this account."
MSG_ACCOUNT_CAP = "{venue} allows at most {cap} open orders for this account."
MSG_POSITION_CAP = "Grid {id} would hold more than its position cap (${max})."
MSG_ENGINE_ORDERS = "The engine already has {n} open orders (RISK_MAX_OPEN_ORDERS)."
MSG_GROSS = "Total exposure would exceed RISK_MAX_GROSS_EXPOSURE_USD (${max})."
MSG_GROSS_UNKNOWN = (
    "Total exposure could not be computed ({detail}): no new bid is placed until it can."
)
MSG_AMEND = "Amends are not used in this version."


class RungFacts(Protocol):
    """What the grid supervisor knows about an order's grid and rung (``rung_facts``; the
    runner's ``app.strategies.grid.supervisor.RungFacts``). Prices and sizes are the runner's
    own (the ladder of the owner's epoch, its open lots); the risk engine only compares them
    with the intent. The fields read here:"""

    grid_id: int
    venue: VenueId
    account: str
    symbol: str
    market_type: MarketType
    current_epoch: int  # the grid's current ladder epoch
    price: Decimal | None  # the price of the owner's (epoch, rung); None: no such rung
    size: Decimal | None  # the bid size of that rung
    tp_price: Decimal | None  # that rung's take-profit price
    lot_floor: Decimal | None  # §9.6 lot floor of the rung's open lots (None: not needed)
    held: Decimal  # the rung's settled held quantity (applied fills only)
    settling: bool  # the rung has fills still being applied (§9.3: places nothing)
    grid_open_qty: Decimal  # the grid's open lot quantity over every epoch (stop exits)
    rest_cap: int | None  # the grid's order cap (null: none)
    post_only_cushion_bps: Decimal
    position_cap: Decimal  # max_position_usd, or total_usd when unset (D-111)
    held_cost: Decimal  # Σ qty_open × price over the grid's open lots
    unsettled_buy_cost: Decimal  # Σ unsettled × price over its buy orders


class GridExposure(Protocol):
    """Every grid's inventory together (``supervisor.exposure()``). Check 16 also needs every
    grid's bought-but-not-yet-applied buy cost: ``unsettled_buy_cost_usd`` when the object has
    it, else the sum of ``grids[...].unsettled_buy_cost`` (the runner's ``GridExposure``)."""

    @property
    def inventory_value_usd(self) -> Decimal:
        """Σ open lots × the reference price (the cost where there is no price)."""
        ...


PositionsValue = Callable[[], Decimal]
"""Σ |position size| × price over every paper account (``paper_positions_value``)."""


def paper_positions_value(broker: Any) -> PositionsValue:
    """What the paper accounts hold, valued now: Σ |size| × mark (the entry price where there is
    no mark) over every position of every paper account (perp positions and spot inventory).
    In memory only. Raises ``ValueError`` for a position with neither price (check 16 then
    refuses, fail closed). Computed with the grid context (50 digits, half-even), not the
    exact notional: a mark is a book mid with any number of digits, and this only feeds a
    limit comparison."""

    def value() -> Decimal:
        total = Decimal("0")
        with grid_context():
            for account in broker.accounts():
                for position in account.positions:
                    size = Decimal(position.size)
                    if size == 0:
                        continue
                    price = position.mark_price
                    if price is None:
                        price = position.entry_price
                    if price is None:
                        raise ValueError(f"{position.symbol} has no price")
                    total += abs(size) * Decimal(price)
        return total

    return value


class RiskSupervisor(Protocol):
    """The part of the grid supervisor the risk engine reads."""

    def grid_gate(self, owner: OrderOwner) -> str | None: ...

    def rung_facts(self, owner: OrderOwner) -> Any: ...

    def exposure(self) -> Any: ...


class RiskOrders(Protocol):
    """The part of the order manager the risk engine reads."""

    def trading_adapters(self) -> Mapping[Any, Any]: ...

    def open_orders(self) -> list[ManagedOrder]: ...

    def foreign_open_count(
        self, venue: VenueId, account: str, symbol: str | None = None
    ) -> int: ...


class RiskMarket(Protocol):
    def live_book(self, venue: VenueId, symbol: str) -> OrderBook | None: ...

    def market_meta(self, venue: VenueId, symbol: str) -> MarketMeta: ...


@dataclass(frozen=True)
class _Reservation:
    id: int
    intent: PlaceIntent
    notional: Decimal


class _Refused(Exception):
    def __init__(self, check: int, reason: str) -> None:
        super().__init__(reason)
        self.check = check
        self.reason = reason


def _name(venue: VenueId) -> str:
    try:
        return get_venue(VenueId(venue)).name
    except ValueError:
        return str(venue)


class RiskEngine:
    """Implements ``RiskCheck`` (``app.orders.types``)."""

    def __init__(
        self,
        *,
        settings: Settings,
        state: EngineState,
        market: RiskMarket,
        lease_held: Callable[[], bool],
        positions_value: PositionsValue | None = None,
    ) -> None:
        self._settings = settings
        self._state = state
        self._market = market
        self._lease_held = lease_held
        # The paper accounts' positions (check 16); None where there is no paper venue (then
        # there is no trading adapter either, and check 5 refuses everything).
        self._positions_value = positions_value
        self._om: RiskOrders | None = None
        self._supervisor: RiskSupervisor | None = None
        self._reservations: dict[int, _Reservation] = {}
        self._ids = itertools.count(1)
        self._log = ThrottledLog(logger)
        self.refusals: Counter[str] = Counter()  # check name -> refusals since start

    def bind(self, om: RiskOrders, supervisor: RiskSupervisor | None = None) -> None:
        """Called once the order manager and the supervisor exist (they need the risk engine
        first). Until both are bound every place is refused."""
        self._om = om
        if supervisor is not None:
            self._supervisor = supervisor

    # ------------------------------------------------------------------ RiskCheck

    def check_place(self, intent: PlaceIntent) -> RiskVerdict:
        try:
            self._evaluate(intent)
        except _Refused as refused:
            return self._refuse(intent, refused)
        except Exception:  # fail closed: a bug in a check refuses the order
            logger.exception("A risk check raised: the order is refused")
            return RiskVerdict(False, ("The risk checks could not be completed.",))
        return RiskVerdict(True, ())

    def reserve(self, intent: PlaceIntent) -> RiskVerdict:
        """The full check again, then a reservation, in one synchronous step (D-120)."""
        verdict = self.check_place(intent)
        if not verdict.ok:
            return verdict
        reservation_id = next(self._ids)
        self._reservations[reservation_id] = _Reservation(
            id=reservation_id,
            intent=intent,
            notional=computed_notional(intent.price, intent.size),
        )
        return RiskVerdict(True, (), reservation_id)

    def release(self, reservation_id: int) -> None:
        self._reservations.pop(reservation_id, None)

    def check_amend(
        self, order: ManagedOrder, price: Decimal | None, size: Decimal | None
    ) -> RiskVerdict:
        return RiskVerdict(False, (MSG_AMEND,))

    @property
    def reservations(self) -> int:
        return len(self._reservations)

    def _refuse(self, intent: PlaceIntent, refused: _Refused) -> RiskVerdict:
        name = CHECK_NAMES.get(refused.check, str(refused.check))
        self.refusals[name] += 1
        self._log.warning(
            f"risk:{intent.owner.grid_id}:{refused.check}",
            "Risk refused a %s for grid %s (check %d, %s): %s",
            intent.owner.purpose.value,
            intent.owner.grid_id,
            refused.check,
            name,
            refused.reason,
        )
        return RiskVerdict(False, (refused.reason,))

    # ------------------------------------------------------------------ the checks

    def _evaluate(self, intent: PlaceIntent) -> None:
        state = self._state
        owner = intent.owner
        venue = VenueId(intent.venue)
        venue_name = _name(venue)
        purpose = owner.purpose
        # 1-4: the engine.
        if not (state.armed and state.arm_state == ArmState.ARMED):
            raise _Refused(1, MSG_DISARMED)
        if state.kill_state == KillState.RUNNING:
            raise _Refused(2, MSG_KILL)
        if state.trading_mode != TradingMode.PAPER:
            raise _Refused(3, MSG_LIVE)
        if self._lease_held() is not True or not state.lease_held:
            raise _Refused(4, MSG_LEASE)
        om, supervisor = self._om, self._supervisor
        if om is None or supervisor is None:
            raise _Refused(0, MSG_STARTING)
        # 5: a trading adapter for (venue, account).
        if (venue, intent.account) not in om.trading_adapters():
            raise _Refused(5, MSG_NO_ACCOUNT.format(venue=venue_name, account=intent.account))
        # 6: a live book.
        book = self._market.live_book(venue, intent.symbol)
        if book is None:
            raise _Refused(6, MSG_NO_BOOK.format(venue=venue_name, symbol=intent.symbol))
        # 7: a grid owner and its gate.
        if owner.grid_id is None:
            raise _Refused(7, MSG_NOT_GRID)
        gate = supervisor.grid_gate(owner)
        if gate is not None:
            raise _Refused(7, str(gate) or MSG_NOT_GRID)
        facts = supervisor.rung_facts(owner)
        live = om.open_orders()
        reserved = list(self._reservations.values())
        # 8: shape.
        self._check_shape(intent, facts)
        assert facts is not None  # noqa: S101 - _check_shape refuses a missing one
        # 9: provenance.
        self._check_provenance(intent, facts, book, live, reserved)
        # 10: post-only crossing (stop exits are IOC sells: exempt).
        self._check_crossing(intent, facts, book)
        notional = computed_notional(intent.price, intent.size)
        is_stop = purpose == OrderPurpose.STOP_EXIT
        # 11: the single order's value.
        limit = self._settings.risk_max_order_notional_usd
        if not is_stop and notional > limit:
            raise _Refused(11, MSG_NOTIONAL.format(v=canon(notional), max=canon(limit)))
        # 12: the grid's own order cap.
        grid_live = sum(1 for r in live if r.owner.grid_id == owner.grid_id) + sum(
            1 for r in reserved if r.intent.owner.grid_id == owner.grid_id
        )
        if not is_stop and facts.rest_cap is not None and grid_live + 1 > facts.rest_cap:
            raise _Refused(
                12, MSG_GRID_CAP.format(id=owner.grid_id, n=grid_live, cap=facts.rest_cap)
            )
        # 13: the venue's caps (own + foreign orders).
        self._check_venue_caps(intent, om, live, reserved, venue_name)
        # 14: the grid's position cap (bids).
        if purpose == OrderPurpose.BID:
            with grid_context():
                bid_notional = self._bid_notional(live, reserved, grid_id=owner.grid_id)
                total = facts.held_cost + facts.unsettled_buy_cost + bid_notional + notional
            if total > facts.position_cap:
                raise _Refused(
                    14, MSG_POSITION_CAP.format(id=owner.grid_id, max=canon(facts.position_cap))
                )
        # 15: the engine's open orders.
        engine_live = len(live) + len(reserved)
        max_open = self._settings.risk_max_open_orders
        if not is_stop and engine_live + 1 > max_open:
            raise _Refused(15, MSG_ENGINE_ORDERS.format(n=engine_live))
        # 16: gross exposure (bids).
        if purpose == OrderPurpose.BID:
            with grid_context():
                gross = (
                    self._bought_exposure(supervisor)
                    + self._bid_notional(live, reserved, grid_id=None)
                    + notional
                )
            max_gross = self._settings.risk_max_gross_exposure_usd
            if gross > max_gross:
                raise _Refused(16, MSG_GROSS.format(max=canon(max_gross)))

    # --- 8 ---------------------------------------------------------------------------------

    @staticmethod
    def _check_shape(intent: PlaceIntent, facts: RungFacts | None) -> None:
        if facts is None:
            raise _Refused(8, MSG_SHAPE.format(detail="the grid's rung is not known"))
        problems: list[str] = []
        if (VenueId(intent.venue), intent.account, intent.symbol) != (
            VenueId(facts.venue),
            facts.account,
            facts.symbol,
        ):
            problems.append("venue, account or symbol is not the grid's")
        purpose = intent.owner.purpose
        perp = MarketType(facts.market_type) == MarketType.PERP
        if purpose == OrderPurpose.BID:
            expected = (Side.BUY, TimeInForce.POST_ONLY, True, False)
        elif purpose == OrderPurpose.TAKE_PROFIT:
            expected = (Side.SELL, TimeInForce.POST_ONLY, True, perp)
        else:
            expected = (Side.SELL, TimeInForce.IOC, False, perp)
        actual = (
            Side(intent.side),
            TimeInForce(intent.time_in_force),
            intent.post_only,
            intent.reduce_only,
        )
        if actual != expected:
            problems.append(
                f"a {purpose.value} must be {expected[0].value}, {expected[1].value}, "
                f"post_only={expected[2]}, reduce_only={expected[3]}"
            )
        if problems:
            raise _Refused(8, MSG_SHAPE.format(detail="; ".join(problems)))

    # --- 9 ---------------------------------------------------------------------------------

    def _check_provenance(
        self,
        intent: PlaceIntent,
        facts: RungFacts,
        book: OrderBook,
        live: list[ManagedOrder],
        reserved: list[_Reservation],
    ) -> None:
        owner = intent.owner
        purpose = owner.purpose
        if purpose == OrderPurpose.STOP_EXIT:
            if intent.size > facts.grid_open_qty:
                raise _Refused(
                    9,
                    MSG_PROVENANCE.format(
                        detail=f"size {canon(intent.size)} is above the grid's open "
                        f"quantity {canon(facts.grid_open_qty)}"
                    ),
                )
            floor = self._stop_exit_floor(intent, book)
            if floor is None or intent.price < floor:
                shown = "no best bid" if floor is None else f"the floor is {canon(floor)}"
                raise _Refused(
                    9,
                    MSG_PROVENANCE.format(
                        detail=f"a stop exit at {canon(intent.price)} is too low: {shown}"
                    ),
                )
            return
        if bool(getattr(facts, "settling", False)):
            # A SETTLING rung places nothing until its fills are applied (§9.3).
            raise _Refused(
                9,
                MSG_PROVENANCE.format(
                    detail=f"rung {owner.rung_index} has fills still being applied"
                ),
            )
        if purpose == OrderPurpose.BID:
            if owner.ladder_epoch != facts.current_epoch:
                raise _Refused(
                    9,
                    MSG_PROVENANCE.format(
                        detail=f"epoch {owner.ladder_epoch} is not the current epoch "
                        f"{facts.current_epoch}"
                    ),
                )
            if facts.price is None or intent.price != facts.price:
                raise _Refused(9, MSG_PROVENANCE.format(detail=f"bid price {canon(intent.price)}"))
            if facts.size is None or intent.size != facts.size:
                raise _Refused(9, MSG_PROVENANCE.format(detail=f"bid size {canon(intent.size)}"))
        else:  # take-profit
            floors = [p for p in (facts.tp_price, facts.lot_floor) if p is not None]
            if not floors or intent.price < max(floors):
                raise _Refused(
                    9, MSG_PROVENANCE.format(detail=f"take-profit price {canon(intent.price)}")
                )
            if intent.size != facts.held:
                raise _Refused(
                    9,
                    MSG_PROVENANCE.format(
                        detail=f"take-profit size {canon(intent.size)}, the rung holds "
                        f"{canon(facts.held)}"
                    ),
                )
        # One order per rung (bids and take-profits): no live order and no other reservation
        # on this (grid, epoch, rung).
        key = (owner.grid_id, owner.ladder_epoch, owner.rung_index)
        busy = any(
            (r.owner.grid_id, r.owner.ladder_epoch, r.owner.rung_index) == key for r in live
        ) or any(
            (
                r.intent.owner.grid_id,
                r.intent.owner.ladder_epoch,
                r.intent.owner.rung_index,
            )
            == key
            for r in reserved
        )
        if busy:
            raise _Refused(9, MSG_RUNG_BUSY.format(n=owner.rung_index))

    def _stop_exit_floor(self, intent: PlaceIntent, book: OrderBook) -> Decimal | None:
        """round DOWN(best_bid × (1 − 30 bps)) to the tick: the same limit the runner uses."""
        if not book.bids:
            return None
        meta = self._market.market_meta(intent.venue, intent.symbol)
        with grid_context():
            raw = snap(book.bids[0].price * (1 - ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS / BPS))
        return round_computed_price_to_tick(
            raw, meta.tick_size, RoundingMode.DOWN, max_sig_figs=meta.max_price_sig_figs
        )

    # --- 10 --------------------------------------------------------------------------------

    @staticmethod
    def _check_crossing(intent: PlaceIntent, facts: RungFacts, book: OrderBook) -> None:
        purpose = intent.owner.purpose
        if purpose == OrderPurpose.BID:
            book_ask = best_opposite_estimate(Side.BUY, book, ())
            runner_ask = getattr(facts, "ask_estimate", None)
            estimates = [e for e in (book_ask, runner_ask) if e is not None]
            if not estimates:
                return
            ask = min(estimates)
            with grid_context():
                ceiling = ask * (1 - facts.post_only_cushion_bps / BPS)
            if intent.price >= ceiling:
                raise _Refused(
                    10,
                    MSG_CROSS.format(
                        side="buy", price=canon(intent.price), which="ask", x=canon(ask)
                    ),
                )
        elif purpose == OrderPurpose.TAKE_PROFIT:
            book_bid = best_opposite_estimate(Side.SELL, book, ())
            runner_bid = getattr(facts, "bid_estimate", None)
            estimates = [e for e in (book_bid, runner_bid) if e is not None]
            if not estimates:
                return
            bid = max(estimates)
            if intent.price <= bid:
                raise _Refused(
                    10,
                    MSG_CROSS.format(
                        side="sell", price=canon(intent.price), which="bid", x=canon(bid)
                    ),
                )

    # --- 13 --------------------------------------------------------------------------------

    def _check_venue_caps(
        self,
        intent: PlaceIntent,
        om: RiskOrders,
        live: list[ManagedOrder],
        reserved: list[_Reservation],
        venue_name: str,
    ) -> None:
        venue = VenueId(intent.venue)
        caps = venue_order_caps(self._settings, venue)
        same_account = [r for r in live if (r.venue, r.account) == (venue, intent.account)]
        reserved_account = [
            r
            for r in reserved
            if (VenueId(r.intent.venue), r.intent.account) == (venue, intent.account)
        ]
        if caps.per_market is not None:
            market = (
                sum(1 for r in same_account if r.symbol == intent.symbol)
                + sum(1 for r in reserved_account if r.intent.symbol == intent.symbol)
                + om.foreign_open_count(venue, intent.account, intent.symbol)
            )
            if market + 1 > caps.per_market:
                raise _Refused(
                    13,
                    MSG_MARKET_CAP.format(
                        venue=venue_name, cap=caps.per_market, symbol=intent.symbol
                    ),
                )
        if caps.per_account is not None:
            account = (
                len(same_account)
                + len(reserved_account)
                + om.foreign_open_count(venue, intent.account)
            )
            if account + 1 > caps.per_account:
                raise _Refused(13, MSG_ACCOUNT_CAP.format(venue=venue_name, cap=caps.per_account))

    # --- 14, 16 ----------------------------------------------------------------------------

    def _bought_exposure(self, supervisor: RiskSupervisor) -> Decimal:
        """Check 16's "already bought" part: the larger of the grids' view (Σ inventory value
        + Σ unsettled buy cost: a fill the grid has not applied yet is neither a live bid's
        remaining part nor inventory) and the paper accounts' view (every position, owned by a
        grid or not). Refuses (check 16) when either cannot be computed."""
        exposure = supervisor.exposure()
        try:
            grids = Decimal(exposure.inventory_value_usd) + _unsettled_buy_cost(exposure)
        except _Refused:
            raise
        except Exception as exc:
            raise _Refused(
                16, MSG_GROSS_UNKNOWN.format(detail=f"the grids' inventory: {type(exc).__name__}")
            ) from None
        if self._positions_value is None:
            return grids
        try:
            accounts = Decimal(self._positions_value())
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            raise _Refused(
                16, MSG_GROSS_UNKNOWN.format(detail=f"the paper positions: {detail}")
            ) from None
        return max(grids, accounts)

    @staticmethod
    def _bid_notional(
        live: list[ManagedOrder], reserved: list[_Reservation], *, grid_id: int | None
    ) -> Decimal:
        """Live bids' remaining notional plus reserved bids' notional, of one grid (or all).
        The filled part of a live bid is not counted here: checks 14 and 16 add it as the
        grids' held or unsettled buy cost (check 16 also through the paper positions)."""
        total = Decimal("0")
        for record in live:
            if record.owner.purpose != OrderPurpose.BID or record.price is None:
                continue
            if record.owner.grid_id is None:
                continue
            if grid_id is not None and record.owner.grid_id != grid_id:
                continue
            total += computed_notional(record.price, record.remaining)
        for reservation in reserved:
            owner = reservation.intent.owner
            if owner.purpose != OrderPurpose.BID:
                continue
            if grid_id is not None and owner.grid_id != grid_id:
                continue
            total += reservation.notional
        return total


def _unsettled_buy_cost(exposure: Any) -> Decimal:
    """Σ every grid's bought-but-not-yet-applied buy cost (check 16)."""
    direct = getattr(exposure, "unsettled_buy_cost_usd", None)
    if direct is not None:
        return Decimal(direct)
    grids = getattr(exposure, "grids", None)
    if grids is None:  # fail closed: an exposure that cannot say what is in transit
        raise _Refused(16, MSG_GROSS_UNKNOWN.format(detail="no unsettled buy cost reported"))
    total = Decimal("0")
    for entry in grids.values():
        total += Decimal(entry.unsettled_buy_cost)
    return total
