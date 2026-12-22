"""Shared Pydantic models: the one vocabulary every venue adapter translates into.

All models are frozen (immutable) and reject unknown fields. To "change" one, make a
validated copy with ``evolve``:
``order.evolve(state=OrderState.FILLED, filled_size=order.size)``.
Pydantic's own ``model_copy(update=...)`` skips EVERY validator (types, ranges, unknown field
names, the consistency rules below), so on these models it is routed through ``evolve`` too,
and the deprecated pydantic-v1 ``copy(update=...)`` is disabled outright.

"Frozen" only blocks assigning a field. A list inside a model could still be edited in place
(``book.bids.insert(...)``) without any validator running again, so every collection field
on these models is a TUPLE (pydantic accepts a list as input and stores a tuple).

Conventions:
- money, prices and sizes are ``DecimalStr`` (Decimal in Python, string in JSON); the trading
  models (``OrderRequest``, ``Order``, ``Fill``, ``Position``, ``Balance``) use
  ``ExactDecimalStr``, the same without the float fingerprint (D-105);
- timestamps are ``UtcDatetime`` (aware UTC, "...123Z" in JSON);
- every ``symbol`` is canonical (``SOL-PERP`` / ``SOL-USDC-PERP`` / ``LIT/USDC``), normalised
  on input, and must be able to exist on the model's venue (no aliases, D-055);
- asset codes (``base``, ``quote``, ``fee_asset``, ``Balance.asset``) are uppercased;
- ``account`` is OUR account label ("main", "grid-sol"), never a venue identifier.

The validators reject self-contradictory data (a limit order without a price, a "filled"
order with nothing filled, ...). Adapters must normalise venue quirks BEFORE building a model
(for example Binance reports price "0" for market orders: that becomes ``None``), and the
Phase 5 reconciliation loop must catch a per-order ``ValidationError`` and report it as a
mismatch instead of crashing.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.domain.enums import (
    Liquidity,
    MarketType,
    OrderState,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
    VenueId,
)
from app.domain.funding import FUNDING_UNIT_CONFIRMED
from app.domain.symbols import (
    check_venue_symbol,
    normalize_asset,
    normalize_symbol,
    parse_symbol,
    perp_settle_coin,
)
from app.domain.types import DecimalStr, ExactDecimalStr, UtcDatetime, decimal_to_plain_str

# --- Field aliases (keep the model definitions short and readable) ---
D = DecimalStr
T = UtcDatetime
PositiveDecimal = Annotated[DecimalStr, Field(gt=0)]
NonNegativeDecimal = Annotated[DecimalStr, Field(ge=0)]
# The trading models' money fields (Phase 4 contract §5.1, D-105): the same bounds and wire
# format, without the float fingerprint. These models only ever hold values the engine computed
# itself (a quantized average, a sum of lots) or parsed from a venue's own text, and an exact
# Decimal result can look like a float to the fingerprint. Every other model keeps DecimalStr.
ExactPositive = Annotated[ExactDecimalStr, Field(gt=0)]
ExactNonNegative = Annotated[ExactDecimalStr, Field(ge=0)]
SymbolStr = Annotated[str, AfterValidator(normalize_symbol)]
AssetStr = Annotated[str, AfterValidator(normalize_asset)]  # "sol" -> "SOL"

# Our own order IDs (``client_id``): a positive whole number that fits in 48 bits, written as
# decimal digits without leading zeros ("1" ... "281474976710655"). DECISIONS D-041.
# Why a number: the narrowest venue formats are numbers. Lighter's client_order_index is a
# uint48 and RISEx's client_order_id a uint64; a Hyperliquid cloid is 128 bits of hex; OKX
# echoes clOrdId on fills only when it is a positive integer. A number <= 2**48 - 1 maps to
# every one of them REVERSIBLY, without a lookup table that a crash could lose:
#   Lighter client_order_index = n        RISEx client_order_id = str(n)
#   OKX clOrdId = str(n)                  Binance / Bybit = str(n)
#   Hyperliquid cloid = "0x" + format(n, "032x")
# If the mapping were lost, the engine's own resting orders would look foreign after a
# restart, and a grid could place a rung a second time while the first order still rests.
# Phase 4 allocates IDs from a persisted counter per (venue, account) starting at 1 (Lighter
# uses 0 for orders placed in its UI). An order counts as ours only if WE issued its ID; an ID
# that merely parses is not proof (an order typed by hand with client ID "5" parses too).
MAX_CLIENT_ID = 2**48 - 1  # 281474976710655, 15 digits
# Used with fullmatch, so no anchors: Python's "$" would also match before a trailing "\n".
# [0-9], not \d: \d also matches non-ASCII digits ("١٢"), which int() would happily read.
_CLIENT_ID_RE = re.compile(r"[1-9][0-9]{0,14}")


def is_valid_client_id(value: object) -> bool:
    """True when ``value`` is a client ID in the D-041 format: a ``str`` of ASCII digits
    without leading zeros, from 1 to ``MAX_CLIENT_ID``.

    The one definition shared by the ``ClientId`` field and ``money.validate_order``, which
    re-checks requests built with ``model_construct`` (that skips this field's validation).
    """
    return (
        isinstance(value, str)
        and _CLIENT_ID_RE.fullmatch(value) is not None
        and int(value) <= MAX_CLIENT_ID
    )


def _check_client_id(value: str) -> str:
    # The pattern below allows up to 15 digits (10**15 - 1), which is more than 48 bits hold.
    if not is_valid_client_id(value):
        raise ValueError(
            f"client_id must be a whole number from 1 to {MAX_CLIENT_ID} (it must fit in 48 bits)"
        )
    return value


ClientId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,14}$"), AfterValidator(_check_client_id)]
# Our account label (e.g. "main", "grid-sol"); the adapter for that (venue, account) pair
# handles it (DECISIONS D-025). 1-32 of lowercase a-z, 0-9 and "-", starting with a letter or
# digit. A bad label is REJECTED, never silently fixed: lowercase only, so "Main" and "main"
# can never become two accounts, and no spaces, so "main " cannot miss the "main" adapter
# during reconciliation. (venues.base.VenueAdapter checks the same pattern.)
ACCOUNT_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"
AccountStr = Annotated[str, Field(pattern=ACCOUNT_PATTERN)]
# Venue identifiers (order and fill IDs): an empty string is a mapping bug, not an ID.
NonEmptyStr = Annotated[str, Field(min_length=1)]

# Fee sanity bounds, as FRACTIONS of the order value (0.0002 = 2 bps). Venues report fees in
# bps, percent or per-million (docs/venues/risex.md, lighter.md), and OKX uses the opposite
# sign (positive = rebate, docs/venues/okx.md). A value outside these bounds is a unit or sign
# mistake that would silently corrupt every net-edge and PnL number, so it is refused.
# The highest base-tier fee among our venues is about 0.001 (0.1%), and no rebate is anywhere
# near 0.1%. This catches bps and per-million values and most percent slips, not all of them.
MAX_FEE = Decimal("0.005")  # 0.5%
MIN_MAKER_FEE = Decimal("-0.001")  # a rebate of at most 0.1%
MIN_TAKER_FEE = Decimal("0")  # only a maker fee can be a rebate

# Funding-rate sanity bound, as a FRACTION per funding interval (0.0001 = 1 bp). It sits above
# every researched cap (Hyperliquid and RISEx 4%/h, Variational 2%/h, Lighter 0.5%/h), so a
# real rate always passes. Venues publish funding in other units too: Lighter's rate fields
# look like PERCENT per hour (docs/venues/lighter.md, "Funding") and Variational's look
# ANNUALISED (docs/venues/variational.md, Gotcha 2), both unconfirmed. Read as a fraction per
# interval those are 100x and about 1000x too big, and funding-rate arbitrage would chase
# spreads that do not exist. Like the fee bounds, this catches only GROSS slips (an annualised
# 0.1095 or -43.2); a normal-sized percent value (Lighter's -0.0039) still passes. Each
# adapter's get_funding unit and sign must therefore be pinned by a test on a recorded venue
# response (as for fees, D-031), and a rate whose unit is still unconfirmed is display-only
# (DECISIONS D-040).
MAX_FUNDING_RATE = Decimal("0.05")  # 5% per interval


class DomainModel(BaseModel):
    """Base for all shared models: immutable, strict about unknown fields, no NaN/Infinity."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    def evolve(self, **changes: Any) -> Self:
        """A copy with ``changes`` applied, with EVERY validator run again.

        Use this to "change" a model: ``order.evolve(state=OrderState.CANCELLED)``. A typo in
        a field name, a float price or a self-contradictory result raises ValidationError.
        """
        # A Python-mode dump keeps Decimal and datetime values exactly as they are.
        return type(self).model_validate({**self.model_dump(), **changes})

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """Pydantic's copy, except that ``update=`` goes through ``evolve`` (validated).

        Pydantic's version would accept a "filled" order with nothing filled, a float price
        or a misspelled field name without a word. Prefer calling ``evolve`` directly.
        """
        if update:
            return self.evolve(**update)
        return super().model_copy(deep=deep)

    def copy(  # type: ignore[override]
        self,
        *,
        include: Any = None,
        exclude: Any = None,
        update: Any = None,
        deep: bool = False,
    ) -> Self:
        """Disabled. Pydantic's deprecated v1-style ``copy(update=...)`` skips every validator.

        It would return a "filled" order with nothing filled, a float price or an unknown
        field, with only a deprecation warning. Pydantic v1 tutorials still use it, so it is
        refused loudly instead. Use ``evolve(...)``, or ``model_copy()`` for a plain copy.
        """
        raise TypeError(
            f"{type(self).__name__}.copy() is disabled: use evolve(...) (validated) or model_copy()"
        )


class MarketKeyedModel(DomainModel):
    """Base for every model that has both ``venue`` and ``symbol`` (the no-alias rule, D-055).

    ``SOL-USDC-PERP`` parses, but on Hyperliquid or Lighter it would be a second name for
    ``SOL-PERP`` (their default perp already settles in USDC). Two names for one contract would
    let two grids, subscriptions or reconciliation keys point at the same contract without
    knowing about each other, so such a model is refused here, whoever builds it.
    The subclasses declare ``venue`` and ``symbol`` themselves (keeping their field order).
    """

    @model_validator(mode="after")
    def _symbol_exists_on_venue(self) -> Self:
        check_venue_symbol(self.venue, self.symbol)  # type: ignore[attr-defined]
        return self


# --------------------------------------------------------------------------- orders


def check_post_only(order_type: OrderType, post_only: bool, tif: TimeInForce) -> None:
    """The post-only rules, shared by OrderRequest, Order and ``money.validate_order`` (D-015).

    Raises ValueError when the order breaks them.
    """
    # The two ways of saying "post-only" must agree, or the adapter could pick the wrong one.
    if post_only != (tif == TimeInForce.POST_ONLY):
        raise ValueError(
            "post_only=True requires time_in_force='post_only', and "
            "time_in_force='post_only' requires post_only=True"
        )
    # A market order takes liquidity by definition, so it can never be post-only.
    if order_type == OrderType.MARKET and post_only:
        raise ValueError("a market order cannot be post-only")


class OrderRequest(MarketKeyedModel):
    """What a strategy asks an adapter to place. Must pass ``money.validate_order`` first."""

    client_id: ClientId
    venue: VenueId
    account: AccountStr
    symbol: SymbolStr
    side: Side
    order_type: OrderType = OrderType.LIMIT
    price: ExactPositive
    size: ExactPositive
    time_in_force: TimeInForce = TimeInForce.GTC
    post_only: bool = False
    reduce_only: bool = False

    @model_validator(mode="before")
    @classmethod
    def _default_tif_for_post_only(cls, data: Any) -> Any:
        # Convenience: OrderRequest(..., post_only=True) implies time_in_force="post_only".
        if isinstance(data, dict) and data.get("post_only") is True and "time_in_force" not in data:
            return {**data, "time_in_force": TimeInForce.POST_ONLY}
        return data

    @model_validator(mode="after")
    def _post_only_matches_tif(self) -> Self:
        check_post_only(self.order_type, self.post_only, self.time_in_force)
        return self


class Order(MarketKeyedModel):
    """An order as the venue reports it.

    ``client_id`` is set only when the adapter can map the venue's client ID back to one of
    OUR ids. Otherwise it is ``None`` and the order is "foreign": placed by hand in the venue
    UI, by another bot, or by the venue itself (e.g. Binance "autoclose-..."). The venue is
    the truth during reconciliation, so foreign orders must still be representable;
    reconciliation reports them as mismatches and never drops them.
    """

    client_id: ClientId | None = None
    venue: VenueId
    account: AccountStr
    symbol: SymbolStr
    side: Side
    order_type: OrderType
    time_in_force: TimeInForce
    price: ExactPositive | None  # required for limit orders; market orders may omit it
    size: ExactPositive
    filled_size: ExactNonNegative = Decimal("0")
    avg_fill_price: ExactPositive | None = None
    state: OrderState
    post_only: bool
    reduce_only: bool
    venue_order_id: NonEmptyStr | None = None
    # The venue's raw client ID: Binance newClientOrderId, Hyperliquid cloid (hex), Lighter
    # client_order_index, OKX clOrdId, Bybit orderLinkId. Kept even for foreign orders.
    venue_client_id: str | None = None
    reject_reason: str | None = None
    created_at: T
    updated_at: T

    @model_validator(mode="after")
    def _has_an_id(self) -> Self:
        # With neither ID nobody could ever find, cancel or reconcile this order again.
        # (venue_order_id is NOT required on its own: a synchronous reject may lack one.)
        if self.client_id is None and self.venue_order_id is None:
            raise ValueError("an order needs client_id or venue_order_id")
        return self

    @model_validator(mode="after")
    def _price_matches_type(self) -> Self:
        # Market orders may report no price, or the slippage-bound price some venues send.
        if self.order_type == OrderType.LIMIT and self.price is None:
            raise ValueError("limit orders must have a price")
        return self

    @model_validator(mode="after")
    def _post_only_matches_tif(self) -> Self:
        check_post_only(self.order_type, self.post_only, self.time_in_force)
        return self

    @model_validator(mode="after")
    def _filled_size_matches_state(self) -> Self:
        # The state and the filled amount must tell the same story; reconciliation and the
        # PnL math trust both.
        filled, size, state = self.filled_size, self.size, self.state
        if filled > size:
            raise ValueError("filled_size cannot be greater than size")
        if state in (OrderState.PENDING, OrderState.RESTING, OrderState.REJECTED) and filled:
            raise ValueError(f"a {state} order cannot have a filled_size")
        if state == OrderState.PARTIALLY_FILLED and not (0 < filled < size):
            raise ValueError("a partially_filled order needs 0 < filled_size < size")
        if state == OrderState.FILLED and filled != size:
            raise ValueError("a filled order needs filled_size == size")
        if state == OrderState.CANCELLED and filled >= size:
            # A partial fill before the cancel is fine; a complete one means "filled".
            raise ValueError("a cancelled order needs filled_size < size")
        return self


class Fill(MarketKeyedModel):
    fill_id: NonEmptyStr  # the venue's fill/trade ID: the key that de-duplicates fills
    venue: VenueId
    account: AccountStr
    symbol: SymbolStr
    side: Side
    price: ExactPositive
    size: ExactPositive
    # An AMOUNT in fee_asset (not a rate like MarketMeta.maker_fee): positive = we paid it,
    # negative = a rebate paid to us. Adapters map the venue's sign to this one: OKX fills
    # report a charged fee as NEGATIVE (docs/venues/okx.md, "Sign convention"), so OKX fill
    # fees must be negated. Each adapter pins its fill-fee sign with a recorded-response test,
    # as for MarketMeta fees (D-031); _taker_fee_is_paid catches only the taker half.
    fee: ExactDecimalStr
    fee_asset: AssetStr  # "usdc" -> "USDC", so fees add up per asset
    liquidity: Liquidity
    client_id: ClientId | None = None  # ours, or None for a foreign order's fill (see Order)
    venue_client_id: str | None = None  # the venue's raw client ID, as on Order
    venue_order_id: NonEmptyStr | None = None
    ts: T

    @model_validator(mode="after")
    def _taker_fee_is_paid(self) -> Self:
        # Only a maker fill can earn a rebate (the same rule as MIN_TAKER_FEE for rates). A
        # negative taker fee almost always means the venue's sign was copied unchanged (OKX);
        # kept, every fee would count as income and realised PnL would look better than it
        # is, the "lose money silently" case. (A maker fill with the sign unflipped cannot be
        # caught here: a rebate is legal. Only the adapter's recorded-response test catches it.)
        if self.liquidity == Liquidity.TAKER and self.fee < 0:
            raise ValueError(
                f"a taker fill cannot have a negative fee ({self.fee}): fee is the amount PAID "
                "(positive = paid, negative = rebate); OKX reports charged fees as negative, so "
                "its sign must be flipped"
            )
        return self

    @model_validator(mode="after")
    def _has_an_order_link(self) -> Self:
        # Without either ID the fill cannot be matched to an order (or a grid rung), so the
        # inventory and PnL would be wrong. Every researched venue sends an order ID with each
        # fill (Hyperliquid fills carry only "oid": map that to venue_order_id).
        if self.client_id is None and self.venue_order_id is None:
            raise ValueError("a fill needs client_id or venue_order_id")
        return self


# --------------------------------------------------------------------------- account


class Balance(DomainModel):
    venue: VenueId
    account: AccountStr
    asset: AssetStr  # "usdt" -> "USDT", so equity totals per asset add up
    total: ExactDecimalStr
    available: ExactDecimalStr
    updated_at: T


class Position(MarketKeyedModel):
    venue: VenueId
    account: AccountStr
    symbol: SymbolStr
    size: ExactDecimalStr  # signed: + long, - short
    entry_price: ExactDecimalStr | None = None
    mark_price: ExactDecimalStr | None = None
    unrealized_pnl: ExactDecimalStr | None = None
    liquidation_price: ExactDecimalStr | None = None
    leverage: ExactDecimalStr | None = None
    updated_at: T


# --------------------------------------------------------------------------- market data


class BookLevel(DomainModel):
    """One price level of an ``OrderBook`` snapshot.

    ``size`` is strictly positive: in a snapshot, a level with size 0 is a deleted level that
    was never removed (most venues send "size 0" in a delta to mean "delete"). Applying deltas
    happens inside the adapter; a future delta model may allow 0, this snapshot level does not.
    """

    price: PositiveDecimal
    size: PositiveDecimal


class OrderBook(MarketKeyedModel):
    venue: VenueId
    symbol: SymbolStr
    # Tuples, not lists: one snapshot is shared by several consumers (grid preview, arbitrage,
    # the paper-fill simulator). A list could be edited in place, for example to "consume"
    # liquidity, silently changing every other consumer's book and skipping the sort check.
    bids: tuple[BookLevel, ...]  # best (highest) price first
    asks: tuple[BookLevel, ...]  # best (lowest) price first
    ts: T  # venue time
    received_at: T  # local time we received it (for latency and staleness)
    seq: int | None = None

    @model_validator(mode="after")
    def _sides_sorted_and_not_crossed(self) -> Self:
        # Strict ordering: a duplicate price level is as wrong as an out-of-order one.
        for better, worse in zip(self.bids, self.bids[1:], strict=False):
            if not better.price > worse.price:
                raise ValueError("bids must be sorted by price, highest first, without duplicates")
        for better, worse in zip(self.asks, self.asks[1:], strict=False):
            if not better.price < worse.price:
                raise ValueError("asks must be sorted by price, lowest first, without duplicates")
        # One venue's matching engine never leaves its own book crossed (best bid > best ask)
        # or locked (equal): such a book is the classic sign of a missed or misapplied delta.
        # Passed on, the paper-fill simulator would fill both sides at prices that never
        # existed and arbitrage would show spreads that do not exist. Checked after sorting,
        # so bids[0] / asks[0] really are the best levels.
        if self.bids and self.asks and self.bids[0].price >= self.asks[0].price:
            raise ValueError(
                f"crossed or locked book (best bid {decimal_to_plain_str(self.bids[0].price)} "
                f">= best ask {decimal_to_plain_str(self.asks[0].price)}): the local book is "
                "out of sync; resync/resubscribe"
            )
        return self


class Trade(MarketKeyedModel):
    venue: VenueId
    symbol: SymbolStr
    trade_id: str | None = None
    price: PositiveDecimal
    size: PositiveDecimal
    side: Side  # the taker's side
    ts: T


class Candle(MarketKeyedModel):
    venue: VenueId
    symbol: SymbolStr
    timeframe: Timeframe
    open_time: T
    open: PositiveDecimal
    high: PositiveDecimal
    low: PositiveDecimal
    close: PositiveDecimal
    volume: NonNegativeDecimal
    # Required, no default: venues return the still-forming candle together with the closed
    # ones (Binance kline "x", OKX "confirm", Lighter's live candle, Hyperliquid's current
    # bar). A default of True would let an adapter that forgets the flag pass a partial bar
    # off as final, and the signals (EMA, RSI, ATR, regime) would flip as that bar updates.
    closed: bool

    @model_validator(mode="after")
    def _ohlc_consistent(self) -> Self:
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise ValueError("candle must satisfy low <= open, close <= high")
        return self


class FundingRate(MarketKeyedModel):
    venue: VenueId
    symbol: SymbolStr
    # Signed FRACTION per funding interval (0.0001 = 1 bp); + means longs pay shorts. Never
    # percent, never annualised. |rate| <= MAX_FUNDING_RATE catches only gross unit slips, so
    # each adapter pins its unit and sign with a recorded-response test (see MAX_FUNDING_RATE).
    rate: D
    interval_hours: int = Field(gt=0)
    next_funding_time: T | None = None
    ts: T
    # Required, no default (D-059): is this venue's funding unit confirmed? Adapters pass
    # app.domain.funding.funding_unit_confirmed(venue); a value that disagrees with the table
    # is refused, so no adapter can "confirm" its own guess. Strategy code reads the rate only
    # through app.domain.funding.require_confirmed_funding; display code shows "unverified".
    unit_confirmed: bool = Field(strict=True)

    @model_validator(mode="after")
    def _unit_confirmed_matches_the_table(self) -> Self:
        expected = FUNDING_UNIT_CONFIRMED[self.venue]
        if self.unit_confirmed != expected:
            raise ValueError(
                f"{self.venue.value} funding has unit_confirmed={expected} in "
                "app/domain/funding.py FUNDING_UNIT_CONFIRMED (DECISIONS D-059), not "
                f"{self.unit_confirmed}"
            )
        return self

    @model_validator(mode="after")
    def _perp_only(self) -> Self:
        # Only perps pay funding. A spot symbol here is a mapping bug, and a funding spread
        # computed from it would not exist.
        if parse_symbol(self.symbol).market_type != MarketType.PERP:
            raise ValueError(f"{self.symbol} is not a perp market: only perps have funding rates")
        return self

    @model_validator(mode="after")
    def _rate_is_a_fraction(self) -> Self:
        if abs(self.rate) > MAX_FUNDING_RATE:
            raise ValueError(
                f"funding rate {self.rate} is outside -{MAX_FUNDING_RATE}..{MAX_FUNDING_RATE}: "
                "the rate must be a fraction per interval (0.0001 = 1 bp), not percent or "
                "annualised"
            )
        return self


# --------------------------------------------------------------------------- metadata & health


class MarketMeta(MarketKeyedModel):
    venue: VenueId
    symbol: SymbolStr
    market_type: MarketType
    base: AssetStr
    quote: AssetStr  # spot: the symbol's quote; perp: the settlement asset (e.g. USDC)
    # The smallest price step. For Hyperliquid it is 10^-(MAX_DECIMALS - szDecimals),
    # with MAX_DECIMALS 6 for perps and 8 for spot (docs/venues/hyperliquid.md).
    tick_size: PositiveDecimal
    lot_size: PositiveDecimal
    min_size: NonNegativeDecimal
    min_notional: NonNegativeDecimal
    max_leverage: PositiveDecimal | None = None
    # Fractions of the order value: 0.0002 = 2 bps. Only a maker fee may be negative (a rebate
    # paid to us). Bounded by MIN_MAKER_FEE / MIN_TAKER_FEE / MAX_FEE (_fees_are_fractions).
    # None = the venue's PUBLIC market metadata carries no fee (Hyperliquid, Binance); the
    # account's real fee arrives with keys in Phase 5 (D-060). Never treat None as zero: a
    # spread computed with a zero fee would look profitable when it is not.
    maker_fee: D | None = None
    taker_fee: D | None = None
    # Only for venues whose price step depends on the price level, like Hyperliquid (5): a
    # price may have at most this many significant figures, and integer prices are always
    # allowed. None (every other venue) means tick_size alone decides.
    max_price_sig_figs: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def _symbol_matches_parts(self) -> Self:
        # base/quote/market_type repeat what the symbol already says; they must agree, or
        # the preview math and the adapter could disagree about which market this is.
        sym = parse_symbol(self.symbol)
        if sym.market_type != self.market_type:
            raise ValueError(f"{self.symbol} is a {sym.market_type} market, not {self.market_type}")
        if sym.base != self.base:
            raise ValueError(f"base {self.base} does not match the symbol {self.symbol}")
        if sym.market_type == MarketType.SPOT:
            if sym.quote != self.quote:
                raise ValueError(f"quote {self.quote} does not match the symbol {self.symbol}")
        else:
            # D-027 / D-055: BASE-PERP is the venue's default perp with a fixed settle coin,
            # BASE-USDC-PERP the USDC one. Another coin means the adapter mapped the symbol to
            # a different contract. (perp_settle_coin also refuses an alias.)
            settle = perp_settle_coin(self.venue, self.symbol)
            if self.quote != settle:
                raise ValueError(
                    f"{self.venue} {self.symbol} settles in {settle} "
                    f"(DECISIONS D-027, D-055), not {self.quote}"
                )
        return self

    @model_validator(mode="after")
    def _fees_are_fractions(self) -> Self:
        hint = "fees must be fractions (0.0002 = 2 bps), not bps, percent or per-million"
        # None = not published (D-060); the bounds apply to every value that IS present.
        if self.maker_fee is not None and not MIN_MAKER_FEE <= self.maker_fee <= MAX_FEE:
            raise ValueError(
                f"maker_fee {self.maker_fee} is outside {MIN_MAKER_FEE}..{MAX_FEE}: {hint}"
            )
        if self.taker_fee is not None and not MIN_TAKER_FEE <= self.taker_fee <= MAX_FEE:
            raise ValueError(
                f"taker_fee {self.taker_fee} is outside {MIN_TAKER_FEE}..{MAX_FEE}: {hint}; "
                "a negative taker fee usually means a venue's sign was not flipped "
                "(OKX: positive = rebate)"
            )
        return self


class Ticker(MarketKeyedModel):
    """One market's summary row from a venue's bulk ticker source (``get_tickers``).

    Every field but ``ts`` is optional: venues publish different subsets (Hyperliquid has no
    bid/ask in its contexts, Binance's mid is ours to compute). The hub combines this with a
    fresh order book where it has one (app.engine.market_data.tickers).
    """

    venue: VenueId
    symbol: SymbolStr
    bid: PositiveDecimal | None = None
    ask: PositiveDecimal | None = None
    mid: PositiveDecimal | None = None  # the venue's own mid where it gives one (Hyperliquid midPx)
    last: PositiveDecimal | None = None
    mark: PositiveDecimal | None = None
    # Traded value over 24 h, in the spot quote asset / the perp's settle asset.
    volume_24h_quote: NonNegativeDecimal | None = None
    funding: FundingRate | None = None  # perps only; same venue and symbol
    ts: T  # venue time of these values; the receive time when the venue gives none

    @model_validator(mode="after")
    def _bid_below_ask(self) -> Self:
        # Same rule as OrderBook: a crossed or locked pair is never a real market. The adapter
        # sets bid/ask to None (and logs) when a venue reports one, keeping the rest of the row.
        if self.bid is not None and self.ask is not None and self.bid >= self.ask:
            raise ValueError(
                f"crossed or locked ticker (bid {decimal_to_plain_str(self.bid)} >= ask "
                f"{decimal_to_plain_str(self.ask)}): set bid and ask to None instead"
            )
        return self

    @model_validator(mode="after")
    def _funding_belongs_to_this_perp(self) -> Self:
        if self.funding is None:
            return self
        if parse_symbol(self.symbol).market_type != MarketType.PERP:
            raise ValueError(f"{self.symbol} is a spot market: only perps have funding")
        if self.funding.venue != self.venue or self.funding.symbol != self.symbol:
            raise ValueError(
                f"funding is for {self.funding.symbol} on {self.funding.venue}, but this ticker "
                f"is {self.symbol} on {self.venue}"
            )
        return self


class RateLimitBudget(DomainModel):
    venue: VenueId
    limit: int = Field(ge=0)
    remaining: int = Field(ge=0)
    window_seconds: int = Field(gt=0)
    resets_at: T | None = None
    updated_at: T

    @model_validator(mode="after")
    def _remaining_within_limit(self) -> Self:
        # More left than the limit itself means the adapter parsed the venue headers wrong.
        if self.remaining > self.limit:
            raise ValueError("remaining cannot be greater than limit")
        return self


class VenueHealth(DomainModel):
    # The key is "id" (not "venue") because the API and WS messages use "id".
    id: VenueId
    connected: bool
    latency_ms: int | None = Field(default=None, ge=0)
    last_heard_at: T | None = None
