import { describe, expect, it } from "vitest";

import {
  ADVANCED_FIELDS,
  BOOK_DEPTH_MAX,
  DEFAULT_ADAPTATION,
  DEFAULT_DYNAMIC,
  DEFAULT_RISK,
  DEFAULT_SIGNALS,
  ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS,
  GRID_LIMITS,
  MAX_RANGE_RATIO,
  MAX_RUNGS,
  MIN_RUNGS,
  defaultGridConfig,
  defaultIndicator,
} from "./defaults";
import { validateDraft } from "./draft";
import { LIT_SPOT_META, SOL_META } from "./testFixtures";

describe("constants (§5.6)", () => {
  it("match the contract", () => {
    expect([MIN_RUNGS, MAX_RUNGS, MAX_RANGE_RATIO, BOOK_DEPTH_MAX]).toEqual([2, 500, 20, 50]);
    expect(ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS).toBe("30");
    expect(GRID_LIMITS.price).toEqual({
      min: "0.000000000001",
      max: "1000000000000",
      maxSignificantDigits: 20,
    });
    expect(GRID_LIMITS.totalUsd).toEqual({ min: "1", max: "10000000" });
    expect(GRID_LIMITS.binIndex).toEqual({ min: -100000, max: 100000 });
  });

  it("the shared defaults are frozen, deep inside too", () => {
    expect(Object.isFrozen(GRID_LIMITS.price)).toBe(true);
    expect(Object.isFrozen(DEFAULT_SIGNALS.indicators)).toBe(true);
    expect(Object.isFrozen(ADVANCED_FIELDS[0])).toBe(true);
  });
});

describe("defaults (§6.2)", () => {
  it("dynamic, signals, adaptation and risk", () => {
    expect(DEFAULT_DYNAMIC).toEqual({
      mode: "trailing",
      trailing_trigger_bps: "50",
      exit_grace_seconds: 300,
      schedule_minutes: 240,
      schedule_min_move_bps: "100",
      cooldown_seconds: 600,
      max_rebalances_per_day: 12,
    });
    expect(DEFAULT_SIGNALS).toEqual({
      when_not_bullish: "pause_buys",
      timeframe: "1h",
      agreement: "majority",
      follow_regime: false,
      indicators: [],
    });
    expect(Object.values(DEFAULT_ADAPTATION)).toEqual([false, 0, 0, 0, 0, 0]);
    expect(DEFAULT_RISK).toEqual({
      stop_loss_bps: null,
      max_position_usd: null,
      max_open_orders: null,
      activation_band_bps: "500",
      post_only_cushion_bps: "1",
      park_far_exits_bps: null,
    });
  });

  it("ADVANCED_FIELDS lists §6.4's 22 paths in order", () => {
    expect(ADVANCED_FIELDS.map((f) => f.path)).toEqual([
      "ladder.spacing",
      "ladder.placement",
      "capital.shape",
      "capital.weighting",
      "capital.concentration",
      "signals.when_not_bullish",
      "signals.timeframe",
      "signals.agreement",
      "signals.follow_regime",
      "signals.indicators",
      "adaptation.enabled",
      "adaptation.spacing_from_volatility",
      "adaptation.spacing_from_regime",
      "adaptation.capital_from_regime",
      "adaptation.weighting_from_momentum",
      "adaptation.take_profit_from_regime",
      "risk.stop_loss_bps",
      "risk.max_position_usd",
      "risk.max_open_orders",
      "risk.activation_band_bps",
      "risk.post_only_cushion_bps",
      "risk.park_far_exits_bps",
    ]);
    expect(ADVANCED_FIELDS.find((f) => f.path === "risk.activation_band_bps")?.default).toBe("500");
  });

  it("defaultGridConfig: the market's identity, the ±5 % range, valid as it is", () => {
    const config = defaultGridConfig(SOL_META, "110.2995");
    expect(config).toEqual({
      schema_version: 1,
      venue: "lighter",
      account: "main",
      symbol: "SOL-PERP",
      market_type: "perp",
      leverage: 1,
      grid_type: "static",
      range: { min_price: "104.784", max_price: "115.815" },
      bins: null,
      dynamic: null,
      ladder: { rungs: 12, spacing: "auto", spacing_bps: null, placement: 0 },
      take_profit_bps: "10",
      total_usd: "500",
      capital: { shape: "spot", weighting: 0, concentration: 0 },
      signals: DEFAULT_SIGNALS,
      adaptation: DEFAULT_ADAPTATION,
      risk: DEFAULT_RISK,
    });
    expect(validateDraft(config)).toEqual([]);
    // A fresh copy every time: changing one draft never changes the defaults.
    config.signals.indicators.push(defaultIndicator("atr"));
    expect(DEFAULT_SIGNALS.indicators).toEqual([]);
  });

  it("defaultGridConfig without a price leaves the range empty for the user", () => {
    const config = defaultGridConfig(LIT_SPOT_META, null);
    expect(config.range).toEqual({ min_price: "", max_price: "" });
    expect(config.market_type).toBe("spot");
    expect(config.symbol).toBe("LIT/USDC");
    expect(validateDraft(config).map((e) => e.field)).toEqual([
      "range.min_price",
      "range.max_price",
    ]);
  });

  it("defaultIndicator", () => {
    expect(defaultIndicator("ema")).toEqual({ kind: "ema", timeframe: null, fast: 21, slow: 50 });
    expect(defaultIndicator("rsi")).toEqual({
      kind: "rsi",
      timeframe: null,
      period: 14,
      bullish_above: 50,
    });
    expect(defaultIndicator("atr")).toEqual({ kind: "atr", timeframe: null, period: 14 });
    expect(defaultIndicator("regime")).toEqual({ kind: "regime", timeframe: null, lookback: 100 });
  });
});
