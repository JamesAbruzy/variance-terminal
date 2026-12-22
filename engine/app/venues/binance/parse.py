"""Pure Binance parsers: venue JSON in (parsed by ``jsonparse.loads``), domain models out.

No I/O and no state, so the recorded fixtures test every rule here directly. Every number is
read with ``jsonparse.dec`` (a string or a Decimal, never a float) and every time with an
explicit unit (Binance uses milliseconds everywhere).

Markets (D-027, D-055, D-061):
- USDⓈ-M futures: only ``PERPETUAL`` + ``TRADING`` + ASCII symbol + ``marginAsset ==
  quoteAsset``. USDT-settled -> ``BASE-PERP``; USDC-settled with an allowlisted base ->
  ``BASE-USDC-PERP``; everything else (ETHBTC, BTCUSD1, BTCU, other USDC perps, TradFi perps,
  dated contracts, SETTLING) is left out. A market whose ``minPrice`` / ``minQty`` is not on
  its tick / step grid is left out too: Binance anchors those grids at the minimum, our order
  gate at zero, and they only agree when the minimum sits on the grid.
- Spot: ``TRADING`` + ``isSpotTradingAllowed`` + quote USDT or USDC + ASCII symbol.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from app.domain.enums import MarketType, Side, Timeframe, VenueId
from app.domain.funding import funding_unit_confirmed
from app.domain.models import Candle, FundingRate, MarketMeta, Ticker, Trade
from app.domain.symbols import USDC_PERP_BASES, normalize_asset, perp_symbol, spot_symbol
from app.domain.types import MAX_DIGITS
from app.venues.common.candles import closed_flags
from app.venues.common.jsonparse import dec, ms_to_dt, opt_dec
from app.venues.common.symbol_map import MarketRef
from app.venues.errors import VenueDataError

VENUE = VenueId.BINANCE
SPOT_QUOTES = frozenset({"USDT", "USDC"})  # D-061: other quote assets are not listed

Level = tuple[Decimal, Decimal]  # (price, size)


def _data_error(message: str, field: str) -> VenueDataError:
    return VenueDataError(message, field=field, venue=VENUE)


def _dict(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _data_error(f"expected an object, got {type(value).__name__}", field)
    return value


def _list(value: object, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise _data_error(f"expected a list, got {type(value).__name__}", field)
    return value


def _int(value: object, field: str) -> int:
    # bool is an int subclass in Python: True is not the number 1 here.
    if isinstance(value, bool) or not isinstance(value, int):
        raise _data_error(f"expected a whole number, got {type(value).__name__}", field)
    return value


def _bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise _data_error(f"expected true or false, got {type(value).__name__}", field)
    return value


def _str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise _data_error(f"expected text, got {type(value).__name__}", field)
    return value


def _ms(value: object, field: str) -> datetime:
    return ms_to_dt(_int(value, field))


def on_grid(value: Decimal, step: Decimal) -> bool:
    """True when ``value`` is a whole number of ``step``s (exact Decimal arithmetic)."""
    if step <= 0:
        return False
    try:
        with localcontext() as ctx:
            ctx.prec = MAX_DIGITS
            return value % step == 0
    except InvalidOperation:  # the quotient does not fit 50 digits: certainly not usable
        return False


# --------------------------------------------------------------------------- markets


@dataclass(frozen=True)
class ParsedMarkets:
    """One product's markets, plus what was left out and why (for the log)."""

    metas: tuple[MarketMeta, ...]
    refs: tuple[MarketRef, ...]
    excluded: tuple[str, ...]  # left out on purpose: "ETHBTC (quote BTC)"
    off_grid: tuple[str, ...]  # minPrice / minQty not on the tick / step grid (D-061)
    invalid: tuple[str, ...]  # could not be parsed: counted as parse errors
    server_weight_limit: int | None  # REQUEST_WEIGHT per minute from rateLimits


def _filters(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for item in _list(raw.get("filters"), "filters"):
        entry = _dict(item, "filters")
        found[_str(entry.get("filterType"), "filterType")] = entry
    return found


def _filter(filters: Mapping[str, dict[str, Any]], name: str) -> dict[str, Any]:
    if name not in filters:
        raise _data_error(f"no {name} filter", name)
    return filters[name]


def server_weight_limit(info: Mapping[str, Any]) -> int | None:
    """The REQUEST_WEIGHT limit per 1 minute from exchangeInfo.rateLimits (None if absent)."""
    rate_limits = info.get("rateLimits")
    if not isinstance(rate_limits, list):
        return None
    for item in rate_limits:
        if (
            isinstance(item, dict)
            and item.get("rateLimitType") == "REQUEST_WEIGHT"
            and item.get("interval") == "MINUTE"
            and item.get("intervalNum") == 1
            and isinstance(item.get("limit"), int)
            and not isinstance(item.get("limit"), bool)
            and item["limit"] > 0
        ):
            return int(item["limit"])
    return None


def _symbols(info: object) -> list[Any]:
    return _list(_dict(info, "exchangeInfo").get("symbols"), "symbols")


def parse_futures_markets(info: object) -> ParsedMarkets:
    """``GET /fapi/v1/exchangeInfo`` -> the representable USDⓈ-M perps."""
    metas: list[MarketMeta] = []
    refs: list[MarketRef] = []
    excluded: list[str] = []
    off_grid: list[str] = []
    invalid: list[str] = []
    for raw in _symbols(info):
        name = raw.get("symbol") if isinstance(raw, dict) else None
        if not isinstance(name, str):
            invalid.append(repr(name)[:40])
            continue
        try:
            contract, status = raw.get("contractType"), raw.get("status")
            if contract != "PERPETUAL" or status != "TRADING":
                excluded.append(f"{name} ({contract}, {status})")
                continue
            if not name.isascii():
                excluded.append(f"{name} (non-ASCII)")
                continue
            quote = _str(raw.get("quoteAsset"), "quoteAsset")
            if _str(raw.get("marginAsset"), "marginAsset") != quote:
                excluded.append(f"{name} (margin {raw.get('marginAsset')} != quote {quote})")
                continue
            try:
                base = normalize_asset(_str(raw.get("baseAsset"), "baseAsset"))
            except ValueError:
                excluded.append(f"{name} (base asset not representable)")
                continue
            if quote == "USDT":
                symbol = perp_symbol(base)  # BASE-PERP is the USDT perp on Binance (D-027)
            elif quote == "USDC" and base in USDC_PERP_BASES:
                symbol = perp_symbol(base, "USDC")  # D-055: six bases only
            else:
                excluded.append(f"{name} (quote {quote})")
                continue
            filters = _filters(raw)
            price, lot = _filter(filters, "PRICE_FILTER"), _filter(filters, "LOT_SIZE")
            tick = dec(price.get("tickSize"), field="tickSize", venue=VENUE)
            min_price = dec(price.get("minPrice"), field="minPrice", venue=VENUE)
            step = dec(lot.get("stepSize"), field="stepSize", venue=VENUE)
            min_qty = dec(lot.get("minQty"), field="minQty", venue=VENUE)
            min_notional = dec(
                _filter(filters, "MIN_NOTIONAL").get("notional"), field="notional", venue=VENUE
            )
            if not on_grid(min_price, tick) or not on_grid(min_qty, step):
                off_grid.append(name)
                continue
            metas.append(
                MarketMeta(
                    venue=VENUE,
                    symbol=symbol,
                    market_type=MarketType.PERP,
                    base=base,
                    quote=quote,
                    tick_size=tick,
                    lot_size=step,
                    min_size=min_qty,
                    min_notional=min_notional,
                    max_leverage=None,  # not public (leverageBracket needs a key)
                    maker_fee=None,  # account-specific; arrives with keys (D-060)
                    taker_fee=None,
                )
            )
            refs.append(MarketRef(symbol, name, MarketType.PERP, name))
        except (VenueDataError, ValueError, TypeError) as exc:
            invalid.append(f"{name} ({exc})"[:120])
    return ParsedMarkets(
        tuple(metas),
        tuple(refs),
        tuple(excluded),
        tuple(off_grid),
        tuple(invalid),
        server_weight_limit(_dict(info, "exchangeInfo")),
    )


def parse_spot_markets(info: object) -> ParsedMarkets:
    """``GET /api/v3/exchangeInfo`` -> the spot pairs quoted in USDT or USDC."""
    metas: list[MarketMeta] = []
    refs: list[MarketRef] = []
    excluded: list[str] = []
    invalid: list[str] = []
    for raw in _symbols(info):
        name = raw.get("symbol") if isinstance(raw, dict) else None
        if not isinstance(name, str):
            invalid.append(repr(name)[:40])
            continue
        try:
            if raw.get("status") != "TRADING" or raw.get("isSpotTradingAllowed") is not True:
                excluded.append(f"{name} (not spot-tradable)")
                continue
            quote = _str(raw.get("quoteAsset"), "quoteAsset")
            if quote not in SPOT_QUOTES:
                excluded.append(f"{name} (quote {quote})")
                continue
            if not name.isascii():
                excluded.append(f"{name} (non-ASCII)")
                continue
            try:
                base = normalize_asset(_str(raw.get("baseAsset"), "baseAsset"))
            except ValueError:
                excluded.append(f"{name} (base asset not representable)")
                continue
            filters = _filters(raw)
            price, lot = _filter(filters, "PRICE_FILTER"), _filter(filters, "LOT_SIZE")
            # Newer pairs carry NOTIONAL, older ones MIN_NOTIONAL (docs/venues/binance.md).
            notional = filters.get("NOTIONAL") or _filter(filters, "MIN_NOTIONAL")
            symbol = spot_symbol(base, quote)
            metas.append(
                MarketMeta(
                    venue=VENUE,
                    symbol=symbol,
                    market_type=MarketType.SPOT,
                    base=base,
                    quote=quote,
                    tick_size=dec(price.get("tickSize"), field="tickSize", venue=VENUE),
                    lot_size=dec(lot.get("stepSize"), field="stepSize", venue=VENUE),
                    min_size=dec(lot.get("minQty"), field="minQty", venue=VENUE),
                    min_notional=dec(notional.get("minNotional"), field="minNotional", venue=VENUE),
                    max_leverage=None,
                    maker_fee=None,
                    taker_fee=None,
                )
            )
            refs.append(MarketRef(symbol, name, MarketType.SPOT, name))
        except (VenueDataError, ValueError, TypeError) as exc:
            invalid.append(f"{name} ({exc})"[:120])
    return ParsedMarkets(
        tuple(metas),
        tuple(refs),
        tuple(excluded),
        (),  # spot grids are anchored at zero, like our order gate
        tuple(invalid),
        server_weight_limit(_dict(info, "exchangeInfo")),
    )


# --------------------------------------------------------------------------- time and funding


def parse_server_time(body: object) -> datetime:
    """``GET /fapi/v1/time`` -> the venue's clock."""
    return _ms(_dict(body, "time").get("serverTime"), "serverTime")


def parse_funding_intervals(rows: object) -> tuple[dict[str, int], int]:
    """``GET /fapi/v1/fundingInfo`` -> {Binance symbol: fundingIntervalHours}, bad rows.

    A symbol missing here gets no funding at all: 8 h is NOT a safe default (most crypto
    perps were on 4 h when observed)."""
    intervals: dict[str, int] = {}
    errors = 0
    for row in _list(rows, "fundingInfo"):
        try:
            entry = _dict(row, "fundingInfo")
            hours = _int(entry.get("fundingIntervalHours"), "fundingIntervalHours")
            if hours <= 0:
                raise _data_error(f"interval {hours} h", "fundingIntervalHours")
            intervals[_str(entry.get("symbol"), "symbol")] = hours
        except VenueDataError:
            errors += 1
    return intervals, errors


def parse_premium_index(row: object, symbol: str, interval_hours: int) -> FundingRate:
    """One ``GET /fapi/v1/premiumIndex`` row -> the current funding rate.

    ``lastFundingRate`` is already a signed fraction per funding interval (0.0001 = 1 bp,
    positive = longs pay), so it is used as is (D-040); the interval comes from fundingInfo."""
    entry = _dict(row, "premiumIndex")
    next_ms = _int(entry.get("nextFundingTime"), "nextFundingTime")
    return FundingRate(
        venue=VENUE,
        symbol=symbol,
        rate=dec(entry.get("lastFundingRate"), field="lastFundingRate", venue=VENUE),
        interval_hours=interval_hours,
        next_funding_time=ms_to_dt(next_ms) if next_ms > 0 else None,  # 0 = none scheduled
        ts=_ms(entry.get("time"), "time"),
        unit_confirmed=funding_unit_confirmed(VENUE),
    )


# --------------------------------------------------------------------------- order books


@dataclass(frozen=True)
class DepthSnapshot:
    """``GET .../depth``: the book as of ``last_update_id``."""

    last_update_id: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    event_time: datetime | None  # futures only ("E")


@dataclass(frozen=True)
class DepthEvent:
    """One ``depthUpdate``: absolute sizes for the levels that changed (size 0 = delete)."""

    first_id: int  # U
    final_id: int  # u
    prev_final_id: int | None  # pu: the previous event's u (futures only)
    event_time: datetime  # E
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    received_at: datetime  # our receive time (not venue data)


def _levels(rows: object, field: str) -> tuple[Level, ...]:
    levels: list[Level] = []
    for row in _list(rows, field):
        pair = _list(row, field)
        if len(pair) != 2:
            raise _data_error(f"a level needs [price, size], got {len(pair)} items", field)
        levels.append(
            (
                dec(pair[0], field=f"{field}.price", venue=VENUE),
                dec(pair[1], field=f"{field}.size", venue=VENUE),
            )
        )
    return tuple(levels)


def parse_depth_snapshot(body: object) -> DepthSnapshot:
    entry = _dict(body, "depth")
    event_ms = entry.get("E")
    return DepthSnapshot(
        last_update_id=_int(entry.get("lastUpdateId"), "lastUpdateId"),
        bids=_levels(entry.get("bids"), "bids"),
        asks=_levels(entry.get("asks"), "asks"),
        event_time=_ms(event_ms, "E") if event_ms is not None else None,
    )


def parse_depth_event(data: object, received_at: datetime, *, futures: bool) -> DepthEvent:
    entry = _dict(data, "depthUpdate")
    if entry.get("e") != "depthUpdate":
        raise _data_error(f"unexpected event {entry.get('e')!r}", "e")
    return DepthEvent(
        first_id=_int(entry.get("U"), "U"),
        final_id=_int(entry.get("u"), "u"),
        prev_final_id=_int(entry.get("pu"), "pu") if futures else None,
        event_time=_ms(entry.get("E"), "E"),
        bids=_levels(entry.get("b"), "b"),
        asks=_levels(entry.get("a"), "a"),
        received_at=received_at,
    )


# --------------------------------------------------------------------------- trades and candles


def parse_agg_trade(data: object, symbol: str) -> tuple[int, Trade]:
    """One ``aggTrade`` -> (aggregate trade id, Trade).

    ``m`` = "the buyer is the maker", so the TAKER sold when it is true."""
    entry = _dict(data, "aggTrade")
    agg_id = _int(entry.get("a"), "a")
    trade = Trade(
        venue=VENUE,
        symbol=symbol,
        trade_id=str(agg_id),
        price=dec(entry.get("p"), field="p", venue=VENUE),
        size=dec(entry.get("q"), field="q", venue=VENUE),
        side=Side.SELL if _bool(entry.get("m"), "m") else Side.BUY,
        ts=_ms(entry.get("T"), "T"),
    )
    return agg_id, trade


def parse_ws_kline(data: object, symbol: str, timeframe: Timeframe) -> Candle:
    """One ``kline`` event -> the bar; ``closed`` is the venue's own ``k.x`` (D-062)."""
    k = _dict(_dict(data, "kline").get("k"), "k")
    interval = k.get("i")
    if interval != Timeframe(timeframe).value:
        raise _data_error(f"interval {interval!r} is not {Timeframe(timeframe).value}", "k.i")
    return Candle(
        venue=VENUE,
        symbol=symbol,
        timeframe=timeframe,
        open_time=_ms(k.get("t"), "k.t"),
        open=dec(k.get("o"), field="k.o", venue=VENUE),
        high=dec(k.get("h"), field="k.h", venue=VENUE),
        low=dec(k.get("l"), field="k.l", venue=VENUE),
        close=dec(k.get("c"), field="k.c", venue=VENUE),
        volume=dec(k.get("v"), field="k.v", venue=VENUE),  # base-asset volume
        closed=_bool(k.get("x"), "k.x"),
    )


def parse_rest_klines(
    rows: object, symbol: str, timeframe: Timeframe, venue_now: datetime | None
) -> tuple[list[Candle], int]:
    """``GET .../klines`` -> (candles ascending by open time, rows skipped).

    A row is ``[openTime, open, high, low, close, volume, closeTime, ...]``. ``closed`` comes
    from the venue clock (D-062): ``open_time + timeframe <= venue now``; without a clock yet,
    only the newest candle is open."""
    by_open: dict[datetime, Candle] = {}
    errors = 0
    for row in _list(rows, "klines"):
        try:
            item = _list(row, "klines")
            if len(item) < 6:
                raise _data_error(f"a kline needs 6+ items, got {len(item)}", "klines")
            open_time = _ms(item[0], "openTime")
            by_open[open_time] = Candle(
                venue=VENUE,
                symbol=symbol,
                timeframe=timeframe,
                open_time=open_time,
                open=dec(item[1], field="open", venue=VENUE),
                high=dec(item[2], field="high", venue=VENUE),
                low=dec(item[3], field="low", venue=VENUE),
                close=dec(item[4], field="close", venue=VENUE),
                volume=dec(item[5], field="volume", venue=VENUE),
                closed=False,  # set below, once the newest row is known
            )
        except (VenueDataError, ValueError):
            errors += 1
    ordered = [by_open[key] for key in sorted(by_open)]
    flags = closed_flags([c.open_time for c in ordered], timeframe, venue_now)
    return [c.evolve(closed=flag) for c, flag in zip(ordered, flags, strict=True)], errors


# --------------------------------------------------------------------------- tickers


@dataclass(frozen=True)
class TickerBatch:
    tickers: tuple[Ticker, ...]
    errors: int  # rows skipped because they did not parse
    crossed: tuple[str, ...]  # markets whose bid >= ask (bid and ask dropped, row kept)


def rows_by_symbol(rows: object, field: str) -> dict[str, dict[str, Any]]:
    """A bulk response (a list of objects with a ``symbol``) keyed by Binance symbol."""
    found: dict[str, dict[str, Any]] = {}
    for row in _list(rows, field):
        if isinstance(row, dict) and isinstance(row.get("symbol"), str):
            found[row["symbol"]] = row
    return found


def _price_or_none(row: Mapping[str, Any] | None, key: str) -> Decimal | None:
    """A price field, or None when absent or 0 (Binance's "no price", e.g. an empty side)."""
    if row is None:
        return None
    value = opt_dec(row.get(key), field=key, venue=VENUE)
    if value is None or value == 0:
        return None
    if value < 0:
        raise _data_error(f"negative price {value}", key)
    return value


def _bid_ask(
    book: Mapping[str, Any] | None, symbol: str, crossed: list[str]
) -> tuple[Decimal | None, Decimal | None]:
    bid, ask = _price_or_none(book, "bidPrice"), _price_or_none(book, "askPrice")
    if bid is not None and ask is not None and bid >= ask:
        crossed.append(symbol)  # never a real market: drop the pair, keep the rest of the row
        return None, None
    return bid, ask


def build_futures_tickers(
    stats_24h: object,
    book_tickers: object,
    premium_index: object,
    *,
    refs: Iterable[MarketRef],
    intervals: Mapping[str, int],
    received_at: datetime,
) -> TickerBatch:
    """Join the three bulk futures responses by symbol into one Ticker per listed perp.

    bid/ask from bookTicker, last and 24 h quote volume from ticker/24hr, mark and funding from
    premiumIndex (funding only when fundingInfo gave the symbol's interval). ``ts`` is the
    newest venue time among the rows used."""
    stats = rows_by_symbol(stats_24h, "ticker/24hr")
    books = rows_by_symbol(book_tickers, "bookTicker")
    premiums = rows_by_symbol(premium_index, "premiumIndex")
    tickers: list[Ticker] = []
    crossed: list[str] = []
    errors = 0
    for ref in refs:
        if ref.market_type != MarketType.PERP:
            continue
        key = ref.venue_symbol
        stat, book, premium = stats.get(key), books.get(key), premiums.get(key)
        if stat is None and book is None and premium is None:
            continue  # not covered by the bulk sources
        try:
            bid, ask = _bid_ask(book, ref.symbol, crossed)
            times = [_ms(row["time"], "time") for row in (book, premium) if row and "time" in row]
            funding = None
            if premium is not None and key in intervals and premium.get("lastFundingRate"):
                funding = parse_premium_index(premium, ref.symbol, intervals[key])
            tickers.append(
                Ticker(
                    venue=VENUE,
                    symbol=ref.symbol,
                    bid=bid,
                    ask=ask,
                    mid=None,  # Binance publishes no mid; the hub computes it from bid/ask
                    last=_price_or_none(stat, "lastPrice"),
                    mark=_price_or_none(premium, "markPrice"),
                    volume_24h_quote=opt_dec(
                        stat.get("quoteVolume"), field="quoteVolume", venue=VENUE
                    )
                    if stat
                    else None,
                    funding=funding,
                    ts=max(times) if times else received_at,
                )
            )
        except (VenueDataError, ValueError, KeyError, TypeError):
            errors += 1
    return TickerBatch(tuple(tickers), errors, tuple(crossed))


def build_spot_tickers(
    mini_24h: object,
    book_tickers: object,
    *,
    refs: Iterable[MarketRef],
    received_at: datetime,
) -> TickerBatch:
    """Join spot ticker/24hr (type=MINI) and bookTicker into one Ticker per listed pair.

    Spot bookTicker carries no time, so ``ts`` is the receive time."""
    stats = rows_by_symbol(mini_24h, "ticker/24hr")
    books = rows_by_symbol(book_tickers, "bookTicker")
    tickers: list[Ticker] = []
    crossed: list[str] = []
    errors = 0
    for ref in refs:
        if ref.market_type != MarketType.SPOT:
            continue
        stat, book = stats.get(ref.venue_symbol), books.get(ref.venue_symbol)
        if stat is None and book is None:
            continue
        try:
            bid, ask = _bid_ask(book, ref.symbol, crossed)
            tickers.append(
                Ticker(
                    venue=VENUE,
                    symbol=ref.symbol,
                    bid=bid,
                    ask=ask,
                    last=_price_or_none(stat, "lastPrice"),
                    volume_24h_quote=opt_dec(
                        stat.get("quoteVolume"), field="quoteVolume", venue=VENUE
                    )
                    if stat
                    else None,
                    ts=received_at,
                )
            )
        except (VenueDataError, ValueError, KeyError, TypeError):
            errors += 1
    return TickerBatch(tuple(tickers), errors, tuple(crossed))
