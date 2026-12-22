"""Money math: rounding to tick/lot, notional, and the order validation gate.

Everything here is a pure function on ``Decimal`` values. Floats are refused outright:
``0.1 + 0.2 != 0.3`` in binary floating point, and a price that is off-tick by 1e-17 is
rejected by venues (or silently re-rounded, which is worse). Decimals built from a float
(``Decimal(110.3)``) are refused too (``app.domain.types.looks_float_derived``).

Strings sent to a venue or the UI must come from ``app.domain.types.decimal_to_plain_str``
(``format(x, "f")``), never ``str(x)``: below 1E-6, ``str()`` switches to scientific notation
('6.123E-7'), which venues reject. Hyperliquid also wants trailing zeros stripped.

``validate_order`` is the gate for spec safety rule 8: no order may reach a venue unless it
returns an empty list. It *fails closed*: anything it cannot check counts as an error.
``validate_amend`` is the same gate for an amend (a new price or size on a live order).
``VenueAdapter.place_order`` / ``amend_order`` run them before anything is sent.

Most venues have one fixed tick per market. Hyperliquid instead limits prices to 5
significant figures (integers always allowed), so its step grows with the price level; pass
``max_sig_figs`` (``MarketMeta.max_price_sig_figs``) to handle that. See ``price_step_at``.

``round_computed_price_to_tick``, ``computed_price_step_at``, ``round_computed_size_to_lot`` and
``computed_notional`` are the same maths for values the engine computed itself (the grid maths,
sums of lots, quantized averages): exact Decimal results such as 100 x (17/16)^5 can look like a
float to the fingerprint, so only that one check is skipped. Values parsed from outside (a
venue, a request) always go through the checked versions.

The order gate (``validate_order`` / ``validate_amend``) computes with private exact helpers
(Phase 4 contract §5.1, D-105): the trading models no longer carry the fingerprint, and a price
really made from a float is never on the tick, so check 6 refuses it with its own message.
"""

from __future__ import annotations

from decimal import Decimal, DecimalException, Inexact, localcontext
from typing import Any

from pydantic import ValidationError

from app.domain.enums import MarketType, OrderState, OrderType, RoundingMode, Side, TimeInForce
from app.domain.models import (
    MAX_CLIENT_ID,
    MarketMeta,
    Order,
    OrderRequest,
    check_post_only,
    is_valid_client_id,
)
from app.domain.symbols import parse_symbol
from app.domain.types import (
    MAX_DIGITS,
    MSG_DECIMAL_OUT_OF_RANGE,
    MSG_FLOAT_DERIVED,
    decimal_in_range,
    decimal_within_bounds,
    looks_float_derived,
)

# 50 significant digits, the same limit as every input (app.domain.types.MAX_DIGITS). The
# rounding below does not depend on it being "enough": it uses exact integer division, and
# anything that would need more digits raises instead of being rounded silently.
PRECISION = MAX_DIGITS

MSG_OUT_OF_RANGE = "Price or size is out of range for this market's tick/lot size."
MSG_REDUCE_ONLY_SPOT = "Reduce-only orders are not supported on spot markets."
MSG_REDUCE_ONLY_NOT_BOOL = "Reduce-only must be true or false."
MSG_POST_ONLY_NOT_BOOL = "Post-only must be true or false."
MSG_TIF_INVALID = "Time in force must be one of gtc/ioc/fok/post_only."
MSG_POST_ONLY_TIF_MISMATCH = "Post-only flag and time in force disagree."
# "... from 1 to 281474976710655 (D-041)."
MSG_CLIENT_ID_INVALID = f"Client ID must be a whole number from 1 to {MAX_CLIENT_ID} (D-041)."

# validate_amend (an amend re-places the order at a new price and/or size: same gate).
MSG_AMEND_FOREIGN = "Only orders this engine placed can be amended (the order has no client ID)."
MSG_AMEND_NOT_LIMIT = "Only limit orders can be amended."
MSG_AMEND_STATE = "Only a resting or partially filled order can be amended."
MSG_AMEND_NOTHING = "Nothing to amend: give a new price, a new size, or both."
MSG_AMEND_SIZE_NOT_DECIMAL = "The new size must be a Decimal greater than 0."
MSG_AMEND_INVALID = "The amended order is not valid ({fields})."


def _require_decimal(name: str, value: Any) -> Decimal:
    """Reject floats, ints, strings, NaN, infinity, float-derived Decimals and absurdly long
    or large numbers."""
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be a finite number, got {value}")
    if looks_float_derived(value):
        # Decimal(110.3) is 110.29999...; rounded to a 0.01 tick it would give 110.29.
        raise ValueError(f"{name} {MSG_FLOAT_DERIVED}")
    if not decimal_in_range(value):
        raise ValueError(f"{name} is {MSG_DECIMAL_OUT_OF_RANGE}")
    return value


def _require_computed_decimal(name: str, value: Any) -> Decimal:
    """``_require_decimal`` without the float fingerprint, for a value the engine computed
    itself with Decimal arithmetic (never from a float).

    Why: the fingerprint (more than 17 digits, a fraction, exactly a binary float) also matches
    exact results of Decimal maths. A grid with 625 bps between rungs multiplies by 1.0625 =
    17/16, so 100 x 1.0625^5 = 135.408115386962890625 is a real rung price that the check would
    refuse. Everything else is still checked: a Decimal, finite, and within the digit and
    exponent limits.
    """
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be a finite number, got {value}")
    if not decimal_within_bounds(value):
        raise ValueError(f"{name} is {MSG_DECIMAL_OUT_OF_RANGE}")
    return value


def _require_step(name: str, value: Any) -> Decimal:
    step = _require_decimal(name, value)
    if step <= 0:
        raise ValueError(f"{name} must be greater than 0, got {step}")
    return step


def _require_computed_step(name: str, value: Any) -> Decimal:
    """``_require_step`` without the fingerprint (for the order gate's exact helpers)."""
    step = _require_computed_decimal(name, value)
    if step <= 0:
        raise ValueError(f"{name} must be greater than 0, got {step}")
    return step


def _require_sig_figs(value: Any) -> int | None:
    # bool is an int subclass in Python; True must not quietly mean "1 significant figure".
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"max_sig_figs must be a whole number of at least 1, got {value!r}")
    return value


def _quantum_for(step: Decimal) -> Decimal:
    """The display precision of a step: tick 0.01 -> 0.01, tick 0.5 -> 0.1, tick 1 or 10 -> 1.

    Quantizing a result to this keeps exactly as many decimals as the tick has, so we get
    '110.30' (not '110.3') and no positive exponent such as '1.1E+2'. ``str()`` still uses
    scientific notation below 1E-6 ('6.123E-7', or '0E-8' for zero), so a string for a venue
    or the UI must come from ``decimal_to_plain_str`` / ``format(x, "f")``, never ``str(x)``.
    """
    exponent = int(step.normalize().as_tuple().exponent)  # an int for every finite Decimal
    return Decimal(1).scaleb(min(0, exponent))


def price_step_at(price: Decimal, tick: Decimal, max_sig_figs: int | None = None) -> Decimal:
    """The price step that applies at ``price``.

    Without ``max_sig_figs`` this is just ``tick``. With it (Hyperliquid: 5), the step is the
    value of the last allowed significant digit, but never finer than ``tick`` (the decimals
    limit) and never coarser than 1 (integer prices are always allowed). Examples with
    tick 0.000001 and 5 significant figures: 1234.5 -> step 0.1; 0.001234 -> 0.000001;
    123456 -> 1.
    """
    return _step_at(_require_decimal("price", price), tick, max_sig_figs)


def computed_price_step_at(
    price: Decimal, tick: Decimal, max_sig_figs: int | None = None
) -> Decimal:
    """``price_step_at`` for a price the engine computed itself with Decimal arithmetic (the
    grid maths' raw rung prices). The same answer and checks, minus the float fingerprint
    (``_require_computed_decimal`` says why). Never for a venue's or a request's value."""
    return _step_at(_require_computed_decimal("price", price), tick, max_sig_figs)


def _step_at(
    price: Decimal, tick: Decimal, max_sig_figs: int | None, *, exact: bool = False
) -> Decimal:
    """``price_step_at`` once ``price`` itself has been checked. ``exact`` checks the tick
    without the float fingerprint (the order gate's helpers)."""
    tick = _require_computed_step("tick", tick) if exact else _require_step("tick", tick)
    sig_figs = _require_sig_figs(max_sig_figs)
    if price <= 0:
        raise ValueError(f"price must be greater than 0, got {price}")
    if sig_figs is None:
        return tick
    with localcontext() as ctx:
        ctx.prec = PRECISION
        # adjusted() is the power of ten of the first digit: 1234.5 -> 3, 0.0012 -> -3.
        sig_step = Decimal(1).scaleb(price.adjusted() - (sig_figs - 1))
        return max(tick, min(sig_step, Decimal(1)))


def _whole_steps(value: Decimal, step: Decimal, mode: RoundingMode) -> Decimal:
    """How many whole ``step``s fit in ``value`` (>= 0), rounded by ``mode``, EXACTLY.

    Why not ``(value / step).to_integral_value()``: when the exact quotient needs more than
    50 digits (199.99...98 for a 50-digit price and tick 0.5), the division ROUNDS it, here up
    to 200, before the down-rounding even runs, and a bid would come out ABOVE its price.
    ``divmod`` instead gives the exact whole part ``q`` and the exact remainder
    ``r = value - q * step``. It raises InvalidOperation when ``q`` itself needs more than
    PRECISION digits, so callers still fail closed.
    """
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.traps[Inexact] = True  # never round silently (q + 1 and r + r below are exact)
        q, r = divmod(value, step)  # for value >= 0, "//" (toward zero) is the floor
        if r == 0 or mode == RoundingMode.DOWN:
            return q
        if mode == RoundingMode.UP:
            return q + 1
        # NEAREST, an exact half rounding up. r + r can need one digit more than r.
        ctx.prec = PRECISION + 1
        return q + 1 if r + r >= step else q


def _steps_times(steps: Decimal, step: Decimal) -> Decimal:
    """``steps * step`` written with the step's decimals; raises instead of rounding."""
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.traps[Inexact] = True
        return (steps * step).quantize(_quantum_for(step))


def round_price_to_tick(
    price: Decimal, tick: Decimal, mode: RoundingMode, *, max_sig_figs: int | None = None
) -> Decimal:
    """Round ``price`` to a whole number of steps using ``mode`` (down / up / nearest).

    The step is ``tick``, or ``price_step_at(...)`` when ``max_sig_figs`` is given. NEAREST
    rounds an exact half step up.
    """
    return _round_to_step(_require_decimal("price", price), tick, mode, max_sig_figs)


def round_computed_price_to_tick(
    price: Decimal, tick: Decimal, mode: RoundingMode, *, max_sig_figs: int | None = None
) -> Decimal:
    """``round_price_to_tick`` for a price the engine computed itself with Decimal arithmetic:
    the grid maths' rung prices and take-profits (Phase 3 contract §5.4).

    The same rounding and the same checks, except the float fingerprint, which exact Decimal
    results can match (``_require_computed_decimal``). Prices from a venue or a request must
    keep going through ``round_price_to_tick``.
    """
    return _round_to_step(_require_computed_decimal("price", price), tick, mode, max_sig_figs)


def _round_to_step(
    price: Decimal,
    tick: Decimal,
    mode: RoundingMode,
    max_sig_figs: int | None,
    *,
    exact: bool = False,
) -> Decimal:
    """``round_price_to_tick`` once ``price`` itself has been checked."""
    tick = _require_computed_step("tick", tick) if exact else _require_step("tick", tick)
    rounding = RoundingMode(mode)  # also accepts "up" etc.; anything else raises ValueError
    if price <= 0:
        raise ValueError(f"price must be greater than 0, got {price}")
    step = _step_at(price, tick, max_sig_figs, exact=exact)
    return _steps_times(_whole_steps(price, step, rounding), step)


def round_price_passive(
    price: Decimal, tick: Decimal, side: Side, *, max_sig_figs: int | None = None
) -> Decimal:
    """Round so the order sits *further* from the market, never closer.

    Bids round DOWN and asks round UP. A post-only order therefore never crosses the book
    just because of rounding (which would make the venue reject or fill it as a taker).
    """
    mode = RoundingMode.DOWN if Side(side) == Side.BUY else RoundingMode.UP
    return round_price_to_tick(price, tick, mode, max_sig_figs=max_sig_figs)


def round_size_to_lot(size: Decimal, lot: Decimal) -> Decimal:
    """Round ``size`` DOWN (toward zero) to a whole number of lots.

    Always down: rounding a size up would trade more than was asked for.
    """
    return _round_size(_require_decimal("size", size), _require_step("lot", lot))


def round_computed_size_to_lot(size: Decimal, lot: Decimal) -> Decimal:
    """``round_size_to_lot`` for a size the engine computed itself (a sum of lots, a share of a
    print): the same answer and checks, minus the float fingerprint (D-105). Always DOWN.
    The lot comes from venue metadata, so it keeps the fingerprint check."""
    return _round_size(_require_computed_decimal("size", size), _require_step("lot", lot))


def _round_size(size: Decimal, lot: Decimal) -> Decimal:
    """``round_size_to_lot`` once ``size`` and ``lot`` have been checked."""
    if size < 0:
        raise ValueError(f"size must not be negative, got {size}")
    return _steps_times(_whole_steps(size, lot, RoundingMode.DOWN), lot)


def notional(price: Decimal, size: Decimal) -> Decimal:
    """Order value ``price * size``, exact.

    Raises ``decimal.Inexact`` if the exact product would need more than PRECISION digits,
    instead of silently rounding it.
    """
    return _product(_require_decimal("price", price), _require_decimal("size", size))


def computed_notional(price: Decimal, size: Decimal) -> Decimal:
    """``notional`` for values the engine computed itself: exact (``Inexact`` trapped), the
    same checks minus the float fingerprint (D-105)."""
    return _product(
        _require_computed_decimal("price", price), _require_computed_decimal("size", size)
    )


def _product(price: Decimal, size: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ctx.traps[Inexact] = True
        return price * size


def is_multiple_of(value: Decimal, step: Decimal) -> bool:
    """True when ``value`` is a whole number of ``step`` (e.g. a price exactly on the tick grid)."""
    return _is_multiple(_require_decimal("value", value), _require_step("step", step))


def _is_multiple(value: Decimal, step: Decimal) -> bool:
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return value % step == 0


# --- The order gate's private exact helpers (D-105) --------------------------------------
# The same maths as the public helpers, checked with _require_computed_decimal: finite, within
# the digit and exponent limits, but no float fingerprint. The gate only ever sees values the
# engine computed or a venue's own text; a float-made price is refused by the tick check (6).


def _is_multiple_exact(value: Decimal, step: Decimal) -> bool:
    return _is_multiple(
        _require_computed_decimal("value", value), _require_computed_step("step", step)
    )


def _round_size_exact(size: Decimal, lot: Decimal) -> Decimal:
    return _round_size(_require_computed_decimal("size", size), _require_computed_step("lot", lot))


def _step_at_exact(price: Decimal, tick: Decimal, max_sig_figs: int | None) -> Decimal:
    return _step_at(_require_computed_decimal("price", price), tick, max_sig_figs, exact=True)


def _round_price_passive_exact(
    price: Decimal, tick: Decimal, side: Side, max_sig_figs: int | None
) -> Decimal:
    mode = RoundingMode.DOWN if Side(side) == Side.BUY else RoundingMode.UP
    return _round_to_step(
        _require_computed_decimal("price", price), tick, mode, max_sig_figs, exact=True
    )


def _notional_exact(price: Decimal, size: Decimal) -> Decimal:
    return computed_notional(price, size)


def _fmt(value: Decimal) -> str:
    """Human form for messages: '0.01', '10', '110.305' (no exponent, no trailing zeros)."""
    return format(value.normalize(), "f")


def _is_finite_decimal(value: Any) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def validate_order(meta: MarketMeta, request: OrderRequest) -> list[str]:
    """Check an order against the market's tick, lot, minimum size and minimum notional, and
    refuse reduce-only on anything but a perp (DECISIONS D-033).

    Returns every problem found, in a fixed order; an empty list means the order is valid.
    It always returns a list, never raises. Inputs built with ``model_construct`` (which
    skips pydantic validation) are re-checked here (order type, side, the post-only / time in
    force lockstep of D-015, reduce-only, the client ID of D-041), so a broken metadata
    object or request can never wave an order through. For an amend, use ``validate_amend``.
    """
    errors: list[str] = []
    with localcontext() as ctx:
        ctx.prec = PRECISION

        # 1. The metadata must describe the same market as the order.
        if request.venue != meta.venue or request.symbol != meta.symbol:
            errors.append(
                f"Order is for {request.symbol} on {request.venue} but market metadata is for "
                f"{meta.symbol} on {meta.venue}."
            )

        # 2. The metadata itself must be usable.
        tick, lot = meta.tick_size, meta.lot_size
        tick_ok = _is_finite_decimal(tick) and tick > 0
        lot_ok = _is_finite_decimal(lot) and lot > 0
        min_size_ok = _is_finite_decimal(meta.min_size) and meta.min_size >= 0
        min_notional_ok = _is_finite_decimal(meta.min_notional) and meta.min_notional >= 0
        sig_figs = getattr(meta, "max_price_sig_figs", None)  # model_construct may omit it
        sig_ok = sig_figs is None or (
            isinstance(sig_figs, int) and not isinstance(sig_figs, bool) and sig_figs >= 1
        )
        if not tick_ok:
            errors.append("Market metadata is invalid: tick size must be greater than 0.")
        if not lot_ok:
            errors.append("Market metadata is invalid: lot size must be greater than 0.")
        if not min_size_ok:
            errors.append("Market metadata is invalid: minimum size must be 0 or greater.")
        if not min_notional_ok:
            errors.append("Market metadata is invalid: minimum notional must be 0 or greater.")
        if not sig_ok:
            errors.append(
                "Market metadata is invalid: max price significant figures must be a whole "
                "number of at least 1."
            )

        # 3. Market orders have no price bound, so they are never allowed.
        if request.order_type == OrderType.MARKET:
            errors.append(
                "Market orders are not supported; use a limit order (IOC for taker fills)."
            )
        elif request.order_type != OrderType.LIMIT:  # only reachable via model_construct
            errors.append(f"Order type {request.order_type} is not supported; use a limit order.")
        side_ok = request.side in (Side.BUY, Side.SELL)
        if not side_ok:  # only reachable via model_construct
            errors.append("Side must be buy or sell.")

        # 3b. Post-only and time in force must agree (D-015; only reachable via
        # model_construct). An adapter that reads time_in_force instead of post_only would
        # otherwise send a plain GTC order that can cross the book and fill as a taker.
        errors.extend(_post_only_errors(request))

        # 4-5. Price and size must be positive numbers.
        price, size = request.price, request.size
        price_ok = _is_finite_decimal(price) and price > 0
        size_ok = _is_finite_decimal(size) and size > 0
        if not price_ok:
            errors.append("Price must be greater than 0.")
        if not size_ok:
            errors.append("Size must be greater than 0.")

        # Checks 6-9 divide by the tick and lot. A price like 1E+60 (or 1E+30 with a tick of
        # 1E-30) needs more digits than PRECISION, which raises instead of giving a silently
        # wrong answer; turn that into one more error so this function always returns a list.
        try:
            # 6. Price exactly on the tick grid, and within the significant figures (if any).
            if price_ok and tick_ok:
                if not _is_multiple_exact(price, tick):
                    errors.append(
                        f"Price {_fmt(price)} is not a multiple of the tick size {_fmt(tick)}."
                    )
                elif sig_ok and not _is_multiple_exact(
                    price, _step_at_exact(price, tick, sig_figs)
                ):
                    errors.append(
                        f"Price {_fmt(price)} has more than {sig_figs} significant figures."
                    )

            # 7. Size exactly on the lot grid.
            if size_ok and lot_ok and not _is_multiple_exact(size, lot):
                errors.append(f"Size {_fmt(size)} is not a multiple of the lot size {_fmt(lot)}.")

            # 8. Minimum size, using the size the venue would actually accept (rounded down).
            if size_ok and lot_ok and min_size_ok:
                tradable_size = _round_size_exact(size, lot)
                if tradable_size < meta.min_size:
                    errors.append(
                        f"Size {_fmt(tradable_size)} is below the minimum size "
                        f"{_fmt(meta.min_size)}."
                    )

            # 9. Minimum notional, using the rounded price and size that would actually be sent.
            if (
                price_ok
                and tick_ok
                and sig_ok
                and size_ok
                and lot_ok
                and min_notional_ok
                and side_ok
            ):
                sent_price = _round_price_passive_exact(price, tick, request.side, sig_figs)
                value = _notional_exact(sent_price, _round_size_exact(size, lot))
                if value < meta.min_notional:
                    errors.append(
                        f"Order value {_fmt(value)} is below the minimum notional "
                        f"{_fmt(meta.min_notional)}."
                    )
        except (DecimalException, ValueError):
            # ValueError here can only come from the input checks in _require_computed_decimal
            # (a value beyond 50 digits or the exponent limits).
            errors.append(MSG_OUT_OF_RANGE)

    # 10. Reduce-only exists on perps only (DECISIONS D-033). Spot venues have no such flag: an
    # adapter that dropped it would turn a "close" into a plain buy or sell that GROWS the
    # position. Fail closed: the market counts as a perp only if both the metadata and the
    # order's own symbol say so, and anything but a real bool is refused.
    reduce_only = getattr(request, "reduce_only", None)  # model_construct may omit it
    if not isinstance(reduce_only, bool):  # only reachable via model_construct
        errors.append(MSG_REDUCE_ONLY_NOT_BOOL)
    elif reduce_only and not _is_perp_market(meta, request):
        errors.append(MSG_REDUCE_ONLY_SPOT)

    # 11. The client ID (only reachable via model_construct). It is how an order whose
    # outcome is unknown is found again (D-034), so every order sent must carry a reversible
    # one (D-041). Without it, or with Lighter's 0 ("placed in the UI"), our own resting order
    # would look foreign after reconciliation and the grid could place the rung a second time.
    if not is_valid_client_id(getattr(request, "client_id", None)):
        errors.append(MSG_CLIENT_ID_INVALID)
    return errors


def _post_only_errors(request: OrderRequest) -> list[str]:
    """Check 3b of ``validate_order``: post_only is a bool, time_in_force a TimeInForce, and
    the two agree. Only a ``model_construct`` request can fail it."""
    errors: list[str] = []
    post_only = getattr(request, "post_only", None)  # model_construct may omit it
    tif = getattr(request, "time_in_force", None)
    if not isinstance(post_only, bool):
        errors.append(MSG_POST_ONLY_NOT_BOOL)
    if not isinstance(tif, TimeInForce):
        errors.append(MSG_TIF_INVALID)
    # Only for limit orders: every other order type was already refused by check 3, and the
    # shared rule's "a market order cannot be post-only" would just repeat that refusal.
    if not errors and request.order_type == OrderType.LIMIT:
        try:
            check_post_only(request.order_type, post_only, tif)  # type: ignore[arg-type]
        except ValueError:
            errors.append(MSG_POST_ONLY_TIF_MISMATCH)
    return errors


def validate_amend(
    meta: MarketMeta, order: Order, price: Decimal | None, size: Decimal | None
) -> list[str]:
    """Check an amend of ``order`` to a new ``price`` and/or a new TOTAL ``size``.

    An amend effectively places the order again, so it passes the same gate as a new order
    (spec safety rule 8): the order as it would look after the amend goes through
    ``validate_order`` (tick, lot, minimum size and notional, significant figures, post-only
    and reduce-only rules). Before that it refuses a foreign order (no client ID: never touch
    an order we did not place), anything but a limit order, an order that is not resting or
    partially filled (a ``pending`` order's outcome is still unknown, D-034), an empty amend,
    and a new size that is not above the size already filled.

    Like ``validate_order`` it returns every problem found (empty list = valid), never
    raises, and fails closed on anything it cannot read (a float or float-derived price, a
    ``model_construct`` order with missing or contradictory fields).
    """
    errors: list[str] = []
    try:
        if getattr(order, "client_id", None) is None:
            errors.append(MSG_AMEND_FOREIGN)
        if getattr(order, "order_type", None) != OrderType.LIMIT:
            errors.append(MSG_AMEND_NOT_LIMIT)
        if getattr(order, "state", None) not in (OrderState.RESTING, OrderState.PARTIALLY_FILLED):
            errors.append(MSG_AMEND_STATE)
        if price is None and size is None:
            errors.append(MSG_AMEND_NOTHING)
        if size is not None:
            filled = getattr(order, "filled_size", None)
            if not (_is_finite_decimal(size) and size > 0):
                errors.append(MSG_AMEND_SIZE_NOT_DECIMAL)
            elif not (_is_finite_decimal(filled) and filled >= 0):
                errors.append("The order's filled size is not a valid number.")
            elif size <= filled:
                # Shrinking an order to (or below) what already filled cannot be expressed:
                # venues reject it or, worse, read it as "cancel the rest" with a new size.
                errors.append(
                    f"The new size {_fmt(size)} must be greater than the {_fmt(filled)} "
                    "already filled."
                )
        if errors:
            return errors
        # The order as it would be after the amend, built WITH validation: a float price, a
        # float-derived Decimal or contradictory fields fail here instead of reaching a venue.
        amended = OrderRequest(
            client_id=order.client_id,  # type: ignore[arg-type]  # not None: checked above
            venue=order.venue,
            account=order.account,
            symbol=order.symbol,
            side=order.side,
            order_type=order.order_type,
            time_in_force=order.time_in_force,
            post_only=order.post_only,
            reduce_only=order.reduce_only,
            price=order.price if price is None else price,  # type: ignore[arg-type]
            size=order.size if size is None else size,
        )
    except ValidationError as exc:
        # Field names only: pydantic's messages would echo the offending input values.
        fields = sorted({str(err["loc"][0]) if err["loc"] else "order" for err in exc.errors()})
        return [*errors, MSG_AMEND_INVALID.format(fields=", ".join(fields))]
    except Exception:  # never raise: an order we cannot even read is refused (fail closed)
        return [*errors, MSG_AMEND_INVALID.format(fields="unreadable order")]
    return validate_order(meta, amended)


def _is_perp_market(meta: MarketMeta, request: OrderRequest) -> bool:
    """True only when the metadata AND the order's symbol both describe a perp market."""
    if getattr(meta, "market_type", None) != MarketType.PERP:
        return False
    try:
        return parse_symbol(request.symbol).market_type == MarketType.PERP
    except (TypeError, ValueError):  # a symbol that does not parse (model_construct)
        return False
