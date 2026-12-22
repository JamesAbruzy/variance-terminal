// Test data shared by the grid library's tests: the contract's worked example (§6.1, §7.12) and
// the markets of §8.4. Not used by the app itself.

import type { GridConfig, MarketContext, MarketMetaInput } from "./types";

/** §6.1: the reference grid, 12 rungs of $500 on Lighter SOL-PERP. */
export function solConfig(overrides: Partial<GridConfig> = {}): GridConfig {
  return {
    schema_version: 1,
    venue: "lighter",
    account: "main",
    symbol: "SOL-PERP",
    market_type: "perp",
    leverage: 1,
    grid_type: "static",
    range: { min_price: "104.15", max_price: "117.776" },
    bins: null,
    dynamic: null,
    ladder: { rungs: 12, spacing: "auto", spacing_bps: null, placement: 0 },
    take_profit_bps: "10",
    total_usd: "500",
    capital: { shape: "spot", weighting: 0, concentration: 0 },
    signals: {
      when_not_bullish: "pause_buys",
      timeframe: "1h",
      agreement: "majority",
      follow_regime: false,
      indicators: [],
    },
    adaptation: {
      enabled: false,
      spacing_from_volatility: 0,
      spacing_from_regime: 0,
      capital_from_regime: 0,
      weighting_from_momentum: 0,
      take_profit_from_regime: 0,
    },
    risk: {
      stop_loss_bps: null,
      max_position_usd: null,
      max_open_orders: 8,
      activation_band_bps: "500",
      post_only_cushion_bps: "1",
      park_far_exits_bps: null,
    },
    ...overrides,
  };
}

/** Lighter SOL-PERP (§7.12, §8.4). */
export const SOL_META: MarketMetaInput = {
  venue: "lighter",
  symbol: "SOL-PERP",
  market_type: "perp",
  base: "SOL",
  quote: "USDC",
  tick_size: "0.001",
  lot_size: "0.001",
  min_size: "0.050",
  min_notional: "10",
  max_leverage: "50",
  max_price_sig_figs: null,
};

/** §7.12's market: a 3-level bid side around 110.2995, Lighter Standard (cap 30, maker fee 0). */
export function solMarket(overrides: Partial<MarketContext> = {}): MarketContext {
  return {
    meta: SOL_META,
    book: {
      bids: [
        ["110.299", "5.200"],
        ["110.298", "3.100"],
        ["110.297", "40.000"],
      ],
      asks: [
        ["110.300", "4.000"],
        ["110.301", "8.000"],
      ],
    },
    ticker: null,
    venue_order_cap: 30,
    maker_fee: "0",
    ...overrides,
  };
}

/** Hyperliquid BTC-PERP: 5 significant figures (§8.4). */
export const HL_BTC_META: MarketMetaInput = {
  venue: "hyperliquid",
  symbol: "BTC-PERP",
  market_type: "perp",
  base: "BTC",
  quote: "USDC",
  tick_size: "0.1",
  lot_size: "0.00001",
  min_size: "0.00001",
  min_notional: "10",
  max_leverage: "40",
  max_price_sig_figs: 5,
};

/** Binance BTC-PERP (USDT): no published maximum leverage, min notional 100 (§8.4). */
export const BINANCE_BTC_META: MarketMetaInput = {
  venue: "binance",
  symbol: "BTC-PERP",
  market_type: "perp",
  base: "BTC",
  quote: "USDT",
  tick_size: "0.10",
  lot_size: "0.001",
  min_size: "0.001",
  min_notional: "100",
  max_leverage: null,
  max_price_sig_figs: null,
};

/** Lighter LIT/USDC spot (§8.4). */
export const LIT_SPOT_META: MarketMetaInput = {
  venue: "lighter",
  symbol: "LIT/USDC",
  market_type: "spot",
  base: "LIT",
  quote: "USDC",
  tick_size: "0.0001",
  lot_size: "0.1",
  min_size: "1",
  min_notional: "5",
  max_leverage: null,
  max_price_sig_figs: null,
};

/** Lighter PRL-PERP: max leverage 5 (§8.4). */
export const PRL_META: MarketMetaInput = {
  venue: "lighter",
  symbol: "PRL-PERP",
  market_type: "perp",
  base: "PRL",
  quote: "USDC",
  tick_size: "0.0001",
  lot_size: "0.1",
  min_size: "1",
  min_notional: "5",
  max_leverage: "5",
  max_price_sig_figs: null,
};
