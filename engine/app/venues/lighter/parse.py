"""Pure Lighter parsers: venue JSON (from ``jsonparse.loads``) in, domain models out. No I/O.

Number rules (Phase 2 contract §8.2):
- Prices and sizes that Lighter sends as STRINGS ("82736.1") are exact: kept as they are.
- Values sent as JSON NUMBERS (candle o/h/l/c/v, the daily volumes, some last prices) were
  computed in floating point and can carry noise such as ``88.12800000000004``. ``loads``
  keeps their text exactly; here they are rounded half-even to the market's own precision:
  prices to ``price_decimals``, base sizes to ``size_decimals``, quote volumes to
  ``supported_quote_decimals``.

Units (pinned by tests on recorded responses):
- ``maker_fee`` / ``taker_fee`` are PERCENT (orderBooks reference): "0.0280" -> 0.00028.
- ``current_funding_rate`` looks like PERCENT PER HOUR (docs/venues/lighter.md, open question
  1): "0.0012" -> 0.000012 per 1 h. Unconfirmed, so display-only (D-040, D-059).
- Times: envelope ``timestamp`` and trade ``timestamp`` in ms, book ``last_updated_at`` in us,
  ``GET /`` ``timestamp`` in seconds.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any, NamedTuple

from app.domain.enums import MarketType, Side, Timeframe
from app.domain.funding import funding_unit_confirmed
from app.domain.models import Candle, FundingRate, MarketMeta, Ticker, Trade
from app.domain.symbols import normalize_asset, perp_symbol, spot_symbol
from app.domain.types import MAX_DIGITS
from app.venues.common.jsonparse import dec, ms_to_dt, opt_dec, quantize_step, s_to_dt
from app.venues.common.symbol_map import MarketRef
from app.venues.errors import VenueDataError
from app.venues.lighter.constants import FUNDING_INTERVAL_HOURS, SPOT_QUOTES, VENUE

# Lighter's margin fractions are in 1/10,000 ("10x leverage -> 1000", docs/venues/lighter.md).
MARGIN_FRACTION_SCALE = Decimal(10000)
LEVERAGE_STEP = Decimal("0.01")
MAX_DECIMALS = 18  # sanity bound for price/size decimals (Lighter uses 0-6)
ONE_HOUR = timedelta(hours=1)

Level = tuple[Decimal, Decimal]


# --------------------------------------------------------------------------- small readers


def require_int(value: object, *, field: str) -> int:
    """A JSON integer (a bool is not one). Lighter ids, decimals, nonces and times."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise VenueDataError(f"expected a whole number, got {type(value).__name__}", field=field)
    return value


def require_dict(value: object, *, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise VenueDataError(f"expected an object, got {type(value).__name__}", field=field)
    return value


def require_list(value: object, *, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise VenueDataError(f"expected a list, got {type(value).__name__}", field=field)
    return value


def step(decimals: int) -> Decimal:
    """10^-decimals as an exact Decimal: 3 -> 0.001, 0 -> 1."""
    return Decimal(1).scaleb(-decimals)


def venue_number(value: object, *, step_size: Decimal, field: str) -> Decimal:
    """A Lighter number: a string is the venue's exact text; a JSON number is rounded
    half-even to ``step_size`` (it may carry floating-point noise)."""
    number = dec(value, field=field, venue=VENUE)
    if isinstance(value, str):
        return number
    return quantize_step(number, step_size)


def opt_price(value: object, *, step_size: Decimal, field: str) -> Decimal | None:
    """A price that may be absent: None, "" and 0 all mean "no price" (Lighter sends "" for
    the bid/ask of a market without orders, and "0.000" as the last price of a new market)."""
    if value is None or value == "":
        return None
    price = venue_number(value, step_size=step_size, field=field)
    return price if price > 0 else None


def channel_parts(channel: object) -> list[str]:
    """``"order_book:1"`` -> ["order_book", "1"]; ``"candle:1:1m"`` -> ["candle", "1", "1m"]."""
    if not isinstance(channel, str) or ":" not in channel:
        raise VenueDataError(f"unexpected channel {channel!r}", field="channel")
    return channel.split(":")


def channel_market_id(channel: object) -> int:
    parts = channel_parts(channel)
    try:
        return int(parts[1])
    except ValueError:
        raise VenueDataError(f"no market id in channel {channel!r}", field="channel") from None


def parse_status(body: object) -> datetime:
    """``GET /`` -> the venue's clock (its ``timestamp`` is in SECONDS)."""
    data = require_dict(body, field="status")
    return s_to_dt(require_int(data.get("timestamp"), field="status.timestamp"))


# --------------------------------------------------------------------------- markets


@dataclass(frozen=True)
class LighterMarket:
    """One tradable Lighter market: its MarketMeta plus what the streams need."""

    meta: MarketMeta
    market_id: int  # the venue key every channel and REST call uses
    venue_symbol: str  # Lighter's own name: "SOL", "1000PEPE", "LIT/USDC", "rhQQQ/USDC"
    tick: Decimal  # 10^-price_decimals
    lot: Decimal  # 10^-size_decimals
    quote_step: Decimal  # 10^-supported_quote_decimals (quote volumes)

    @property
    def symbol(self) -> str:
        return self.meta.symbol

    @property
    def market_type(self) -> MarketType:
        return self.meta.market_type

    @property
    def ref(self) -> MarketRef:
        return MarketRef(
            symbol=self.meta.symbol,
            venue_symbol=self.venue_symbol,
            market_type=self.meta.market_type,
            venue_key=self.market_id,
        )


@dataclass(frozen=True)
class MarketsParse:
    markets: list[LighterMarket]
    # Left out on purpose (inactive, frozen, hidden, force-reduce-only, a quote we do not
    # list): (venue name, reason). Normal; logged at debug level.
    excluded: list[tuple[str, str]]
    # Could not be represented safely (a name that is not a plain asset code, numbers that do
    # not parse, decimals that disagree): (venue name, reason). Logged as a warning.
    invalid: list[tuple[str, str]]


class _Excluded(Exception):
    """A market the rules leave out (not an error)."""


def parse_markets(body: object) -> MarketsParse:
    """``GET /api/v1/orderBookDetails?filter=all`` -> the markets we keep.

    Perps come from ``order_book_details``, spot from ``spot_order_book_details``. Kept only
    when active, not frozen, not hidden, not force-reduce-only, and when the supported
    decimals equal the decimals (otherwise the order gate's tick/lot would be wrong)."""
    data = require_dict(body, field="orderBookDetails")
    sources = (
        (MarketType.PERP, require_list(data.get("order_book_details"), field="order_book_details")),
        (
            MarketType.SPOT,
            require_list(data.get("spot_order_book_details", []), field="spot_order_book_details"),
        ),
    )
    markets: list[LighterMarket] = []
    excluded: list[tuple[str, str]] = []
    invalid: list[tuple[str, str]] = []
    for market_type, rows in sources:
        for row in rows:
            name = str(row.get("symbol")) if isinstance(row, dict) else "?"
            try:
                markets.append(parse_market(row, market_type))
            except _Excluded as reason:
                excluded.append((name, str(reason)))
            except (VenueDataError, ValueError, KeyError, TypeError) as exc:
                invalid.append((name, str(exc) or type(exc).__name__))
    return MarketsParse(markets=markets, excluded=excluded, invalid=invalid)


def parse_market(row: object, market_type: MarketType) -> LighterMarket:
    """One ``orderBookDetails`` entry. Raises ``_Excluded`` for a market the rules leave out,
    ``VenueDataError`` / ``ValueError`` for one that cannot be represented safely."""
    data = require_dict(row, field="market")
    name = data.get("symbol")
    if not isinstance(name, str):
        raise VenueDataError("missing symbol", field="market.symbol")
    if data.get("market_type") != market_type.value:
        raise VenueDataError(
            f"market_type {data.get('market_type')!r} in the {market_type.value} list",
            field="market.market_type",
        )
    if data.get("status") != "active":
        raise _Excluded(f"status {data.get('status')}")
    if data.get("is_frozen") is True:
        raise _Excluded("frozen")
    config = data.get("market_config")
    if isinstance(config, dict):  # perps only; spot entries have none
        if config.get("hidden") is True:
            raise _Excluded("hidden")
        if config.get("force_reduce_only") is True:
            raise _Excluded("force reduce-only")
    market_id = require_int(data.get("market_id"), field="market.market_id")
    price_decimals = _decimals(data, "price_decimals")
    size_decimals = _decimals(data, "size_decimals")
    quote_decimals = _decimals(data, "supported_quote_decimals")
    if _decimals(data, "supported_price_decimals") != price_decimals or (
        _decimals(data, "supported_size_decimals") != size_decimals
    ):
        raise VenueDataError(
            "supported_price/size_decimals differ from price/size_decimals", field="market"
        )

    if market_type == MarketType.PERP:
        symbol = perp_symbol(name)  # ValueError for a name that is not a plain asset code
        base, quote = normalize_asset(name), "USDC"  # Lighter perps settle in USDC (D-027)
    else:
        parts = name.split("/")
        if len(parts) != 2:
            raise VenueDataError(f"spot symbol {name!r} is not BASE/QUOTE", field="market.symbol")
        base, quote = normalize_asset(parts[0]), normalize_asset(parts[1])
        if quote not in SPOT_QUOTES:
            raise _Excluded(f"quote {quote} (only USDC and USDT spot is listed, D-061)")
        symbol = spot_symbol(base, quote)

    meta = MarketMeta(
        venue=VENUE,
        symbol=symbol,
        market_type=market_type,
        base=base,
        quote=quote,
        tick_size=step(price_decimals),
        lot_size=step(size_decimals),
        min_size=dec(data.get("min_base_amount"), field="min_base_amount", venue=VENUE),
        min_notional=dec(data.get("min_quote_amount"), field="min_quote_amount", venue=VENUE),
        max_leverage=_max_leverage(data) if market_type == MarketType.PERP else None,
        # Percent in the venue (orderBooks reference): "0.0280" % = 0.00028 as a fraction.
        maker_fee=_fee(data, "maker_fee"),
        taker_fee=_fee(data, "taker_fee"),
    )
    return LighterMarket(
        meta=meta,
        market_id=market_id,
        venue_symbol=name,
        tick=step(price_decimals),
        lot=step(size_decimals),
        quote_step=step(quote_decimals),
    )


def _decimals(data: Mapping[str, Any], field: str) -> int:
    value = require_int(data.get(field), field=field)
    if not 0 <= value <= MAX_DECIMALS:
        raise VenueDataError(f"{value} is outside 0..{MAX_DECIMALS}", field=field)
    return value


def _fee(data: Mapping[str, Any], field: str) -> Decimal | None:
    percent = opt_dec(data.get(field), field=field, venue=VENUE)
    return None if percent is None else percent.scaleb(-2)  # exact: no rounding


def _max_leverage(data: Mapping[str, Any]) -> Decimal | None:
    """10000 / min_initial_margin_fraction, rounded DOWN to 0.01 (never overstate it).

    0 (or absent) means the venue gives no initial-margin floor: no leverage figure."""
    fraction = opt_dec(
        data.get("min_initial_margin_fraction"), field="min_initial_margin_fraction", venue=VENUE
    )
    if fraction is None or fraction <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = MAX_DIGITS
        leverage = (MARGIN_FRACTION_SCALE / fraction).quantize(LEVERAGE_STEP, rounding=ROUND_DOWN)
    # normalize(): "50.00" -> "50", "15.01" stays; the API prints it in plain notation.
    return leverage.normalize() if leverage > 0 else None


# --------------------------------------------------------------------------- tickers


class ParsedTicker(NamedTuple):
    ticker: Ticker
    crossed: bool  # the venue reported bid >= ask: both were dropped (the caller logs it)


def parse_stats(row: object, market: LighterMarket, ts: datetime) -> ParsedTicker:
    """One ``market_stats`` (perp) or ``spot_market_stats`` (spot) row -> Ticker.

    ``ts`` is the envelope ``timestamp`` of the message that last updated this market."""
    data = require_dict(row, field="market_stats")
    tick = market.tick
    bid = opt_price(data.get("best_bid_price"), step_size=tick, field="best_bid_price")
    ask = opt_price(data.get("best_ask_price"), step_size=tick, field="best_ask_price")
    crossed = bid is not None and ask is not None and bid >= ask
    if crossed:
        bid = ask = None  # contract §6.5: a crossed pair is never a market; keep the rest
    volume = data.get("daily_quote_token_volume")
    funding = None
    mark = None
    if market.market_type == MarketType.PERP:
        mark = opt_price(data.get("mark_price"), step_size=tick, field="mark_price")
        funding = parse_funding(data, market, ts)
    ticker = Ticker(
        venue=VENUE,
        symbol=market.symbol,
        bid=bid,
        ask=ask,
        mid=opt_price(data.get("mid_price"), step_size=tick, field="mid_price"),
        last=opt_price(data.get("last_trade_price"), step_size=tick, field="last_trade_price"),
        mark=mark,
        volume_24h_quote=(
            None
            if volume is None or volume == ""
            else venue_number(volume, step_size=market.quote_step, field="daily_quote_token_volume")
        ),
        funding=funding,
        ts=ts,
    )
    return ParsedTicker(ticker=ticker, crossed=crossed)


def parse_funding(
    data: Mapping[str, Any], market: LighterMarket, ts: datetime
) -> FundingRate | None:
    """``current_funding_rate`` (the estimate for the running hour) -> FundingRate.

    The venue value looks like percent per hour, so it is divided by 100 BEFORE the model is
    built (D-040): "0.0012" -> 0.000012 per 1 h. Positive = longs pay. ``funding_timestamp``
    (ms) is the LAST payment, so the next one is an hour later. None when the row has no rate."""
    percent = opt_dec(data.get("current_funding_rate"), field="current_funding_rate", venue=VENUE)
    if percent is None:
        return None
    last_paid = data.get("funding_timestamp")
    next_time = None
    if last_paid not in (None, 0):
        next_time = ms_to_dt(require_int(last_paid, field="funding_timestamp")) + ONE_HOUR
    return FundingRate(
        venue=VENUE,
        symbol=market.symbol,
        rate=percent.scaleb(-2),  # percent -> fraction, exact
        interval_hours=FUNDING_INTERVAL_HOURS,
        next_funding_time=next_time,
        ts=ts,
        unit_confirmed=funding_unit_confirmed(VENUE),
    )


# --------------------------------------------------------------------------- books


def parse_levels(levels: object, market: LighterMarket, *, field: str) -> list[Level]:
    """``[{"price": "82736.1", "size": "0.09509"}, ...]`` -> [(price, size)]. A size of 0
    means "delete this level" (L2Book.set_level handles it)."""
    parsed: list[Level] = []
    for level in require_list(levels, field=field):
        item = require_dict(level, field=field)
        parsed.append(
            (
                venue_number(item.get("price"), step_size=market.tick, field=f"{field}.price"),
                venue_number(item.get("size"), step_size=market.lot, field=f"{field}.size"),
            )
        )
    return parsed


# --------------------------------------------------------------------------- trades


def parse_trade(row: object, market: LighterMarket) -> Trade:
    """One entry of ``trades[]`` or ``liquidation_trades[]``.

    The taker side: ``is_maker_ask`` true means the resting order was the ask (the maker
    sold), so the taker BOUGHT."""
    data = require_dict(row, field="trade")
    maker_ask = data.get("is_maker_ask")
    if not isinstance(maker_ask, bool):
        raise VenueDataError("is_maker_ask must be true or false", field="trade.is_maker_ask")
    trade_id = data.get("trade_id_str")
    if not isinstance(trade_id, str) or not trade_id:
        trade_id = str(require_int(data.get("trade_id"), field="trade.trade_id"))
    return Trade(
        venue=VENUE,
        symbol=market.symbol,
        trade_id=trade_id,
        price=venue_number(data.get("price"), step_size=market.tick, field="trade.price"),
        size=venue_number(data.get("size"), step_size=market.lot, field="trade.size"),
        side=Side.BUY if maker_ask else Side.SELL,
        ts=ms_to_dt(require_int(data.get("timestamp"), field="trade.timestamp")),
    )


def trade_order_key(trade: Trade) -> tuple[datetime, int]:
    """Oldest first; trades in one block share a timestamp, so the id breaks the tie."""
    trade_id = trade.trade_id or ""
    return trade.ts, int(trade_id) if trade_id.isdigit() else 0


# --------------------------------------------------------------------------- candles


def candle_rows(body: object) -> list[dict[str, Any]]:
    """``GET /api/v1/candles`` -> its rows (``{"code":200,"r":"1m","c":[...]}``)."""
    data = require_dict(body, field="candles")
    return [require_dict(row, field="candle") for row in require_list(data.get("c"), field="c")]


def parse_candle(
    row: object, market: LighterMarket, timeframe: Timeframe, *, closed: bool
) -> Candle:
    """One ``{"t","o","h","l","c","v","V","i"}`` row (REST or WebSocket).

    o/h/l/c/v are JSON numbers: prices are rounded to the tick, the base volume to the lot.
    "Zero values are omitted" (candles reference): a missing ``v`` is a volume of 0."""
    data = require_dict(row, field="candle")

    def price(key: str) -> Decimal:
        return venue_number(data.get(key), step_size=market.tick, field=f"candle.{key}")

    volume = data.get("v", 0)
    return Candle(
        venue=VENUE,
        symbol=market.symbol,
        timeframe=timeframe,
        open_time=ms_to_dt(require_int(data.get("t"), field="candle.t")),
        open=price("o"),
        high=price("h"),
        low=price("l"),
        close=price("c"),
        volume=venue_number(volume, step_size=market.lot, field="candle.v"),
        closed=closed,
    )


def newest_by_time(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows sorted by ``t`` ascending, one per ``t`` (the last one seen wins)."""
    by_time: dict[int, dict[str, Any]] = {}
    for row in rows:
        by_time[require_int(row.get("t"), field="candle.t")] = row
    return [by_time[t] for t in sorted(by_time)]
