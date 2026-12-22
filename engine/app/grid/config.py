"""``GridConfig``, schema version 1: everything one grid needs (Phase 3 contract §6).

The same JSON travels everywhere: the editor's draft, the save request, the ``grids.config``
column and the golden vectors. Rules:

- every key is always present (``null`` where unused) and unknown keys are refused;
- decimals are JSON strings ("500", "10.5"): JSON floats are refused, because a float has
  already lost digits by the time we see it (``GridDecimal``);
- integers and booleans are strict: ``true``, ``5.0`` and ``"5"`` are not the integer 5;
- the models are frozen; build a new one to change a value.

The browser enforces the same rules on its draft (``validateDraft`` in
``web/src/lib/grid/``) with friendlier messages; here pydantic's own wording is used.
Signals and adaptation are stored now and acted on from Phase 9.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StrictBool,
    StrictInt,
    model_validator,
)

from app.domain.enums import MarketType, Timeframe, VenueId
from app.domain.symbols import normalize_symbol, parse_symbol
from app.domain.types import (
    MSG_DECIMAL_OUT_OF_RANGE,
    decimal_to_plain_str,
    decimal_within_bounds,
    reject_float_and_bool,
)

__all__ = [
    "ADVANCED_FIELDS",
    "MAX_RANGE_RATIO",
    "MAX_RUNGS",
    "MIN_RUNGS",
    "SCHEMA_VERSION",
    "AtrIndicator",
    "EmaIndicator",
    "GridAdaptation",
    "GridBins",
    "GridCapital",
    "GridConfig",
    "GridDecimal",
    "GridDynamic",
    "GridLadder",
    "GridModel",
    "GridRange",
    "GridRisk",
    "GridSignals",
    "Indicator",
    "RegimeIndicator",
    "RsiIndicator",
    "advanced_set_count",
]

SCHEMA_VERSION = 1
MIN_RUNGS = 2  # rungs (and bins) per grid
MAX_RUNGS = 500
MAX_RANGE_RATIO = 20  # the top of a range is at most 20 times its bottom
MAX_INDICATORS = 8
# Prices: 1E-12 to 1E+12, at most 20 significant digits.
MIN_PRICE = Decimal("1E-12")
MAX_PRICE = Decimal("1E+12")
MAX_PRICE_DIGITS = 20
# Bin numbers.
MIN_BIN_INDEX = -100000
MAX_BIN_INDEX = 100000

# The one account that exists until per-grid sub-accounts arrive (Phase 5).
MAIN_ACCOUNT = "main"
MSG_ACCOUNT = "Only the main account exists until Phase 5."
MSG_NOT_THIS_TYPE = "This setting does not apply to this grid type."


# --------------------------------------------------------------------------- field checks
# Digits are counted from the Decimal's own coefficient, not with normalize(): normalize()
# rounds to the CURRENT context's precision (28 digits by default), which would quietly
# shorten a long input before it is checked.


def _coefficient(value: Decimal) -> tuple[str, int]:
    """(the coefficient's digits without trailing zeros, the exponent of its last digit)."""
    _sign, digits, exponent = value.as_tuple()
    text = "".join(str(d) for d in digits)
    stripped = text.rstrip("0")
    return stripped, int(exponent) + (len(text) - len(stripped))


def decimal_places(value: Decimal) -> int:
    """Decimals once trailing zeros are dropped: '10.50' -> 1, '500' -> 0, '1E+2' -> 0."""
    stripped, exponent = _coefficient(value)
    return 0 if not stripped else max(0, -exponent)


def significant_digits(value: Decimal) -> int:
    """Significant digits once trailing zeros are dropped: '110.30' -> 4, '100' -> 1."""
    stripped, _exponent = _coefficient(value)
    return len(stripped)


def _require_two_decimals(value: Decimal) -> Decimal:
    if decimal_places(value) > 2:
        raise ValueError("use at most 2 decimals")
    return value


def _require_price(value: Decimal) -> Decimal:
    if not MIN_PRICE <= value <= MAX_PRICE:
        raise ValueError("a price must be from 0.000000000001 to 1000000000000")
    if significant_digits(value) > MAX_PRICE_DIGITS:
        raise ValueError(f"a price may have at most {MAX_PRICE_DIGITS} significant digits")
    return value


def _main_account(value: str) -> str:
    if value != MAIN_ACCOUNT:
        raise ValueError(MSG_ACCOUNT)
    return value


def _bound_grid_decimal(value: Decimal) -> Decimal:
    if not decimal_within_bounds(value):
        raise ValueError(f"decimal {MSG_DECIMAL_OUT_OF_RANGE}")
    return value


# --------------------------------------------------------------------------- field types

# Every grid decimal: a plain-notation string on the wire, JSON floats refused, the usual digit
# and exponent limits. Unlike DecimalStr it skips the "built from a float" fingerprint
# (looks_float_derived), which would refuse a typed price such as 1.000003814697265625 (an
# exact binary fraction, 19 digits) that the contract allows and the browser accepts. Nothing
# is lost: JSON floats never get this far, and every field below has a rule that a float's
# long binary expansion breaks (prices: at most 20 significant digits, where Decimal(110.3) has
# 49; the others: at most 2 decimals). Whatever passes is exactly the number it shows.
GridDecimal = Annotated[
    Decimal,
    BeforeValidator(reject_float_and_bool),
    AfterValidator(_bound_grid_decimal),
    PlainSerializer(decimal_to_plain_str, return_type=str, when_used="json"),
]

# "Bps..." / "Usd..." are decimal strings with at most 2 decimals; the others are strict
# JSON integers. Each name says its inclusive range.

Price = Annotated[GridDecimal, AfterValidator(_require_price)]
AccountLabel = Annotated[str, AfterValidator(_main_account)]
SymbolText = Annotated[str, AfterValidator(normalize_symbol)]  # must parse; canonical spelling

Bps0To1000 = Annotated[
    GridDecimal, Field(ge=Decimal("0"), le=Decimal("1000")), AfterValidator(_require_two_decimals)
]
Bps0To5000 = Annotated[
    GridDecimal, Field(ge=Decimal("0"), le=Decimal("5000")), AfterValidator(_require_two_decimals)
]
BpsCentTo5000 = Annotated[
    GridDecimal,
    Field(ge=Decimal("0.01"), le=Decimal("5000")),
    AfterValidator(_require_two_decimals),
]
BpsCentTo10000 = Annotated[
    GridDecimal,
    Field(ge=Decimal("0.01"), le=Decimal("10000")),
    AfterValidator(_require_two_decimals),
]
Usd1To10M = Annotated[
    GridDecimal,
    Field(ge=Decimal("1"), le=Decimal("10000000")),
    AfterValidator(_require_two_decimals),
]

SchemaVersion = Annotated[StrictInt, Field(ge=SCHEMA_VERSION, le=SCHEMA_VERSION)]
Leverage = Annotated[StrictInt, Field(ge=1, le=100)]
RungCount = Annotated[StrictInt, Field(ge=MIN_RUNGS, le=MAX_RUNGS)]
Placement = Annotated[StrictInt, Field(ge=-100, le=100)]  # packed low .. even .. packed high
Weighting = Annotated[StrictInt, Field(ge=-100, le=100)]  # toward the bottom .. even .. top
Percent = Annotated[StrictInt, Field(ge=0, le=100)]
BinStep = Annotated[StrictInt, Field(ge=1, le=1000)]
BinIndex = Annotated[StrictInt, Field(ge=MIN_BIN_INDEX, le=MAX_BIN_INDEX)]
Seconds0To86400 = Annotated[StrictInt, Field(ge=0, le=86400)]
ScheduleMinutes = Annotated[StrictInt, Field(ge=5, le=10080)]
RebalancesPerDay = Annotated[StrictInt, Field(ge=1, le=100)]
OpenOrders = Annotated[StrictInt, Field(ge=1, le=1000)]
EmaFast = Annotated[StrictInt, Field(ge=2, le=400)]
EmaSlow = Annotated[StrictInt, Field(ge=3, le=500)]
Period = Annotated[StrictInt, Field(ge=2, le=100)]
RsiLevel = Annotated[StrictInt, Field(ge=1, le=99)]
Lookback = Annotated[StrictInt, Field(ge=10, le=1000)]


class GridModel(BaseModel):
    """Base of every grid model: immutable, strict about unknown keys, no NaN/Infinity."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


# --------------------------------------------------------------------------- parts


class GridRange(GridModel):
    """The price band of a static or dynamic grid: its lowest and highest rung."""

    min_price: Price
    max_price: Price

    @model_validator(mode="after")
    def _ordered_and_not_too_wide(self) -> Self:
        if not self.min_price < self.max_price:
            raise ValueError("The minimum price must be below the maximum price.")
        # Exact: a price has at most 20 digits, so this product needs at most 22.
        if self.max_price > self.min_price * MAX_RANGE_RATIO:
            raise ValueError("The maximum price may be at most 20 times the minimum price.")
        return self


class GridBins(GridModel):
    """A bin ladder (like Meteora DLMM): bin k sits at anchor x (1 + step)^k, for k = lo..hi."""

    anchor_price: Price  # the price of bin 0
    bin_step_bps: BinStep
    lo: BinIndex
    hi: BinIndex

    @model_validator(mode="after")
    def _bin_count(self) -> Self:
        if not (self.lo <= self.hi and MIN_RUNGS <= self.hi - self.lo + 1 <= MAX_RUNGS):
            raise ValueError("A bin ladder needs 2 to 500 bins, between -100000 and 100000.")
        return self


class GridDynamic(GridModel):
    """How a dynamic grid moves its range (stored now, acted on from Phase 4)."""

    mode: Literal["trailing", "rebalance_on_exit", "schedule"]
    trailing_trigger_bps: Bps0To5000
    exit_grace_seconds: Seconds0To86400
    schedule_minutes: ScheduleMinutes
    schedule_min_move_bps: Bps0To5000
    cooldown_seconds: Seconds0To86400
    max_rebalances_per_day: RebalancesPerDay


class GridLadder(GridModel):
    """How the rungs are spread. Which fields apply depends on the grid type and the spacing;
    ``GridConfig`` checks that combination."""

    rungs: RungCount | None  # auto spacing (static, dynamic); null otherwise
    spacing: Literal["auto", "manual"]
    spacing_bps: BpsCentTo5000 | None  # manual spacing only; null otherwise
    placement: Placement  # must be 0 with manual spacing and for bin grids


class GridCapital(GridModel):
    """How the total size is spread over the rungs (the DLMM-style liquidity shape)."""

    shape: Literal["spot", "curve", "bid_ask"]
    weighting: Weighting
    concentration: Percent  # wide .. focused .. tight; no effect on spot


class EmaIndicator(GridModel):
    kind: Literal["ema"]
    timeframe: Timeframe | None  # null = signals.timeframe (the same for every indicator)
    fast: EmaFast
    slow: EmaSlow

    @model_validator(mode="after")
    def _fast_below_slow(self) -> Self:
        if not self.fast < self.slow:
            raise ValueError("The fast EMA must be shorter than the slow EMA.")
        return self


class RsiIndicator(GridModel):
    kind: Literal["rsi"]
    timeframe: Timeframe | None
    period: Period
    bullish_above: RsiLevel


class AtrIndicator(GridModel):
    kind: Literal["atr"]
    timeframe: Timeframe | None
    period: Period


class RegimeIndicator(GridModel):
    kind: Literal["regime"]
    timeframe: Timeframe | None
    lookback: Lookback


Indicator = Annotated[
    EmaIndicator | RsiIndicator | AtrIndicator | RegimeIndicator, Field(discriminator="kind")
]


class GridSignals(GridModel):
    """Trend and momentum gates (stored now, acted on from Phase 9)."""

    when_not_bullish: Literal["pause_buys", "ignore"]
    timeframe: Timeframe
    agreement: Literal["any", "majority", "all"]
    follow_regime: StrictBool
    # A tuple, like every collection on a frozen model: a list could be edited in place.
    indicators: Annotated[tuple[Indicator, ...], Field(max_length=MAX_INDICATORS)]


class GridAdaptation(GridModel):
    """Let volatility and the regime reshape the grid (stored now, acted on from Phase 9)."""

    enabled: StrictBool
    spacing_from_volatility: Percent
    spacing_from_regime: Percent
    capital_from_regime: Percent
    weighting_from_momentum: Percent
    take_profit_from_regime: Percent


class GridRisk(GridModel):
    """Per-grid risk limits. The preview uses max position, max open orders, the activation
    band and the post-only cushion; the stop loss and park-far-exits act from Phase 4."""

    stop_loss_bps: BpsCentTo5000 | None  # measured below the lowest rung
    max_position_usd: Usd1To10M | None
    max_open_orders: OpenOrders | None
    activation_band_bps: BpsCentTo10000 | None
    post_only_cushion_bps: Bps0To1000
    park_far_exits_bps: BpsCentTo10000 | None  # null = the engine default (Phase 4)


# --------------------------------------------------------------------------- the config


class GridConfig(GridModel):
    """One grid's complete settings (schema version 1)."""

    schema_version: SchemaVersion
    venue: VenueId
    account: AccountLabel
    symbol: SymbolText
    market_type: MarketType
    leverage: Leverage  # a market's own maximum is checked by the maths (leverage_too_high)
    grid_type: Literal["static", "dynamic", "bin"]
    range: GridRange | None
    bins: GridBins | None
    dynamic: GridDynamic | None
    ladder: GridLadder
    take_profit_bps: BpsCentTo5000
    total_usd: Usd1To10M
    capital: GridCapital
    signals: GridSignals
    adaptation: GridAdaptation
    risk: GridRisk

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        """The cross-field rules of §6.2: the parts a grid type needs, and only those."""
        if parse_symbol(self.symbol).market_type != self.market_type:
            raise ValueError(f"{self.symbol} is not a {self.market_type.value} market.")
        if self.market_type == MarketType.SPOT and self.leverage != 1:
            raise ValueError("Spot grids use no leverage (1x).")
        ladder = self.ladder
        if self.grid_type == "bin":
            # A bin ladder takes its prices and its rung count from its bins.
            if self.range is not None or self.bins is None:
                raise ValueError(f"{MSG_NOT_THIS_TYPE} (a bin grid has bins and no range)")
            if (
                ladder.spacing != "auto"
                or ladder.rungs is not None
                or ladder.spacing_bps is not None
                or ladder.placement != 0
            ):
                raise ValueError(
                    f"{MSG_NOT_THIS_TYPE} (a bin grid's ladder is rungs null, spacing auto, "
                    "spacing_bps null, placement 0)"
                )
        else:
            if self.range is None or self.bins is not None:
                raise ValueError(f"{MSG_NOT_THIS_TYPE} (a {self.grid_type} grid has a range)")
            if ladder.spacing == "auto":
                if ladder.rungs is None or ladder.spacing_bps is not None:
                    raise ValueError(
                        f"{MSG_NOT_THIS_TYPE} (auto spacing needs rungs and no spacing_bps)"
                    )
            elif ladder.rungs is not None or ladder.spacing_bps is None or ladder.placement != 0:
                raise ValueError(
                    f"{MSG_NOT_THIS_TYPE} (manual spacing needs spacing_bps, no rungs and "
                    "placement 0)"
                )
        if (self.grid_type == "dynamic") != (self.dynamic is not None):
            raise ValueError(f"{MSG_NOT_THIS_TYPE} (only a dynamic grid has dynamic settings)")
        return self


# --------------------------------------------------------------------------- "N set"

# The settings most grids leave alone, in the editor's order, with their defaults (§6.4).
# The editor shows "{N} set" next to Advanced: how many of these differ from the default.
ADVANCED_FIELDS: tuple[tuple[str, object], ...] = (
    ("ladder.spacing", "auto"),
    ("ladder.placement", 0),
    ("capital.shape", "spot"),
    ("capital.weighting", 0),
    ("capital.concentration", 0),
    ("signals.when_not_bullish", "pause_buys"),
    ("signals.timeframe", "1h"),
    ("signals.agreement", "majority"),
    ("signals.follow_regime", False),
    ("signals.indicators", ()),
    ("adaptation.enabled", False),
    ("adaptation.spacing_from_volatility", 0),
    ("adaptation.spacing_from_regime", 0),
    ("adaptation.capital_from_regime", 0),
    ("adaptation.weighting_from_momentum", 0),
    ("adaptation.take_profit_from_regime", 0),
    ("risk.stop_loss_bps", None),
    ("risk.max_position_usd", None),
    ("risk.max_open_orders", None),
    ("risk.activation_band_bps", Decimal("500")),
    ("risk.post_only_cushion_bps", Decimal("1")),
    ("risk.park_far_exits_bps", None),
)


def _read_path(config: GridConfig, path: str) -> object:
    value: Any = config
    for part in path.split("."):
        value = getattr(value, part)
    return value


def _differs(value: object, default: object) -> bool:
    """One advanced setting differs from its default (§6.4)."""
    if value is None or default is None:
        return (value is None) != (default is None)  # null differs from any value
    if isinstance(value, tuple):
        return len(value) > 0  # the indicator list counts once when it is not empty
    # Decimals compare by value ("500.0" equals "500"); enums equal their text ("1h").
    return value != default


def advanced_set_count(config: GridConfig) -> int:
    """How many of ``ADVANCED_FIELDS`` differ from their default (the editor's "N set")."""
    return sum(
        1 for path, default in ADVANCED_FIELDS if _differs(_read_path(config, path), default)
    )
