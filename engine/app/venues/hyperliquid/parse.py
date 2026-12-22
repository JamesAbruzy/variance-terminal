"""Pure Hyperliquid parsers: venue JSON in (already parsed by ``jsonparse.loads``), domain
models out. No I/O and no state, so the recorded fixtures test them directly.

Numbers are read with ``jsonparse.dec``: Hyperliquid sends prices and sizes as strings
("82730.0"), and where it sends a JSON number ``loads`` has already turned it into a Decimal
from its text, never through a float.

Shapes (verified against recorded mainnet responses, 2026-10-10):

    metaAndAssetCtxs      [{"universe": [{"name", "szDecimals", "maxLeverage",
                                          "isDelisted"?}, ...]},
                           [{"funding", "markPx", "midPx" | null, "dayNtlVlm", ...}, ...]]
                          contexts line up with "universe" BY POSITION
    spotMetaAndAssetCtxs  [{"universe": [{"name", "tokens": [base, quote], "index"}, ...],
                            "tokens": [{"name", "szDecimals", "index", ...}, ...]},
                           [{"coin", "markPx", "midPx", "dayNtlVlm", ...}, ...]]
                          contexts do NOT line up (1043 contexts for 330 pairs): join on "coin"
    l2Book (WS)           {"coin", "time", "levels": [[bids, best first], [asks, best first]]}
    trades (WS)           [{"coin", "side": "B" | "A", "px", "sz", "time", "tid", ...}, ...]
    candle (WS and REST)  {"t", "T", "s", "i", "o", "h", "l", "c", "v", "n"}
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.domain.enums import MarketType, Side, Timeframe
from app.domain.funding import funding_unit_confirmed
from app.domain.models import Candle, FundingRate, MarketMeta, Ticker, Trade
from app.domain.symbols import perp_symbol, spot_symbol
from app.venues.common.jsonparse import dec, ms_to_dt, opt_dec, quantize_step
from app.venues.common.symbol_map import MarketRef, SymbolMap
from app.venues.errors import UnknownSymbolError, VenueDataError
from app.venues.hyperliquid.constants import (
    FUNDING_INTERVAL_HOURS,
    MAX_PRICE_SIG_FIGS,
    MIN_NOTIONAL,
    PERP_MAX_DECIMALS,
    SETTLE_COIN,
    SPOT_MAX_DECIMALS,
    VENUE,
)

Level = tuple[Decimal, Decimal]  # (price, size)

_TAKER_SIDE = {"B": Side.BUY, "A": Side.SELL}  # the aggressor's side (docs: api/notation)
_MAX_SZ_DECIMALS = 30  # far above any real value; a bigger one is a broken response


# --------------------------------------------------------------------------- small readers


def _int(value: object, *, field: str) -> int:
    """A JSON integer (never a bool, a float or a string)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise VenueDataError(
            f"expected a whole number, got {type(value).__name__}", field=field, venue=VENUE
        )
    return value


def _str(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise VenueDataError("expected a non-empty string", field=field, venue=VENUE)
    return value


def _dict(value: object, *, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise VenueDataError(
            f"expected an object, got {type(value).__name__}", field=field, venue=VENUE
        )
    return value


def _list(value: object, *, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise VenueDataError(
            f"expected a list, got {type(value).__name__}", field=field, venue=VENUE
        )
    return value


def _price_or_none(value: object, *, field: str) -> Decimal | None:
    """An optional price. Null, "" and 0 all mean "no price": a market with no book reports a
    mid of null, and a price of 0 is never a real price (the models refuse it)."""
    number = opt_dec(value, field=field, venue=VENUE)
    return None if number is None or number == 0 else number


def step(decimals: int) -> Decimal:
    """10^-decimals as a Decimal (3 -> 0.001); 1 when ``decimals`` is negative.

    Why the floor at 1: the tick is 10^-(MAX_DECIMALS - szDecimals), and a market with more
    size decimals than MAX_DECIMALS would otherwise get a tick above 1. Integer prices are
    always allowed on Hyperliquid, so the tick never exceeds 1 (Phase 2 contract §8.1)."""
    return Decimal(1).scaleb(-max(0, decimals))


def _sz_decimals(value: object, *, field: str) -> int:
    number = _int(value, field=field)
    if not 0 <= number <= _MAX_SZ_DECIMALS:
        raise VenueDataError(f"szDecimals {number} is out of range", field=field, venue=VENUE)
    return number


def split_meta_and_ctxs(payload: object, *, field: str) -> tuple[dict[str, Any], list[Any]]:
    """``metaAndAssetCtxs`` / ``spotMetaAndAssetCtxs`` are a two-item list: [meta, contexts]."""
    if (
        not isinstance(payload, list)
        or len(payload) != 2
        or not isinstance(payload[0], dict)
        or not isinstance(payload[1], list)
    ):
        raise VenueDataError("expected [meta, asset contexts]", field=field, venue=VENUE)
    return payload[0], payload[1]


# --------------------------------------------------------------------------- markets


@dataclass(frozen=True)
class Listing:
    """One market as the adapter lists it: its metadata and its symbol-map entry."""

    meta: MarketMeta
    ref: MarketRef


@dataclass
class MarketsReport:
    listings: list[Listing] = field(default_factory=list)
    # Venue names that are not valid asset codes (non-ASCII, punctuation, more than 20
    # characters): skipped and counted, never repaired (D-027).
    skipped_names: list[str] = field(default_factory=list)
    bad_rows: int = 0  # entries that did not parse at all


def parse_perp_markets(payload: object, report: MarketsReport | None = None) -> MarketsReport:
    """Perps of the first perp dex from ``metaAndAssetCtxs`` (or ``meta``). Delisted perps are
    left out. HIP-3 dexes are never requested (no ``dex`` field), so none appear (D-027)."""
    report = report if report is not None else MarketsReport()
    meta = payload if isinstance(payload, dict) else split_meta_and_ctxs(payload, field="meta")[0]
    for entry in _list(meta.get("universe"), field="meta.universe"):
        try:
            asset = _dict(entry, field="meta.universe[]")
            delisted = asset.get("isDelisted", False)
            if not isinstance(delisted, bool):
                raise VenueDataError("isDelisted is not a boolean", field="isDelisted", venue=VENUE)
            if delisted:
                continue
            name = _str(asset.get("name"), field="name")
            size_decimals = _sz_decimals(asset.get("szDecimals"), field="szDecimals")
            max_leverage = _int(asset.get("maxLeverage"), field="maxLeverage")
        except VenueDataError:
            report.bad_rows += 1
            continue
        try:
            symbol = perp_symbol(name)  # "kPEPE" -> "KPEPE-PERP"; the map keeps "kPEPE"
        except ValueError:
            report.skipped_names.append(name)
            continue
        lot = step(size_decimals)
        try:
            meta_model = MarketMeta(
                venue=VENUE,
                symbol=symbol,
                market_type=MarketType.PERP,
                base=name,
                quote=SETTLE_COIN,
                tick_size=step(PERP_MAX_DECIMALS - size_decimals),
                lot_size=lot,
                min_size=lot,
                min_notional=MIN_NOTIONAL,
                max_leverage=Decimal(max_leverage),
                maker_fee=None,  # not in public metadata; the account's fee arrives in Phase 5
                taker_fee=None,
                max_price_sig_figs=MAX_PRICE_SIG_FIGS,
            )
        except ValueError:
            report.bad_rows += 1
            continue
        ref = MarketRef(
            symbol=symbol, venue_symbol=name, market_type=MarketType.PERP, venue_key=name
        )
        report.listings.append(Listing(meta=meta_model, ref=ref))
    return report


def _tokens_by_index(tokens: Iterable[Any]) -> tuple[dict[int, dict[str, Any]], int]:
    """Spot tokens by their ``index`` FIELD, never by list position (the list is not dense).
    An index that appears twice is ambiguous, so both entries are dropped and counted."""
    found: dict[int, dict[str, Any]] = {}
    duplicates: set[int] = set()
    bad = 0
    for entry in tokens:
        if not isinstance(entry, dict) or isinstance(entry.get("index"), bool):
            bad += 1
            continue
        index = entry.get("index")
        if not isinstance(index, int):
            bad += 1
            continue
        if index in found:
            duplicates.add(index)
        found[index] = entry
    for index in duplicates:
        del found[index]
        bad += 1
    return found, bad


def parse_spot_markets(payload: object, report: MarketsReport | None = None) -> MarketsReport:
    """Spot pairs quoted in USDC from ``spotMetaAndAssetCtxs`` (or ``spotMeta``), D-061.

    The symbol uses the on-chain token names (``UBTC/USDC``, never the web app's ``BTC/USDC``);
    the map keeps the pair's own name (``@107``, ``PURR/USDC``) for requests and streams. The
    lot size is the BASE token's ``szDecimals``; ``isCanonical`` is ignored (HYPE/USDC, ``@107``,
    is not canonical)."""
    report = report if report is not None else MarketsReport()
    meta = payload if isinstance(payload, dict) else split_meta_and_ctxs(payload, field="spot")[0]
    tokens, bad_tokens = _tokens_by_index(_list(meta.get("tokens"), field="spotMeta.tokens"))
    report.bad_rows += bad_tokens
    for entry in _list(meta.get("universe"), field="spotMeta.universe"):
        try:
            pair = _dict(entry, field="spotMeta.universe[]")
            pair_name = _str(pair.get("name"), field="name")
            token_ids = _list(pair.get("tokens"), field="tokens")
            if len(token_ids) != 2:
                raise VenueDataError("expected [base, quote]", field="tokens", venue=VENUE)
            base_id = _int(token_ids[0], field="tokens[0]")
            quote_id = _int(token_ids[1], field="tokens[1]")
            base_token, quote_token = tokens.get(base_id), tokens.get(quote_id)
            if base_token is None or quote_token is None:
                raise VenueDataError("unknown token index", field="tokens", venue=VENUE)
            quote_name = _str(quote_token.get("name"), field="token.name")
            base_name = _str(base_token.get("name"), field="token.name")
            size_decimals = _sz_decimals(base_token.get("szDecimals"), field="szDecimals")
        except VenueDataError:
            report.bad_rows += 1
            continue
        if quote_name != SETTLE_COIN:
            continue  # USDT0, USDH, USDE quotes are other assets, not listed (D-061)
        try:
            symbol = spot_symbol(base_name, SETTLE_COIN)
        except ValueError:
            report.skipped_names.append(base_name)
            continue
        lot = step(size_decimals)
        try:
            meta_model = MarketMeta(
                venue=VENUE,
                symbol=symbol,
                market_type=MarketType.SPOT,
                base=base_name,
                quote=SETTLE_COIN,
                tick_size=step(SPOT_MAX_DECIMALS - size_decimals),
                lot_size=lot,
                min_size=lot,
                min_notional=MIN_NOTIONAL,  # 10 units of the quote token (USDC)
                max_leverage=None,
                maker_fee=None,
                taker_fee=None,
                max_price_sig_figs=MAX_PRICE_SIG_FIGS,
            )
        except ValueError:
            report.bad_rows += 1
            continue
        ref = MarketRef(
            symbol=symbol, venue_symbol=pair_name, market_type=MarketType.SPOT, venue_key=pair_name
        )
        report.listings.append(Listing(meta=meta_model, ref=ref))
    return report


def parse_markets(perp_payload: object, spot_payload: object) -> MarketsReport:
    """Perps first, then spot, each in the venue's order."""
    report = parse_perp_markets(perp_payload)
    return parse_spot_markets(spot_payload, report)


# --------------------------------------------------------------------------- asset contexts


def perp_contexts(payload: object) -> dict[str, dict[str, Any]]:
    """Perp asset contexts by coin name. They line up with the SAME response's ``universe`` by
    position; when the two lists differ in length that join is unsafe, so nothing is returned
    (VenueDataError) rather than a context attached to the wrong market."""
    meta, ctxs = split_meta_and_ctxs(payload, field="metaAndAssetCtxs")
    universe = _list(meta.get("universe"), field="meta.universe")
    if len(universe) != len(ctxs):
        raise VenueDataError(
            f"{len(universe)} markets but {len(ctxs)} asset contexts: cannot join by position",
            field="metaAndAssetCtxs",
            venue=VENUE,
        )
    found: dict[str, dict[str, Any]] = {}
    for asset, ctx in zip(universe, ctxs, strict=True):
        if isinstance(asset, dict) and isinstance(asset.get("name"), str) and isinstance(ctx, dict):
            found[asset["name"]] = ctx
    return found


def spot_contexts(payload: object) -> tuple[dict[str, dict[str, Any]], int]:
    """Spot asset contexts by their ``coin`` field (= the pair's name), and how many were bad.

    Positions do NOT line up with the pairs (1043 contexts for 330 pairs on 2026-10-10). A coin
    with two contexts is ambiguous: both are dropped and counted, never one picked silently."""
    _meta, ctxs = split_meta_and_ctxs(payload, field="spotMetaAndAssetCtxs")
    found: dict[str, dict[str, Any]] = {}
    duplicates: set[str] = set()
    bad = 0
    for ctx in ctxs:
        coin = ctx.get("coin") if isinstance(ctx, dict) else None
        if not isinstance(coin, str) or not coin:
            bad += 1
            continue
        if coin in found:
            duplicates.add(coin)
        found[coin] = ctx
    for coin in duplicates:
        del found[coin]
        bad += 1
    return found, bad


def next_funding_time(ts: datetime) -> datetime:
    """The next full UTC hour after ``ts`` (funding is paid every hour)."""
    return ts.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def funding_rate(symbol: str, raw: object, ts: datetime) -> FundingRate:
    """The current hourly rate, as is (D-040; positive = longs pay). Its unit is still
    unconfirmed (D-059): the table makes it display-only."""
    return FundingRate(
        venue=VENUE,
        symbol=symbol,
        rate=dec(raw, field="funding", venue=VENUE),
        interval_hours=FUNDING_INTERVAL_HOURS,
        next_funding_time=next_funding_time(ts),
        ts=ts,
        unit_confirmed=funding_unit_confirmed(VENUE),
    )


def perp_ticker(symbol: str, ctx: Mapping[str, Any], received_at: datetime) -> Ticker:
    """A perp row: mid = midPx (may be null), mark = markPx, 24 h value = dayNtlVlm (USDC),
    hourly funding. No bid/ask: the asset contexts carry none (the hub adds them from a fresh
    book). ``ts`` is the receive time: the contexts carry no venue time."""
    return Ticker(
        venue=VENUE,
        symbol=symbol,
        mid=_price_or_none(ctx.get("midPx"), field="midPx"),
        mark=_price_or_none(ctx.get("markPx"), field="markPx"),
        volume_24h_quote=opt_dec(ctx.get("dayNtlVlm"), field="dayNtlVlm", venue=VENUE),
        funding=funding_rate(symbol, ctx.get("funding"), received_at),
        ts=received_at,
    )


def spot_ticker(symbol: str, ctx: Mapping[str, Any], received_at: datetime) -> Ticker:
    return Ticker(
        venue=VENUE,
        symbol=symbol,
        mid=_price_or_none(ctx.get("midPx"), field="midPx"),
        mark=_price_or_none(ctx.get("markPx"), field="markPx"),
        volume_24h_quote=opt_dec(ctx.get("dayNtlVlm"), field="dayNtlVlm", venue=VENUE),
        ts=received_at,
    )


def tickers_from_contexts(
    contexts: Mapping[str, Mapping[str, Any]],
    symbols: SymbolMap,
    market_type: MarketType,
    received_at: datetime,
) -> tuple[list[Ticker], int]:
    """Tickers for every context whose market is in ``symbols``; returns (tickers, bad rows).
    Markets the adapter does not list (delisted, other quotes) are skipped, not counted."""
    build = perp_ticker if market_type == MarketType.PERP else spot_ticker
    tickers: list[Ticker] = []
    bad = 0
    for venue_symbol, ctx in contexts.items():
        try:
            symbol = symbols.from_venue(venue_symbol, market_type)
        except UnknownSymbolError:
            continue
        try:
            tickers.append(build(symbol, ctx, received_at))
        except ValueError:  # VenueDataError, and pydantic's ValidationError
            bad += 1
    return tickers, bad


# --------------------------------------------------------------------------- streams


def _level(raw: object) -> Level:
    level = _dict(raw, field="level")
    price = dec(level.get("px"), field="px", venue=VENUE)
    return price, dec(level.get("sz"), field="sz", venue=VENUE)


def book_levels(levels: object) -> tuple[list[Level], list[Level]]:
    """``levels`` = [bids, asks], each best first. That the first list holds the bids is shown
    by the docs' example only; the recorded ``bbo`` frames confirm it (same time, same top)."""
    sides = _list(levels, field="levels")
    if len(sides) != 2:
        raise VenueDataError("expected [bids, asks]", field="levels", venue=VENUE)
    bids = [_level(raw) for raw in _list(sides[0], field="levels[0]")]
    asks = [_level(raw) for raw in _list(sides[1], field="levels[1]")]
    return bids, asks


def trade_key(raw: Mapping[str, Any]) -> tuple[int, int]:
    """What identifies a trade for de-duplication: (block time, tid). ``tid`` is a hash of the
    two order ids, unique together with the time and the coin (docs: websocket/subscriptions)."""
    return _int(raw.get("time"), field="time"), _int(raw.get("tid"), field="tid")


def parse_trade(raw: object, symbol: str) -> Trade:
    data = _dict(raw, field="trade")
    side = _TAKER_SIDE.get(data.get("side"))  # type: ignore[arg-type]
    if side is None:
        raise VenueDataError(f"unknown side {data.get('side')!r}", field="side", venue=VENUE)
    time_ms, tid = trade_key(data)
    return Trade(
        venue=VENUE,
        symbol=symbol,
        trade_id=str(tid),
        price=dec(data.get("px"), field="px", venue=VENUE),
        size=dec(data.get("sz"), field="sz", venue=VENUE),
        side=side,
        ts=ms_to_dt(time_ms),
    )


def candle_open_ms(raw: Mapping[str, Any]) -> int:
    return _int(raw.get("t"), field="t")


def parse_candle(
    raw: object,
    symbol: str,
    timeframe: Timeframe,
    *,
    closed: bool,
    lot_size: Decimal | None = None,
) -> Candle:
    """One bar. ``t`` is the open time (ms); ``v`` the base-asset volume. The values are strings
    in REST and (observed 2026-10-10) on the WebSocket too, although the docs type them as
    numbers; ``dec`` reads both without a float.

    Hyperliquid sums the volume in floating point and sends the noise as text (HYPE/USDC 1w:
    ``"9180293.4299999997"``, recorded 2026-10-10). Every trade size is a multiple of the
    market's lot (``10^-szDecimals``), so the volume is rounded half-even to the lot's
    decimals when ``lot_size`` is given, as the Lighter adapter does with its float noise."""
    data = _dict(raw, field="candle")
    volume = dec(data.get("v"), field="v", venue=VENUE)
    if lot_size is not None:
        volume = quantize_step(volume, lot_size)
    return Candle(
        venue=VENUE,
        symbol=symbol,
        timeframe=timeframe,
        open_time=ms_to_dt(candle_open_ms(data)),
        open=dec(data.get("o"), field="o", venue=VENUE),
        high=dec(data.get("h"), field="h", venue=VENUE),
        low=dec(data.get("l"), field="l", venue=VENUE),
        close=dec(data.get("c"), field="c", venue=VENUE),
        volume=volume,
        closed=closed,
    )
