"""Grid test helpers: the reference grid (§6.1), the reference market (§7.12) and a few more.

Independent of the golden-vector generator on purpose: the maths tests check hand-computed
numbers, the vector tests check the generated files.

    config = grid_config(ladder={"rungs": 7}, total_usd="123.45")   # a validated GridConfig
    data = grid_config_json(risk={"max_open_orders": None})          # the same as JSON
    market = sol_market(book=None, ticker=ticker("110.3"))           # a MarketContext
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from app.domain.models import MarketMeta
from app.grid.config import GridConfig
from app.grid.maths import BookSnapshot, MarketContext, TickerPrices

# §6.1: the reference grid (12 rungs, $500, 10 bps, Spot, max open orders 8).
REFERENCE_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "venue": "lighter",
    "account": "main",
    "symbol": "SOL-PERP",
    "market_type": "perp",
    "leverage": 1,
    "grid_type": "static",
    "range": {"min_price": "104.15", "max_price": "117.776"},
    "bins": None,
    "dynamic": None,
    "ladder": {"rungs": 12, "spacing": "auto", "spacing_bps": None, "placement": 0},
    "take_profit_bps": "10",
    "total_usd": "500",
    "capital": {"shape": "spot", "weighting": 0, "concentration": 0},
    "signals": {
        "when_not_bullish": "pause_buys",
        "timeframe": "1h",
        "agreement": "majority",
        "follow_regime": False,
        "indicators": [],
    },
    "adaptation": {
        "enabled": False,
        "spacing_from_volatility": 0,
        "spacing_from_regime": 0,
        "capital_from_regime": 0,
        "weighting_from_momentum": 0,
        "take_profit_from_regime": 0,
    },
    "risk": {
        "stop_loss_bps": None,
        "max_position_usd": None,
        "max_open_orders": 8,
        "activation_band_bps": "500",
        "post_only_cushion_bps": "1",
        "park_far_exits_bps": None,
    },
}

DEFAULT_DYNAMIC: dict[str, Any] = {
    "mode": "trailing",
    "trailing_trigger_bps": "50",
    "exit_grace_seconds": 300,
    "schedule_minutes": 240,
    "schedule_min_move_bps": "100",
    "cooldown_seconds": 600,
    "max_rebalances_per_day": 12,
}
BIN_LADDER: dict[str, Any] = {"rungs": None, "spacing": "auto", "spacing_bps": None, "placement": 0}


def merge(base: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """``base`` with ``changes``: a dict merges into a dict, anything else replaces."""
    merged = copy.deepcopy(dict(base))
    for key, value in changes.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def grid_config_json(**changes: Any) -> dict[str, Any]:
    return merge(REFERENCE_CONFIG, changes)


def grid_config(**changes: Any) -> GridConfig:
    return GridConfig.model_validate(grid_config_json(**changes))


def manual(spacing_bps: str) -> dict[str, Any]:
    return {"rungs": None, "spacing": "manual", "spacing_bps": spacing_bps, "placement": 0}


def bin_config(anchor: str, step: int, lo: int, hi: int, **changes: Any) -> GridConfig:
    values: dict[str, Any] = {
        "grid_type": "bin",
        "range": None,
        "bins": {"anchor_price": anchor, "bin_step_bps": step, "lo": lo, "hi": hi},
        "ladder": BIN_LADDER,
    }
    values.update(changes)
    return grid_config(**values)


# --------------------------------------------------------------------------- markets


def meta(**values: Any) -> MarketMeta:
    data: dict[str, Any] = {
        "venue": "lighter",
        "symbol": "SOL-PERP",
        "market_type": "perp",
        "base": "SOL",
        "quote": "USDC",
        "tick_size": "0.001",
        "lot_size": "0.001",
        "min_size": "0.050",
        "min_notional": "10",
        "max_leverage": "50",
        "max_price_sig_figs": None,
    }
    data.update(values)
    return MarketMeta.model_validate(data)


SOL_META = meta()
PRL_META = meta(
    symbol="PRL-PERP",
    base="PRL",
    tick_size="0.0001",
    lot_size="0.1",
    min_size="1",
    min_notional="5",
    max_leverage="5",
)
HL_BTC_META = meta(
    venue="hyperliquid",
    symbol="BTC-PERP",
    base="BTC",
    tick_size="0.1",
    lot_size="0.00001",
    min_size="0.00001",
    min_notional="10",
    max_leverage="40",
    max_price_sig_figs=5,
)
BN_BTC_META = meta(
    venue="binance",
    symbol="BTC-PERP",
    base="BTC",
    quote="USDT",
    tick_size="0.10",
    lot_size="0.001",
    min_size="0.001",
    min_notional="100",
    max_leverage=None,
)
BN_HALF_META = meta(
    venue="binance",
    symbol="YFI-PERP",
    base="YFI",
    quote="USDT",
    tick_size="0.5",
    lot_size="0.001",
    min_size="0.001",
    min_notional="5",
    max_leverage=None,
)
LIT_SPOT_META = meta(
    symbol="LIT/USDC",
    market_type="spot",
    base="LIT",
    tick_size="0.0001",
    lot_size="0.1",
    min_size="1",
    min_notional="5",
    max_leverage=None,
)


def book(bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> BookSnapshot:
    return BookSnapshot(
        bids=tuple((Decimal(p), Decimal(s)) for p, s in bids),
        asks=tuple((Decimal(p), Decimal(s)) for p, s in asks),
    )


# §7.12's book: best bid 110.299, best ask 110.300, so the reference price is 110.2995.
SOL_BOOK = book(
    [("110.299", "5.200"), ("110.298", "3.100"), ("110.297", "40.000")],
    [("110.300", "4.000"), ("110.301", "8.000")],
)


def ticker(
    mid: str | None = None, last: str | None = None, mark: str | None = None
) -> TickerPrices:
    def dec(value: str | None) -> Decimal | None:
        return None if value is None else Decimal(value)

    return TickerPrices(mid=dec(mid), last=dec(last), mark=dec(mark))


_UNSET: Any = object()


# Lighter Standard's maker fee (app.venues.limits.LIGHTER_MAKER_FEE) and Premium's.
STANDARD_FEE = Decimal("0")
PREMIUM_FEE = Decimal("0.00004")


def sol_market(
    book: BookSnapshot | None = _UNSET,
    ticker: TickerPrices | None = None,
    cap: int | None = 30,
    meta: MarketMeta = SOL_META,
    fee: Decimal | None = STANDARD_FEE,
) -> MarketContext:
    """Lighter SOL-PERP with §7.12's book and Lighter Standard's order cap and maker fee."""
    return MarketContext(
        meta=meta,
        book=SOL_BOOK if book is _UNSET else book,
        ticker=ticker,
        venue_order_cap=cap,
        maker_fee=fee,
    )
