"""The grid maths: rung prices, take-profits, capital, sizes, issues, the resting rule and the
preview stats (Phase 3 contract §7; DECISIONS D-079 to D-084).

This is the AUTHORITY. Saving a grid runs it, and the Phase 4 runner will rest its bids by
the same resting rule. The browser mirrors it in ``web/src/lib/grid/`` (decimal.js) so the
editor can preview every change instantly; the golden vectors in ``shared/grid-vectors/``
prove the two agree to the last digit.

So that two implementations written apart agree, every formula below follows the contract's
text exactly: one written operation is one rounding to 50 significant digits (half-even),
in the order written, with the operands in the order written (``numeric.py``). Please do not
"simplify" a formula here, even into a mathematically equal one: the last digits would change
and the browser's preview would no longer match. Change the contract and both sides instead.

Everything here is pure: no I/O, no clock, no randomness. Nothing places an order.

The steps, for a ladder of N rungs counted i = 0..N-1 from the lowest price up:

1. ``build_ladder``: the raw rung prices (geometric spacing, §7.2), rounded down to the tick
   (bids) with take-profits rounded up (asks, §7.3); capital weights from the shape and the
   tilt (§7.4); whole-cent budgets and whole-lot sizes (§7.5); the ladder's issues (§7.6),
   the last of which checks that the take-profit covers the maker fee on the buy AND on the
   sell. It does all the ``exp`` / ``ln`` work and depends only on the config, the market
   rules and the account's order cap and maker fee.
2. ``preview_from_ladder``: everything that depends on the live book and ticker: the
   reference price, which bids could rest now (§7.8), the stats and the exit walk (§7.9),
   and the market warnings (§7.10). Cheap, so it can run on every book update.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise
from typing import Annotated, Any, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, StrictInt

from app.core.money import computed_price_step_at, round_computed_price_to_tick
from app.domain.enums import MarketType, RoundingMode, VenueId
from app.domain.models import MAX_FEE, MIN_MAKER_FEE, MarketMeta, OrderBook
from app.domain.types import bound_decimal, reject_float_and_bool
from app.grid.config import MAX_RUNGS, GridConfig, advanced_set_count
from app.grid.numeric import (
    BPS,
    CEILING,
    DOWN,
    FLOOR,
    HALF_EVEN,
    canon,
    exact_context,
    fixed2,
    fixed2_down,
    grid_context,
    q,
    snap,
    step_decimals,
)
from app.venues.registry import get_venue

__all__ = [
    "BOOK_DEPTH_MAX",
    "ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS",
    "BookSnapshot",
    "CanonStr",
    "Issue",
    "Ladder",
    "LadderRung",
    "MarketContext",
    "PreviewResult",
    "TickerPrices",
    "blocking_issues",
    "build_ladder",
    "placement_bias",
    "preview_from_ladder",
    "preview_grid",
    "reference_price",
]

BOOK_DEPTH_MAX = 50  # bid levels the exit walk uses at most
# The exit slippage the engine budgets for when it must close a position quickly (D-084).
ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS = Decimal(30)

ONE = Decimal(1)
ZERO = Decimal(0)
TWO = Decimal(2)
TWENTY = Decimal(20)
HUNDRED = Decimal(100)

# The keys a market's metadata has in a golden vector (§7.1): MarketMeta without the fees.
META_KEYS = frozenset(
    {
        "venue",
        "symbol",
        "market_type",
        "base",
        "quote",
        "tick_size",
        "lot_size",
        "min_size",
        "min_notional",
        "max_leverage",
        "max_price_sig_figs",
    }
)


# =========================================================================== inputs (§7.1)


def _decimal_from_json(value: Any, what: str) -> Decimal:
    """A number from JSON input: a plain decimal string (or an int / Decimal), never a float."""
    try:
        checked = reject_float_and_bool(value)
        if not isinstance(checked, (str, int, Decimal)):
            raise ValueError("expected a decimal string")
        return bound_decimal(Decimal(checked))
    except (ValueError, ArithmeticError) as exc:
        raise ValueError(f"{what}: {exc}") from None


def _check_side(levels: Sequence[tuple[Decimal, Decimal]], side: str) -> None:
    if len(levels) > BOOK_DEPTH_MAX:
        raise ValueError(f"at most {BOOK_DEPTH_MAX} {side} levels")
    for price, size in levels:
        if not (isinstance(price, Decimal) and isinstance(size, Decimal)):
            raise ValueError(f"{side}: prices and sizes must be Decimals")
        if not (price.is_finite() and size.is_finite() and price > 0 and size > 0):
            raise ValueError(f"{side}: every price and size must be greater than 0")
    for better, worse in pairwise(levels):
        ordered = better[0] > worse[0] if side == "bids" else better[0] < worse[0]
        if not ordered:
            direction = "highest" if side == "bids" else "lowest"
            raise ValueError(f"{side} must be sorted {direction} price first, without duplicates")


@dataclass(frozen=True)
class BookSnapshot:
    """The order book the preview reads: best level first on each side (§7.1).

    Tuples, never lists, so a snapshot shared between the preview and anything else cannot be
    edited in place. Checked on construction: each side strictly sorted, every price and size
    above 0, best bid below best ask, at most 50 levels a side.
    """

    bids: tuple[tuple[Decimal, Decimal], ...]
    asks: tuple[tuple[Decimal, Decimal], ...]

    def __post_init__(self) -> None:
        if not (isinstance(self.bids, tuple) and isinstance(self.asks, tuple)):
            raise ValueError("bids and asks must be tuples")
        _check_side(self.bids, "bids")
        _check_side(self.asks, "asks")
        if self.bids and self.asks and not self.bids[0][0] < self.asks[0][0]:
            raise ValueError("crossed or locked book: the best bid must be below the best ask")

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> BookSnapshot:
        """From ``{"bids": [["110.299", "5.2"], ...], "asks": [...]}`` (decimal strings)."""
        if not isinstance(data, Mapping) or set(data) != {"bids", "asks"}:
            raise ValueError('a book is {"bids": [...], "asks": [...]}')
        sides: dict[str, tuple[tuple[Decimal, Decimal], ...]] = {}
        for side in ("bids", "asks"):
            rows = data[side]
            if not isinstance(rows, (list, tuple)):
                raise ValueError(f"{side} must be a list of [price, size]")
            levels = []
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) != 2:
                    raise ValueError(f"{side}: each level is [price, size]")
                levels.append((_decimal_from_json(row[0], side), _decimal_from_json(row[1], side)))
            sides[side] = tuple(levels)
        return cls(bids=sides["bids"], asks=sides["asks"])

    @classmethod
    def from_order_book(cls, book: OrderBook, depth: int = BOOK_DEPTH_MAX) -> BookSnapshot:
        """The first ``depth`` levels of a live ``OrderBook`` (already sorted and uncrossed)."""
        depth = min(depth, BOOK_DEPTH_MAX)
        return cls(
            bids=tuple((level.price, level.size) for level in book.bids[:depth]),
            asks=tuple((level.price, level.size) for level in book.asks[:depth]),
        )


@dataclass(frozen=True)
class TickerPrices:
    """The ticker values the preview may use as the reference price when there is no book."""

    mid: Decimal | None
    last: Decimal | None
    mark: Decimal | None

    def __post_init__(self) -> None:
        for name in ("mid", "last", "mark"):
            value = getattr(self, name)
            if value is not None and not (
                isinstance(value, Decimal) and value.is_finite() and value > 0
            ):
                raise ValueError(f"ticker {name} must be a Decimal above 0 or None")

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> TickerPrices:
        """From ``{"mid": "110.3" | null, "last": ..., "mark": ...}``."""
        if not isinstance(data, Mapping) or set(data) != {"mid", "last", "mark"}:
            raise ValueError('a ticker is {"mid": ..., "last": ..., "mark": ...}')
        values = {
            key: None if data[key] is None else _decimal_from_json(data[key], f"ticker {key}")
            for key in ("mid", "last", "mark")
        }
        return cls(**values)


@dataclass(frozen=True)
class MarketContext:
    """Everything the preview knows about the market: its rules, book, ticker, the venue's
    open-order cap (Lighter's per-market limit for the account tier, §2.4; None elsewhere)
    and the maker fee the account pays there.

    ``maker_fee`` is a fraction (0.00004 = 0.4 bps), negative for a rebate, or None when it is
    not known (``app.venues.limits.maker_fee``: Lighter's comes from the account tier; the
    other venues publish the account's fee only to API keys, D-060). It is deliberately NOT
    ``meta.maker_fee``: Lighter's market listing says 0 for every tier. None is never read as
    zero: the preview warns instead (fees_unknown)."""

    meta: MarketMeta
    book: BookSnapshot | None
    ticker: TickerPrices | None
    venue_order_cap: int | None
    maker_fee: Decimal | None

    def __post_init__(self) -> None:
        cap = self.venue_order_cap
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
            raise ValueError("venue_order_cap must be a whole number of at least 1, or None")
        _check_maker_fee(self.maker_fee)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> MarketContext:
        """From a golden vector's ``input.market`` (§8.1)."""
        if not isinstance(data, Mapping) or set(data) != MARKET_KEYS:
            raise ValueError("a market is {meta, book, ticker, venue_order_cap, maker_fee}")
        meta = data["meta"]
        if not isinstance(meta, Mapping) or set(meta) != META_KEYS:
            raise ValueError(f"market meta must have exactly the keys {sorted(META_KEYS)}")
        fee = data["maker_fee"]
        return cls(
            meta=MarketMeta.model_validate(dict(meta)),
            book=None if data["book"] is None else BookSnapshot.from_json(data["book"]),
            ticker=None if data["ticker"] is None else TickerPrices.from_json(data["ticker"]),
            venue_order_cap=data["venue_order_cap"],
            maker_fee=None if fee is None else _decimal_from_json(fee, "maker_fee"),
        )


# The keys of a market context in a golden vector (§7.1).
MARKET_KEYS = frozenset({"meta", "book", "ticker", "venue_order_cap", "maker_fee"})


def _check_maker_fee(fee: Decimal | None) -> None:
    """None, or a fraction within MarketMeta's own fee bounds (a rebate of at most 0.1 %, a
    fee of at most 0.5 %): a value in bps or percent by mistake is refused, never used."""
    if fee is None:
        return
    if not (isinstance(fee, Decimal) and fee.is_finite() and MIN_MAKER_FEE <= fee <= MAX_FEE):
        raise ValueError(
            f"maker_fee must be a fraction from {MIN_MAKER_FEE} to {MAX_FEE} (0.0002 = 2 bps), "
            "or None"
        )


def reference_price(book: BookSnapshot | None, ticker: TickerPrices | None) -> Decimal | None:
    """The price the preview measures against (§7.1): the book's mid when it has a bid and an
    ask, else the ticker's mid, last or mark (the first that is set), else None."""
    with grid_context():
        if book is not None and book.bids and book.asks:
            s = book.bids[0][0] + book.asks[0][0]
            return s / TWO  # exact: half of a sum of two prices
        if ticker is not None:
            for value in (ticker.mid, ticker.last, ticker.mark):
                if value is not None:
                    return value
        return None


# =========================================================================== results (§7.11)

_CANON_RE = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]*[1-9])?")


def _check_canon(value: str) -> str:
    # Plain notation, no exponent, no trailing fractional zeros, never "-0" (§5.5).
    if not _CANON_RE.fullmatch(value) or value == "-0":
        raise ValueError(f"not a canonical decimal string: {value!r}")
    return value


# A canonical decimal string: "110.67", "500", "0.00000001". Not DecimalStr, which keeps
# trailing zeros ("110.670") where the preview must print "110.67".
CanonStr = Annotated[str, AfterValidator(_check_canon)]

IssueCode = Literal[
    "market_mismatch",
    "leverage_too_high",
    "leverage_unchecked",
    "too_many_rungs",
    "too_few_rungs",
    "bins_too_far",
    "range_too_wide",
    "price_below_tick",
    "rung_prices_collide",
    "rung_below_min_size",
    "rung_below_min_notional",
    "max_position_below_total",
    "venue_order_cap",
    "take_profit_below_fees",
    "fees_unknown",
    "no_price",
    "price_outside_range",
    "no_book",
    "book_too_thin",
    "exit_slippage_high",
]


class _ResultModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Issue(_ResultModel):
    """One problem with a grid. Errors block Save; warnings only inform (§7.6)."""

    code: IssueCode
    severity: Literal["error", "warning"]
    field: str  # a GridConfig path ("ladder.spacing_bps"), or "market"
    rung: StrictInt | None  # the 0-based rung, for per-rung issues
    message: str


class RungPreview(_ResultModel):
    index: StrictInt
    price: CanonStr
    tp_price: CanonStr
    budget_usd: CanonStr
    size: CanonStr
    notional_usd: CanonStr
    status: Literal["resting", "waiting"]
    below_min_size: bool
    below_min_notional: bool


class PreviewLadder(_ResultModel):
    rungs: StrictInt
    range_min: CanonStr | None
    range_max: CanonStr | None
    gap_bps: CanonStr | None
    gap_min_bps: CanonStr | None
    gap_max_bps: CanonStr | None
    rest_cap: StrictInt | None


class PreviewStats(_ResultModel):
    avg_cost_if_filled: CanonStr | None
    avg_to_current_price: CanonStr | None
    committed_now_usd: CanonStr | None
    can_rest_now: StrictInt
    resting_now_usd: CanonStr
    waiting_usd: CanonStr
    per_rung_usd_min: CanonStr | None
    per_rung_usd_max: CanonStr | None
    per_rung_size_min: CanonStr | None
    per_rung_size_max: CanonStr | None
    position_if_filled: CanonStr | None
    cost_if_filled_usd: CanonStr | None
    unallocated_usd: CanonStr | None
    avg_entry: CanonStr | None
    exit_price: CanonStr | None
    exit_slippage_bps: CanonStr | None
    engine_assumed_slippage_bps: CanonStr
    book_can_absorb_pct: CanonStr | None
    book_fully_absorbs: bool | None
    book_levels: StrictInt | None
    # One completed buy-then-sell, in bps of the buy price: both maker fees, and what the
    # take-profit keeps after them. Null when the maker fee is unknown (fees_unknown).
    round_trip_fee_bps: CanonStr | None
    net_take_profit_bps: CanonStr | None


class PreviewDebug(_ResultModel):
    # The full 50-digit positions and weights, so a mismatch with the browser shows where
    # it starts.
    positions: tuple[CanonStr, ...]
    weights: tuple[CanonStr, ...]


class PreviewResult(_ResultModel):
    """What the editor shows (§7.11). ``model_dump(mode="json")`` is a golden vector's
    ``expected``, exactly."""

    ref_price: CanonStr | None
    in_range: bool | None
    ladder: PreviewLadder
    rungs: tuple[RungPreview, ...]
    stats: PreviewStats
    issues: tuple[Issue, ...]
    advanced_set_count: StrictInt
    debug: PreviewDebug


def blocking_issues(result: PreviewResult) -> list[Issue]:
    """The issues that block Save (severity "error")."""
    return [issue for issue in result.issues if issue.severity == "error"]


# =========================================================================== the ladder


@dataclass(frozen=True)
class LadderRung:
    """One rung of a built ladder: exact values (Decimals), before any display rounding."""

    index: int
    position: Decimal  # x_i in [0, 1]: where the rung sits in the ladder (drives the shape)
    weight: Decimal  # w_i: its share of the capital, before normalising
    price: Decimal  # the bid, rounded down to the price step
    tp_price: Decimal  # its take-profit, rounded up
    budget: Decimal  # whole cents
    size: Decimal  # whole lots
    notional: Decimal  # size x price, never above the budget
    below_min_size: bool
    below_min_notional: bool


@dataclass(frozen=True)
class Ladder:
    """A built ladder (``build_ladder``): everything that does not depend on the live book.

    Internal: the editor and the API only see ``PreviewResult``. A STOPPED ladder (a stop
    issue, §7.6) has no rungs, no range and no gap."""

    config: GridConfig
    meta: MarketMeta
    venue_order_cap: int | None
    maker_fee: Decimal | None  # the account's maker fee (a fraction), None when unknown
    rest_cap: int | None  # the smaller of max open orders and the venue's cap
    advanced_set_count: int
    issues: tuple[Issue, ...]  # the ladder issues of §7.6, up to and including a stop
    stopped: bool
    range_lo: Decimal | None  # R_lo, R_hi: the range the ladder spans
    range_hi: Decimal | None
    gap: Decimal | None  # G: the nominal gap between rungs, in bps
    rungs: tuple[LadderRung, ...]
    # One completed buy-then-sell, in bps of the buy price (exact, before display rounding):
    # both maker fees, and the take-profit left after them. None when the fee is unknown or
    # the ladder stopped.
    round_trip_fee: Decimal | None
    net_take_profit: Decimal | None


@dataclass(frozen=True)
class _RawLadder:
    prices: list[Decimal]  # raw_i, before tick rounding
    positions: list[Decimal]  # x_i
    range_lo: Decimal
    range_hi: Decimal
    gap: Decimal


def _venue_name(venue: VenueId) -> str:
    return get_venue(venue).name


_T = TypeVar("_T")


def _present(value: _T | None, what: str) -> _T:
    """A value ``GridConfig`` (or the ladder builder) guarantees is set. Raises instead of
    carrying on with a missing part (an ``assert`` would vanish under ``python -O``)."""
    if value is None:
        raise ValueError(f"{what} is missing")
    return value


Severity = Literal["error", "warning"]


def _issue(
    code: IssueCode, severity: Severity, field: str, message: str, rung: int | None = None
) -> Issue:
    return Issue(code=code, severity=severity, field=field, rung=rung, message=message)


def _rest_cap(max_open_orders: int | None, venue_order_cap: int | None) -> int | None:
    """The smaller of the two order caps, ignoring nulls (§7.8)."""
    caps = [cap for cap in (max_open_orders, venue_order_cap) if cap is not None]
    return min(caps) if caps else None


def placement_bias(placement: int) -> Decimal:
    """K = (-2 x p) / (125 + p): 0 for even spacing, 8 for packed low (p = -100), -8/9 for
    packed high (p = 100). The rung positions follow u = t / (K (1 - t) + 1) (D-081)."""
    with grid_context():
        return (Decimal(-2) * Decimal(placement)) / (Decimal(125) + Decimal(placement))


def _auto_ladder(lo: Decimal, hi: Decimal, n: int, placement: int) -> _RawLadder:
    """Static and dynamic grids with auto spacing: N rungs from lo to hi, a constant ratio
    between neighbours (even placement), warped toward one end by the placement (§7.2)."""
    q_ratio = hi / lo
    big_l = q_ratio.ln()
    k = placement_bias(placement)
    last = Decimal(n - 1)
    prices: list[Decimal] = []
    positions: list[Decimal] = []
    for i in range(n):
        t = Decimal(i) / last
        om = ONE - t
        den = k * om
        den = den + ONE
        u = t / den  # 0 for the first rung, 1 for the last
        if i == 0:
            raw = lo  # the ends are exact: never through exp / ln
        elif i == n - 1:
            raw = hi
        else:
            e = big_l * u
            x = e.exp()
            y = lo * x
            raw = snap(y)
        prices.append(raw)
        positions.append(u)
    z = big_l / last
    r = z.exp()
    r1 = r - ONE
    gap = r1 * BPS
    return _RawLadder(prices, positions, lo, hi, gap)


def _manual_ladder(lo: Decimal, hi: Decimal, g: Decimal) -> _RawLadder | Issue:
    """Static and dynamic grids with manual spacing: rungs g bps apart from lo upward, while
    they fit below hi. The rung count follows from the range (§7.2)."""
    f = g / BPS
    r = ONE + f
    prices = [lo]
    y = lo
    while True:
        y = y * r  # the chain keeps its 50 digits; the snapped value is not fed back
        s = snap(y)
        if s > hi:
            break
        prices.append(s)
        if len(prices) > MAX_RUNGS:
            return _issue(
                "too_many_rungs",
                "error",
                "ladder.spacing_bps",
                f"More than 500 rungs fit between the minimum and maximum price at {canon(g)} "
                "bps: raise the spacing or narrow the range.",
            )
    n = len(prices)
    if n < 2:
        return _issue(
            "too_few_rungs",
            "error",
            "ladder.spacing_bps",
            f"Only one rung fits between the minimum and maximum price at {canon(g)} bps: "
            "widen the range or lower the spacing.",
        )
    last = Decimal(n - 1)
    positions = [Decimal(i) / last for i in range(n)]
    return _RawLadder(prices, positions, lo, hi, g)


def _bin_ladder(anchor: Decimal, step_bps: int, lo: int, hi: int) -> _RawLadder | Issue:
    """Bin grids: bin k sits at anchor x (1 + step)^k, bins lo..hi (§7.2). Bin 0 is the anchor
    exactly; shifting or adding bins never moves an existing one."""
    f = Decimal(step_bps) / BPS
    r = ONE + f
    lnr = r.ln()
    prices: list[Decimal] = []
    for k in range(lo, hi + 1):
        e = Decimal(k) * lnr
        x = e.exp()
        y = anchor * x
        prices.append(snap(y))
    n = hi - lo + 1
    last = Decimal(n - 1)
    positions = [Decimal(i) / last for i in range(n)]
    a20 = anchor / TWENTY
    big_a20 = anchor * TWENTY
    if prices[0] < a20 or prices[-1] > big_a20:
        return _issue(
            "bins_too_far",
            "error",
            "bins",
            f"Every bin must stay within 20 times the anchor price {canon(anchor)}: shift the "
            "bins back or re-anchor the ladder.",
        )
    w20 = prices[0] * TWENTY
    if prices[-1] > w20:
        return _issue(
            "range_too_wide",
            "error",
            "bins",
            "The bins span more than 20 times their lowest price: remove bins or use a "
            "smaller bin step.",
        )
    return _RawLadder(prices, positions, prices[0], prices[-1], Decimal(step_bps))


def _weights(config: GridConfig, positions: Sequence[Decimal]) -> list[Decimal]:
    """Capital weights: the shape (spot, curve, bid-ask) times a linear tilt (§7.4, D-082)."""
    capital = config.capital
    a = ((Decimal(capital.concentration) * Decimal(24)) / HUNDRED) + ONE  # 1 .. 25
    big_w = (Decimal(capital.weighting) * Decimal(8)) / Decimal(1000)  # -0.8 .. 0.8
    weights: list[Decimal] = []
    for x in positions:
        v = (TWO * x) - ONE  # -1 at the bottom of the ladder, +1 at the top
        d = abs(v)  # 0 in the middle, 1 at the edges
        if capital.shape == "spot":
            s = ONE
        elif capital.shape == "curve":
            dd = d * d
            ad = a * dd
            den = ONE + ad
            s = ONE / den
        else:  # bid_ask
            e = ONE - d
            ee = e * e
            ae = a * ee
            den = ONE + ae
            s = ONE / den
        wv = big_w * v
        tilt = ONE + wv  # 0.2 .. 1.8
        weights.append(s * tilt)
    return weights


def _sum(values: Sequence[Decimal]) -> Decimal:
    """Σ: start at 0 and add left to right in index order (one rounding per addition)."""
    total = ZERO
    for value in values:
        total = total + value
    return total


def _budgets(total_usd: Decimal, weights: Sequence[Decimal]) -> list[Decimal]:
    """Whole-cent budgets in proportion to the weights that add up to ``total_usd`` exactly:
    each rung gets the floor of its share, and the leftover cents go to the largest
    remainders (ties: the lower rung first). §7.5, D-082."""
    tc = total_usd * HUNDRED  # whole cents: total_usd has at most 2 decimals
    s = _sum(weights)
    floors: list[Decimal] = []
    fracs: list[Decimal] = []
    for w in weights:
        m = tc * w
        share = m / s
        fl = share.to_integral_value(rounding=FLOOR)
        floors.append(fl)
        fracs.append(share - fl)
    leftover = tc - _sum(floors)
    n = len(weights)
    if leftover != leftover.to_integral_value() or not 0 <= leftover <= n:
        # Cannot happen with 50-digit shares; refuse rather than hand out a wrong total.
        raise ArithmeticError(f"cent allocation left {leftover} cents for {n} rungs")
    extra = set(sorted(range(n), key=lambda i: (-fracs[i], i))[: int(leftover)])
    with exact_context():
        return [(fl + (ONE if i in extra else ZERO)) / HUNDRED for i, fl in enumerate(floors)]


def _round_price(raw: Decimal, meta: MarketMeta, mode: RoundingMode) -> Decimal:
    """roundPrice (§5.4): the order gate's own rounding, Hyperliquid's significant figures
    included. Bids round DOWN, asks UP, so rounding never moves an order toward the market.

    The "computed" variant: these prices come out of this module's own Decimal maths, which
    can produce exact binary fractions (100 x 1.0625^5 = 135.408115386962890625) that the
    order gate's "built from a float" fingerprint would wrongly refuse."""
    return round_computed_price_to_tick(
        raw, meta.tick_size, mode, max_sig_figs=meta.max_price_sig_figs
    )


def build_ladder(
    config: GridConfig,
    meta: MarketMeta,
    venue_order_cap: int | None,
    maker_fee: Decimal | None,
) -> Ladder:
    """The ladder of ``config`` on the market ``meta`` (§7.2 to §7.6), for an account with
    ``venue_order_cap`` open orders per market and ``maker_fee`` (None: unknown)."""
    _check_maker_fee(maker_fee)
    with grid_context():
        return _build_ladder(config, meta, venue_order_cap, maker_fee)


def _build_ladder(
    config: GridConfig,
    meta: MarketMeta,
    venue_order_cap: int | None,
    maker_fee: Decimal | None,
) -> Ladder:
    venue_name = _venue_name(config.venue)
    symbol = config.symbol
    issues: list[Issue] = []
    common: dict[str, Any] = {
        "config": config,
        "meta": meta,
        "venue_order_cap": venue_order_cap,
        "maker_fee": maker_fee,
        "rest_cap": _rest_cap(config.risk.max_open_orders, venue_order_cap),
        "advanced_set_count": advanced_set_count(config),
    }

    def stopped(issue: Issue) -> Ladder:
        # A stop issue ends the ladder: no rungs, nothing after it in the issue table.
        issues.append(issue)
        return Ladder(
            **common,
            issues=tuple(issues),
            stopped=True,
            range_lo=None,
            range_hi=None,
            gap=None,
            rungs=(),
            round_trip_fee=None,
            net_take_profit=None,
        )

    # --- 1. the market data must be for this grid's market
    if (
        config.venue != meta.venue
        or config.symbol != meta.symbol
        or config.market_type != meta.market_type
    ):
        return stopped(
            _issue(
                "market_mismatch",
                "error",
                "symbol",
                f"This grid is for {symbol} on {venue_name}, but the market data is for "
                f"{meta.symbol} on {_venue_name(meta.venue)}.",
            )
        )

    # --- 2, 3. leverage within the market's maximum
    if config.market_type == MarketType.PERP:
        if meta.max_leverage is not None:
            max_leverage = meta.max_leverage.to_integral_value(rounding=FLOOR)
            if Decimal(config.leverage) > max_leverage:
                issues.append(
                    _issue(
                        "leverage_too_high",
                        "error",
                        "leverage",
                        f"{venue_name} allows at most {canon(max_leverage)}x on {symbol}.",
                    )
                )
        else:
            issues.append(
                _issue(
                    "leverage_unchecked",
                    "warning",
                    "leverage",
                    f"{venue_name} does not publish the maximum leverage for {symbol}; it is "
                    "checked when trading starts.",
                )
            )

    # --- 4 to 7. the raw ladder (§7.2)
    raw: _RawLadder | Issue
    if config.grid_type == "bin":
        bins = _present(config.bins, "bins")
        raw = _bin_ladder(bins.anchor_price, bins.bin_step_bps, bins.lo, bins.hi)
    else:
        rng = _present(config.range, "range")
        if config.ladder.spacing == "auto":
            rungs = _present(config.ladder.rungs, "ladder.rungs")
            raw = _auto_ladder(rng.min_price, rng.max_price, rungs, config.ladder.placement)
        else:
            spacing = _present(config.ladder.spacing_bps, "ladder.spacing_bps")
            raw = _manual_ladder(rng.min_price, rng.max_price, spacing)
    if isinstance(raw, Issue):
        return stopped(raw)
    n = len(raw.prices)

    # --- 8. rung prices (bids, rounded down) and take-profits (asks, rounded up), §7.3
    price_0 = _round_price(raw.prices[0], meta, RoundingMode.DOWN)
    if price_0 == 0:
        step = computed_price_step_at(raw.prices[0], meta.tick_size, meta.max_price_sig_figs)
        return stopped(
            _issue(
                "price_below_tick",
                "error",
                "bins" if config.grid_type == "bin" else "range.min_price",
                f"The lowest rung, {canon(raw.prices[0])}, is below one price step "
                f"({canon(step)}) of {symbol}: raise the minimum price.",
            )
        )
    prices = [price_0] + [_round_price(r, meta, RoundingMode.DOWN) for r in raw.prices[1:]]
    f = config.take_profit_bps / BPS
    tf = ONE + f
    # From the ROUNDED bid: the take-profit is measured from the price that really fills.
    tps = [_round_price(snap(price * tf), meta, RoundingMode.UP) for price in prices]

    # --- capital (§7.4) and sizes (§7.5)
    weights = _weights(config, raw.positions)
    budgets = _budgets(config.total_usd, weights)
    lot = meta.lot_size
    rungs: list[LadderRung] = []
    with exact_context():  # whole lots: any rounding here would be a bug, so it raises
        for i in range(n):
            unit = prices[i] * lot
            lots = budgets[i] // unit
            size = lots * lot
            notional = size * prices[i]  # never more than the budget
            below_min_size = size == 0 or size < meta.min_size
            rungs.append(
                LadderRung(
                    index=i,
                    position=raw.positions[i],
                    weight=weights[i],
                    price=prices[i],
                    tp_price=tps[i],
                    budget=budgets[i],
                    size=size,
                    notional=notional,
                    below_min_size=below_min_size,
                    below_min_notional=notional < meta.min_notional,
                )
            )

    # --- 9a, 9b, 9c: per rung, in rung order
    collide_field = "bins" if config.grid_type == "bin" else "ladder"
    for rung in rungs:
        i = rung.index
        if i >= 1 and rung.price <= rungs[i - 1].price:
            issues.append(
                _issue(
                    "rung_prices_collide",
                    "error",
                    collide_field,
                    f"Rungs {i} and {i + 1} both round to {canon(rung.price)}: they are closer "
                    f"than one price step of {symbol}.",
                    rung=i,
                )
            )
        if rung.below_min_size:
            issues.append(
                _issue(
                    "rung_below_min_size",
                    "error",
                    "capital",
                    f"Rung {i + 1} at {canon(rung.price)} gets {canon(rung.size)} {meta.base}, "
                    f"below the minimum order size of {canon(meta.min_size)} {meta.base} on "
                    f"{symbol}.",
                    rung=i,
                )
            )
        elif rung.below_min_notional:
            issues.append(
                _issue(
                    "rung_below_min_notional",
                    "error",
                    "capital",
                    # Rounded DOWN: a $9.9984 order must not print as "$10.00" next to a
                    # $10 minimum.
                    f"Rung {i + 1} at {canon(rung.price)} would be a "
                    f"${fixed2_down(rung.notional)} order, below the minimum order value of "
                    f"${canon(meta.min_notional)} on {symbol}.",
                    rung=i,
                )
            )

    # --- 10. max position below the total size
    risk = config.risk
    if risk.max_position_usd is not None and risk.max_position_usd < config.total_usd:
        mp = fixed2(risk.max_position_usd)
        issues.append(
            _issue(
                "max_position_below_total",
                "warning",
                "risk.max_position_usd",
                f"Max position (${mp}) is below the total size (${fixed2(config.total_usd)}): "
                f"the grid stops buying once it holds ${mp}.",
            )
        )

    # --- 11. the venue's open-order cap for the account tier (Lighter, §2.4)
    if venue_order_cap is not None and (
        risk.max_open_orders is None or risk.max_open_orders > venue_order_cap
    ):
        issues.append(
            _issue(
                "venue_order_cap",
                "warning",
                "risk.max_open_orders",
                f"{venue_name} allows at most {venue_order_cap} open orders per market on your "
                f"account tier: at most {venue_order_cap} rungs and take-profits can rest at "
                "once.",
            )
        )

    # --- 12, 13. the take-profit must cover the maker fee on the buy AND on the sell. An
    # error here blocks Save; the Phase 4 runner must also refuse to arm such a grid, checking
    # again with the account's fee at that moment (the tier, or the keys' real fee from Phase 5).
    round_trip_fee: Decimal | None = None
    net_take_profit: Decimal | None = None
    tp_text = canon(config.take_profit_bps)
    if maker_fee is None:
        # Never read an unknown fee as zero (D-060): say what cannot be checked.
        issues.append(
            _issue(
                "fees_unknown",
                "warning",
                "take_profit_bps",
                f"{venue_name} does not publish your maker fee without API keys, so the "
                f"preview cannot check that the {tp_text} bps take-profit covers it on both "
                "the buy and the sell: keep the take-profit above twice your maker fee.",
            )
        )
    else:
        fb = maker_fee * BPS  # one side's fee, in bps of that side's price
        fs = fb * tf  # the sell's fee in bps of the BUY price: the sell is tf x the buy
        round_trip_fee = fb + fs
        net_take_profit = config.take_profit_bps - round_trip_fee
        if net_take_profit <= 0:
            fees_text = canon(q(round_trip_fee, 2, CEILING))
            issues.append(
                _issue(
                    "take_profit_below_fees",
                    "error",
                    "take_profit_bps",
                    f"A {tp_text} bps take-profit does not cover the maker fee on {symbol}: "
                    f"{canon(fb)} bps on the buy and again on the sell, about {fees_text} bps "
                    "a cycle, so every completed cycle would lose money. Raise the take-profit "
                    f"above {fees_text} bps.",
                )
            )

    return Ladder(
        **common,
        issues=tuple(issues),
        stopped=False,
        range_lo=raw.range_lo,
        range_hi=raw.range_hi,
        gap=raw.gap,
        rungs=tuple(rungs),
        round_trip_fee=round_trip_fee,
        net_take_profit=net_take_profit,
    )


# =========================================================================== the preview


@dataclass(frozen=True)
class _Resting:
    indexes: frozenset[int]
    count: int
    held: Decimal  # H: the order value of the rungs that rest


def _resting(
    ladder: Ladder, book: BookSnapshot | None, ref: Decimal, below: Sequence[int]
) -> _Resting:
    """The resting rule (§7.8, D-083): which bids could be on the book right now.

    Bids strictly below the reference price, nearest it first; each must clear the venue's
    minimums, sit below the best ask minus the post-only cushion and inside the activation
    band. The walk stops at the order cap or when max position would be exceeded. The Phase 4
    runner rests its bids by this same function, so the preview never promises more."""
    risk = ladder.config.risk
    ask = book.asks[0][0] if book is not None and book.asks else ref
    c = risk.post_only_cushion_bps / BPS
    m = ONE - c
    ask_cap = ask * m
    floor_price: Decimal | None = None
    if risk.activation_band_bps is not None:
        bb = risk.activation_band_bps / BPS
        m2 = ONE - bb
        floor_price = ref * m2
    cap = ladder.rest_cap
    max_position = risk.max_position_usd
    rests: set[int] = set()
    count = 0
    held = ZERO
    for i in reversed(below):  # highest index first: nearest the price
        rung = ladder.rungs[i]
        if rung.below_min_size or rung.below_min_notional:
            continue  # the order gate would refuse it
        if not rung.price < ask_cap:
            continue  # a post-only bid there could cross the book
        if floor_price is not None and rung.price < floor_price:
            continue  # outside the activation band: waits until price comes closer
        if cap is not None and count >= cap:
            break
        if max_position is not None and (held + rung.notional) > max_position:
            break
        rests.add(i)
        count += 1
        held = held + rung.notional
    return _Resting(frozenset(rests), count, held)


def _stopped_result(ladder: Ladder, ref: Decimal | None) -> PreviewResult:
    total = ladder.config.total_usd
    return PreviewResult(
        ref_price=None if ref is None else canon(ref),
        in_range=None,
        ladder=PreviewLadder(
            rungs=0,
            range_min=None,
            range_max=None,
            gap_bps=None,
            gap_min_bps=None,
            gap_max_bps=None,
            rest_cap=ladder.rest_cap,
        ),
        rungs=(),
        stats=PreviewStats(
            avg_cost_if_filled=None,
            avg_to_current_price=None,
            committed_now_usd=None,
            can_rest_now=0,
            resting_now_usd="0",
            waiting_usd=canon(total),
            per_rung_usd_min=None,
            per_rung_usd_max=None,
            per_rung_size_min=None,
            per_rung_size_max=None,
            position_if_filled=None,
            cost_if_filled_usd=None,
            unallocated_usd=None,
            avg_entry=None,
            exit_price=None,
            exit_slippage_bps=None,
            engine_assumed_slippage_bps=canon(ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS),
            book_can_absorb_pct=None,
            book_fully_absorbs=None,
            book_levels=None,
            round_trip_fee_bps=None,
            net_take_profit_bps=None,
        ),
        issues=ladder.issues,
        advanced_set_count=ladder.advanced_set_count,
        debug=PreviewDebug(positions=(), weights=()),
    )


@dataclass(frozen=True)
class _ExitWalk:
    levels: int
    fully_absorbs: bool
    absorb_pct: Decimal  # Q(pct, 2, DOWN)
    # When the bids do not take the whole position (fully_absorbs False), the two below cover
    # only the part they take: the exit price is then an UPPER bound for a full exit and the
    # slippage a LOWER bound (the rest would sell below every visible bid).
    exit_price: Decimal  # Q(vwap, dp(tick), DOWN)
    slippage_bps: Decimal | None  # Q(sb, 2, CEILING); None without a reference price


def _exit_walk(
    bids: Sequence[tuple[Decimal, Decimal]], position: Decimal, ref: Decimal | None, tick_dp: int
) -> _ExitWalk:
    """Sell the whole position-if-filled into the bids, best first, at most 50 levels (§7.9,
    D-084). Every rounding leans against the operator: exit price down, slippage up, the
    absorbed share down.

    When the visible bids cannot take the whole position, the exit price and slippage are
    those of the part they do take: bounds, not the cost of a full exit (the rest would sell
    below every visible bid). The book_too_thin warning says so, and exit_slippage_high still
    fires correctly on a lower bound above 30 bps."""
    levels = bids[:BOOK_DEPTH_MAX]
    rem = position
    proceeds = ZERO
    for price, size in levels:
        if rem == 0:
            break
        take = min(rem, size)
        pv = take * price
        proceeds = proceeds + pv
        rem = rem - take
    absorbed = position - rem
    fa = absorbed / position
    pct = fa * HUNDRED
    vwap = proceeds / absorbed
    slippage: Decimal | None = None
    if ref is not None:
        diff = ref - vwap
        fr = diff / ref
        sb = fr * BPS
        slippage = q(sb, 2, CEILING)
    return _ExitWalk(
        levels=len(levels),
        fully_absorbs=rem == 0,
        absorb_pct=q(pct, 2, DOWN),
        exit_price=q(vwap, tick_dp, DOWN),
        slippage_bps=slippage,
    )


def preview_from_ladder(
    ladder: Ladder, book: BookSnapshot | None, ticker: TickerPrices | None
) -> PreviewResult:
    """The preview of a built ladder against a book and a ticker (§7.7 to §7.11)."""
    with grid_context():
        return _preview(ladder, book, ticker)


def _preview(
    ladder: Ladder, book: BookSnapshot | None, ticker: TickerPrices | None
) -> PreviewResult:
    ref = reference_price(book, ticker)
    if ladder.stopped:
        return _stopped_result(ladder, ref)
    config, meta, rungs = ladder.config, ladder.meta, ladder.rungs
    range_lo = _present(ladder.range_lo, "the ladder's range")
    range_hi = _present(ladder.range_hi, "the ladder's range")
    gap = _present(ladder.gap, "the ladder's gap")
    tick_dp = step_decimals(meta.tick_size)
    total = config.total_usd

    # --- §7.7 in range, and the rungs strictly below the price
    in_range: bool | None = None
    below: list[int] = []
    if ref is not None:
        in_range = range_lo <= ref and ref <= range_hi
        if in_range:
            below = [rung.index for rung in rungs if rung.price < ref]

    # --- §7.8 the resting rule (nothing rests while price is outside the range)
    if in_range and ref is not None:
        resting = _resting(ladder, book, ref, below)
    else:
        resting = _Resting(frozenset(), 0, ZERO)

    # --- §7.9 stats
    sizes = [rung.size for rung in rungs]
    notionals = [rung.notional for rung in rungs]
    p_all = _sum(sizes)
    c_all = _sum(notionals)
    p_below = _sum([rungs[i].size for i in below])
    c_below = _sum([rungs[i].notional for i in below])

    gaps: list[Decimal] = []
    for j in range(1, len(rungs)):
        qj = rungs[j].price / rungs[j - 1].price
        q1 = qj - ONE
        gaps.append(q1 * BPS)

    avg_cost = None if p_all == 0 else canon(q(c_all / p_all, tick_dp, HALF_EVEN))
    avg_below = (
        None if not below or p_below == 0 else canon(q(c_below / p_below, tick_dp, HALF_EVEN))
    )
    held_2dp = q(resting.held, 2, HALF_EVEN)

    walk: _ExitWalk | None = None
    if book is not None and book.bids and p_all != 0:
        walk = _exit_walk(book.bids, p_all, ref, tick_dp)

    stats = PreviewStats(
        avg_cost_if_filled=avg_cost,
        avg_to_current_price=avg_below,
        committed_now_usd=None if not below else canon(q(c_below, 2, HALF_EVEN)),
        can_rest_now=resting.count,
        resting_now_usd=canon(held_2dp),
        waiting_usd=canon(total - held_2dp),
        # Rounded DOWN, so a rung below a $10 minimum never shows as "$10" here.
        per_rung_usd_min=canon(q(min(notionals), 2, DOWN)),
        per_rung_usd_max=canon(q(max(notionals), 2, HALF_EVEN)),
        per_rung_size_min=canon(min(sizes)),
        per_rung_size_max=canon(max(sizes)),
        position_if_filled=canon(p_all),
        cost_if_filled_usd=canon(q(c_all, 2, HALF_EVEN)),
        unallocated_usd=canon(q(total - c_all, 2, HALF_EVEN)),
        avg_entry=avg_cost,
        exit_price=None if walk is None else canon(walk.exit_price),
        exit_slippage_bps=(
            None if walk is None or walk.slippage_bps is None else canon(walk.slippage_bps)
        ),
        engine_assumed_slippage_bps=canon(ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS),
        book_can_absorb_pct=None if walk is None else canon(walk.absorb_pct),
        book_fully_absorbs=None if walk is None else walk.fully_absorbs,
        book_levels=None if walk is None else walk.levels,
        # Rounded against the operator: the fees up, what is left of the take-profit down.
        round_trip_fee_bps=(
            None if ladder.round_trip_fee is None else canon(q(ladder.round_trip_fee, 2, CEILING))
        ),
        net_take_profit_bps=(
            None if ladder.net_take_profit is None else canon(q(ladder.net_take_profit, 2, FLOOR))
        ),
    )

    # --- §7.10 the market warnings, after the ladder's issues
    issues = list(ladder.issues)
    symbol = config.symbol
    if ref is None:
        issues.append(
            _issue(
                "no_price",
                "warning",
                "market",
                f"There is no current price for {symbol} yet, so the preview cannot place "
                "anything against the market.",
            )
        )
    if in_range is False and ref is not None:
        issues.append(
            _issue(
                "price_outside_range",
                "warning",
                "bins" if config.grid_type == "bin" else "range",
                f"Price ({canon(q(ref, tick_dp, HALF_EVEN))}) is outside your range, so the "
                "grid will rest nothing until it comes back inside.",
            )
        )
    if book is None or not book.bids:
        issues.append(
            _issue(
                "no_book",
                "warning",
                "market",
                f"There is no order book for {symbol} yet, so exit slippage and book depth "
                "are not shown.",
            )
        )
    if walk is not None and not walk.fully_absorbs:
        issues.append(
            _issue(
                "book_too_thin",
                "warning",
                "market",
                # The exit price and slippage next to it cover only the absorbed part; a
                # beginner must not read them as the cost of a full exit.
                f"The top {walk.levels} bids absorb only {canon(walk.absorb_pct)}% of the full "
                "position: the exit price and slippage shown cover only that part, and the rest "
                "would sell below every visible bid, so a full exit costs more.",
            )
        )
    if (
        walk is not None
        and walk.slippage_bps is not None
        and walk.slippage_bps > ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS
    ):
        issues.append(
            _issue(
                "exit_slippage_high",
                "warning",
                "market",
                f"Selling the full position into the current book would cost about "
                f"{canon(walk.slippage_bps)} bps, more than the 30 bps the engine assumes.",
            )
        )

    return PreviewResult(
        ref_price=None if ref is None else canon(ref),
        in_range=in_range,
        ladder=PreviewLadder(
            rungs=len(rungs),
            range_min=canon(range_lo),
            range_max=canon(range_hi),
            gap_bps=canon(q(gap, 2, HALF_EVEN)),
            gap_min_bps=canon(q(min(gaps), 2, HALF_EVEN)),
            gap_max_bps=canon(q(max(gaps), 2, HALF_EVEN)),
            rest_cap=ladder.rest_cap,
        ),
        rungs=tuple(
            RungPreview(
                index=rung.index,
                price=canon(rung.price),
                tp_price=canon(rung.tp_price),
                budget_usd=canon(rung.budget),
                size=canon(rung.size),
                notional_usd=canon(rung.notional),
                status="resting" if rung.index in resting.indexes else "waiting",
                below_min_size=rung.below_min_size,
                below_min_notional=rung.below_min_notional,
            )
            for rung in rungs
        ),
        stats=stats,
        issues=tuple(issues),
        advanced_set_count=ladder.advanced_set_count,
        debug=PreviewDebug(
            positions=tuple(canon(rung.position) for rung in rungs),
            weights=tuple(canon(rung.weight) for rung in rungs),
        ),
    )


def preview_grid(config: GridConfig, market: MarketContext) -> PreviewResult:
    """The whole preview: ``preview_from_ladder(build_ladder(...), book, ticker)``."""
    ladder = build_ladder(config, market.meta, market.venue_order_cap, market.maker_fee)
    return preview_from_ladder(ladder, market.book, market.ticker)
