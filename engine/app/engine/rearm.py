"""Re-arm after restart: the decision (contract §10.10, DECISIONS D-121).

Every start is DISARMED. With the list page's "Re-arm after a restart" switch on, the engine
arms itself again once per boot, but only when every check below passes; otherwise it stays
disarmed and says why. Every check runs, so the list page can show all of them.

    setting          the switch is on
    mode             TRADING_MODE=paper
    lease            this engine holds the trading lease
    was_armed        the previous lease-holding run was armed when it stopped
    clean_stop       no unfinished kill or disarm, and no kill after its last arm
    operator_action  nobody disarmed, killed, armed or switched re-arm off since this start
    downtime         down for less than 30 minutes
    restart_loop     at most 2 earlier lease-holding starts in the last 15 minutes
    market_ready     every switched-on grid's market has a live order book
    reconciled       every account's orders were read back, no open error/warning mismatch
    positions_match  no fills in transit; every grid's position equals what the grids expect
    price_move       the price moved less than 3 % during the downtime (fail closed: no price
                     from before the restart, unreadable candles, or candles that do not cover
                     every minute of the downtime, fail)
    stop_loss        no stop loss fired, and none would have fired during the downtime (the
                     same candles: not covered means not checked, which fails)

``decide_rearm`` is pure: the control layer gathers ``RearmInputs`` (``gather_rearm_inputs``
reads the database, the order manager, the paper venue and the candles), decides, and only
then, with a final synchronous check, arms through the operator's own arm path.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from itertools import pairwise
from typing import Any

from app.domain.enums import TradingMode, VenueId
from app.engine.runs import PreviousRun
from app.grid.numeric import canon, grid_context
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

__all__ = [
    "CHECK_ORDER",
    "MAX_DOWNTIME",
    "MAX_EARLIER_STARTS",
    "MAX_PRICE_MOVE",
    "REARM_READY_WAIT_S",
    "RESTART_WINDOW",
    "AccountReconcileFacts",
    "GridRearmFacts",
    "RearmCheck",
    "RearmDecision",
    "RearmInputs",
    "decide_rearm",
    "downtime_extremes",
    "expected_amount",
    "problems_on_accounts",
    "setting_off_decision",
]

REARM_READY_WAIT_S = 60.0  # how long the re-arm task waits for books, reconciliation, fills
MAX_DOWNTIME = timedelta(minutes=30)
RESTART_WINDOW = timedelta(minutes=15)
MAX_EARLIER_STARTS = 2
MAX_PRICE_MOVE = Decimal("0.03")

CHECK_ORDER: tuple[str, ...] = (
    "setting",
    "mode",
    "lease",
    "was_armed",
    "clean_stop",
    "operator_action",
    "downtime",
    "restart_loop",
    "market_ready",
    "reconciled",
    "positions_match",
    "price_move",
    "stop_loss",
)

MSG_SETTING_OFF = "Re-arm after a restart is off."
MSG_LIVE = "TRADING_MODE=live: live trading arrives in Phase 5."
MSG_NO_LEASE = "This engine does not hold the trading lease."
MSG_NOT_ARMED = "The engine was not armed when it stopped."
MSG_NO_PREVIOUS = "There is no record of a previous run."
MSG_KILLED = "The engine was stopped by the kill switch."
MSG_UNFINISHED = "A disarm or kill had not finished when it stopped."


@dataclass(frozen=True)
class RearmCheck:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class RearmDecision:
    rearm: bool
    checks: tuple[RearmCheck, ...]
    reasons: tuple[str, ...]  # the failed checks' details, in order


@dataclass(frozen=True)
class AccountReconcileFacts:
    """The boot reconciliation of one trading (venue, account)."""

    venue: VenueId
    account: str
    ok: bool
    error: str | None


@dataclass(frozen=True)
class GridRearmFacts:
    """One switched-on grid, as re-arm sees it."""

    grid_id: int
    venue: VenueId
    account: str
    symbol: str
    position_key: str  # the perp symbol, or "spot:{BASE}"
    market_ready: bool  # its market has a live book
    has_orders_or_inventory: bool
    has_exposure: bool  # inventory (unsettled buys included) or a live bid
    last_ref_price: Decimal | None  # stored by the previous run
    stop_state: str  # none / exiting / hit
    stop_price: Decimal | None
    venue_position: Decimal | None  # the account's amount on position_key (None: unreadable)
    expected_position: Decimal | None  # what every grid expects there (None: fills in transit)
    downtime_high: Decimal | None  # candles of the downtime + the current price (None: unread)
    downtime_low: Decimal | None
    current_price: Decimal | None


@dataclass(frozen=True)
class RearmInputs:
    now: datetime
    setting_on: bool
    mode: TradingMode
    lease_held: bool
    previous: PreviousRun | None
    rearm_cancelled_reason: str | None
    earlier_starts: int  # earlier lease-holding starts in the last 15 minutes
    accounts: tuple[AccountReconcileFacts, ...] = ()
    problems: tuple[str, ...] = ()  # open error/warning mismatches on the grids' accounts
    fills_in_transit: bool = False
    grids: tuple[GridRearmFacts, ...] = field(default_factory=tuple)


def _venue(venue: VenueId) -> str:
    try:
        return get_venue(VenueId(venue)).name
    except ValueError:
        return str(venue)


def _percent(move: Decimal) -> str:
    with grid_context():
        return format((move * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN), "f")


def _floor_minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def downtime_extremes(
    candles: Iterable[Any], current: Decimal | None, *, since: datetime, now: datetime
) -> tuple[Decimal | None, Decimal | None]:
    """(high, low) of the 1-minute candles that opened in [``since``, ``now``], together with
    the current price.

    Fail closed: (None, None) ("could not read the prices for the downtime") unless the
    candles cover the WHOLE window, minute by minute:

    - the first one opened at most 1 minute after ``since`` (the start is covered);
    - the newest one opened at or after the minute before ``now``'s minute (it is not stale;
      the current minute's candle may not exist yet, and the current price covers the rest);
    - neighbouring candles are exactly 1 minute apart (no gap, no duplicate).

    A gap is never filled in: a venue that leaves out quiet minutes (to be confirmed for
    Lighter and Hyperliquid) cannot prove the price stayed inside 3 % in a minute it did not
    report, so a grid there stays disarmed and says so. Also (None, None) without a current
    price."""
    if current is None:
        return None, None
    one_minute = timedelta(minutes=1)
    window = sorted(
        (candle for candle in candles if since <= candle.open_time <= now),
        key=lambda candle: candle.open_time,
    )
    if not window:
        return None, None
    if window[0].open_time > since + one_minute:
        return None, None  # the start of the downtime is not covered
    if window[-1].open_time < _floor_minute(now) - one_minute:
        return None, None  # the newest candle is stale: the end is not covered
    for earlier, later in pairwise(window):
        if later.open_time - earlier.open_time != one_minute:
            return None, None  # a missing (or repeated) minute
    highs = [candle.high for candle in window] + [current]
    lows = [candle.low for candle in window] + [current]
    return max(highs), min(lows)


def _check(name: str, failures: Sequence[str], ok_detail: str) -> RearmCheck:
    if failures:
        return RearmCheck(name, False, " ".join(failures))
    return RearmCheck(name, True, ok_detail)


def decide_rearm(i: RearmInputs) -> RearmDecision:
    """Every check, in ``CHECK_ORDER``; re-arm only when all pass."""
    checks: list[RearmCheck] = []
    previous = i.previous

    checks.append(_check("setting", [] if i.setting_on else [MSG_SETTING_OFF], "On."))
    checks.append(
        _check("mode", [] if i.mode == TradingMode.PAPER else [MSG_LIVE], "TRADING_MODE=paper.")
    )
    checks.append(
        _check("lease", [] if i.lease_held else [MSG_NO_LEASE], "This engine holds the lease.")
    )
    checks.append(
        _check(
            "was_armed",
            [] if previous is not None and previous.armed else [MSG_NOT_ARMED],
            "The engine was armed when it stopped.",
        )
    )

    clean: list[str] = []
    if previous is None:
        clean.append(MSG_NO_PREVIOUS)
    elif previous.kill_pending or previous.disarm_pending:
        clean.append(MSG_UNFINISHED)
    elif previous.kill_started_at is not None and (
        previous.last_arm_at is None or previous.kill_started_at >= previous.last_arm_at
    ):
        clean.append(MSG_KILLED)
    checks.append(_check("clean_stop", clean, "It stopped without a kill or a pending disarm."))

    checks.append(
        _check(
            "operator_action",
            [i.rearm_cancelled_reason] if i.rearm_cancelled_reason else [],
            "Nobody disarmed, killed, armed or switched re-arm off since the start.",
        )
    )

    down: list[str] = []
    down_ok = ""
    if previous is None:
        down.append(MSG_NO_PREVIOUS)
    else:
        stopped_at = previous.ended_at or previous.last_alive_at
        downtime = i.now - stopped_at
        minutes = max(0, int(downtime.total_seconds() // 60))
        if downtime >= MAX_DOWNTIME:
            down.append(f"It was down {minutes} min (at most 30).")
        down_ok = f"It was down {minutes} min."
    checks.append(_check("downtime", down, down_ok))

    loop = (
        [f"It restarted {i.earlier_starts} times in 15 minutes."]
        if i.earlier_starts > MAX_EARLIER_STARTS
        else []
    )
    checks.append(_check("restart_loop", loop, f"{i.earlier_starts} earlier starts in 15 minutes."))

    books = [
        f"{_venue(g.venue)} {g.symbol} had no live order book within 60 s."
        for g in i.grids
        if not g.market_ready
    ]
    checks.append(
        _check("market_ready", books, "Every switched-on grid's market has a live order book.")
    )

    reconciled: list[str] = [
        f"Orders could not be read back from {_venue(a.venue)}: {a.error or 'unknown error'}."
        for a in i.accounts
        if not a.ok
    ]
    if i.problems:
        reconciled.append(f"{len(i.problems)} reconciliation problems: {i.problems[0]}")
    checks.append(
        _check("reconciled", reconciled, "Every account's orders were read back and match.")
    )

    positions: list[str] = []
    if i.fills_in_transit:
        positions.append("Fills are still being applied to the grids.")
    seen: set[tuple[VenueId, str, str]] = set()
    for g in i.grids:
        key = (VenueId(g.venue), g.account, g.position_key)
        if key in seen:
            continue
        seen.add(key)
        if g.venue_position is None:
            positions.append(f"Grid {g.grid_id}: the account's position could not be read.")
        elif g.expected_position is None:
            positions.append(f"Grid {g.grid_id}: fills are still being applied.")
        elif g.venue_position != g.expected_position:
            positions.append(
                f"Grid {g.grid_id}: the account holds {canon(g.venue_position)}, "
                f"the grids expect {canon(g.expected_position)}."
            )
    checks.append(
        _check("positions_match", positions, "Positions match the grids' inventory exactly.")
    )

    moves: list[str] = []
    for g in i.grids:
        if not g.has_orders_or_inventory:
            continue
        p0 = g.last_ref_price
        if p0 is None or p0 <= 0:
            moves.append(f"Grid {g.grid_id} has no price from before the restart.")
            continue
        if g.downtime_high is None or g.downtime_low is None:
            moves.append(f"Could not read {g.symbol}'s prices for the downtime.")
            continue
        with grid_context():
            move = max(g.downtime_high - p0, p0 - g.downtime_low) / p0
        if move >= MAX_PRICE_MOVE:
            moves.append(
                f"{g.symbol} on {_venue(g.venue)} moved {_percent(move)}% while the engine "
                "was down (at most 3%)."
            )
    checks.append(_check("price_move", moves, "Prices moved less than 3% while it was down."))

    stops: list[str] = []
    for g in i.grids:
        if g.stop_state in ("exiting", "hit"):
            stops.append(f"Grid {g.grid_id}'s stop loss has already fired.")
            continue
        if g.stop_price is None or not g.has_exposure:
            continue
        stop = g.stop_price
        if g.downtime_low is None or g.current_price is None:
            stops.append(
                f"Grid {g.grid_id}'s stop loss ({canon(stop)}) could not be checked: no prices "
                "for the downtime."
            )
        elif not (g.downtime_low > stop and g.current_price > stop):
            stops.append(
                f"Grid {g.grid_id}'s stop loss ({canon(stop)}) would have fired while the "
                "engine was down."
            )
    checks.append(_check("stop_loss", stops, "No stop loss fired or would have fired."))

    reasons = tuple(check.detail for check in checks if not check.ok)
    return RearmDecision(rearm=not reasons, checks=tuple(checks), reasons=reasons)


def setting_off_decision() -> RearmDecision:
    """The decision when the switch is off: only the ``setting`` check is shown (nothing else
    is gathered or waited for)."""
    check = RearmCheck("setting", False, MSG_SETTING_OFF)
    return RearmDecision(rearm=False, checks=(check,), reasons=(MSG_SETTING_OFF,))


def problems_on_accounts(
    mismatches: Iterable[Any], accounts: Iterable[tuple[VenueId, str]]
) -> tuple[str, ...]:
    """Messages of the open error and warning mismatches stored for the given (venue,
    account)s (``app.orders.queries.mismatches(open_only=True)`` rows)."""
    wanted = {(VenueId(venue), account) for venue, account in accounts}
    return tuple(
        str(m.message)
        for m in mismatches
        if (VenueId(m.venue), m.account) in wanted and m.severity in ("error", "warning")
    )


def expected_amount(expected: Mapping[str, Decimal | None], key: str) -> Decimal | None:
    """What the grids expect on ``key``: 0 when no grid expects anything there; None (fills
    in transit) is passed through."""
    if key not in expected:
        return Decimal("0")
    return expected[key]
