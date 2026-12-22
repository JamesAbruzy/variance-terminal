// Limits and defaults of a GridConfig (Phase 3 contract §5.6, §6.2 and §6.4).
//
// These mirror engine/app/grid/config.py. The engine enforces them when a grid is saved; the
// editor uses the same numbers to explain a mistake under the field before Save is pressed.

import type { DecimalString } from "../../api/types";
import type {
  GridAdaptation,
  GridConfig,
  GridDynamic,
  GridRisk,
  GridSignals,
  IndicatorKind,
  MarketMetaInput,
  SignalIndicator,
} from "./types";
import { rangePreset } from "./prices";

export const MIN_RUNGS = 2;
export const MAX_RUNGS = 500;
/** The top of a range is at most 20 times its bottom. */
export const MAX_RANGE_RATIO = 20;
/** Bid levels the exit walk uses at most. */
export const BOOK_DEPTH_MAX = 50;
/** The exit slippage the engine budgets for when it must close a position quickly (D-084). */
export const ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS = "30";

/** §6.2's bounds: numbers for integers, decimal strings for decimals (never JS numbers). */
interface GridLimits {
  price: { min: "0.000000000001"; max: "1000000000000"; maxSignificantDigits: 20 };
  maxRangeRatio: 20;
  leverage: { min: 1; max: 100 };
  rungs: { min: 2; max: 500 };
  spacingBps: { min: "0.01"; max: "5000" };
  placement: { min: -100; max: 100 };
  takeProfitBps: { min: "0.01"; max: "5000" };
  totalUsd: { min: "1"; max: "10000000" };
  weighting: { min: -100; max: 100 };
  concentration: { min: 0; max: 100 };
  binStepBps: { min: 1; max: 1000 };
  binIndex: { min: -100000; max: 100000 };
  bins: { min: 2; max: 500 };
  trailingTriggerBps: { min: "0"; max: "5000" };
  exitGraceSeconds: { min: 0; max: 86400 };
  scheduleMinutes: { min: 5; max: 10080 };
  scheduleMinMoveBps: { min: "0"; max: "5000" };
  cooldownSeconds: { min: 0; max: 86400 };
  maxRebalancesPerDay: { min: 1; max: 100 };
  indicators: { max: 8 };
  emaFast: { min: 2; max: 400 };
  emaSlow: { min: 3; max: 500 };
  rsiPeriod: { min: 2; max: 100 };
  rsiBullishAbove: { min: 1; max: 99 };
  atrPeriod: { min: 2; max: 100 };
  regimeLookback: { min: 10; max: 1000 };
  adaptation: { min: 0; max: 100 };
  stopLossBps: { min: "0.01"; max: "5000" };
  maxPositionUsd: { min: "1"; max: "10000000" };
  maxOpenOrders: { min: 1; max: 1000 };
  activationBandBps: { min: "0.01"; max: "10000" };
  postOnlyCushionBps: { min: "0"; max: "1000" };
  parkFarExitsBps: { min: "0.01"; max: "10000" };
}

/**
 * Freeze an object and everything inside it, so a shared default can never be changed by
 * accident (a component pushing into DEFAULT_SIGNALS.indicators would change every new grid).
 */
function deepFreeze<T>(value: T): T {
  if (value !== null && typeof value === "object") {
    for (const inner of Object.values(value)) deepFreeze(inner);
    Object.freeze(value);
  }
  return value;
}

export const GRID_LIMITS: GridLimits = deepFreeze({
  price: { min: "0.000000000001", max: "1000000000000", maxSignificantDigits: 20 },
  maxRangeRatio: 20,
  leverage: { min: 1, max: 100 },
  rungs: { min: 2, max: 500 },
  spacingBps: { min: "0.01", max: "5000" },
  placement: { min: -100, max: 100 },
  takeProfitBps: { min: "0.01", max: "5000" },
  totalUsd: { min: "1", max: "10000000" },
  weighting: { min: -100, max: 100 },
  concentration: { min: 0, max: 100 },
  binStepBps: { min: 1, max: 1000 },
  binIndex: { min: -100000, max: 100000 },
  bins: { min: 2, max: 500 },
  trailingTriggerBps: { min: "0", max: "5000" },
  exitGraceSeconds: { min: 0, max: 86400 },
  scheduleMinutes: { min: 5, max: 10080 },
  scheduleMinMoveBps: { min: "0", max: "5000" },
  cooldownSeconds: { min: 0, max: 86400 },
  maxRebalancesPerDay: { min: 1, max: 100 },
  indicators: { max: 8 },
  emaFast: { min: 2, max: 400 },
  emaSlow: { min: 3, max: 500 },
  rsiPeriod: { min: 2, max: 100 },
  rsiBullishAbove: { min: 1, max: 99 },
  atrPeriod: { min: 2, max: 100 },
  regimeLookback: { min: 10, max: 1000 },
  adaptation: { min: 0, max: 100 },
  stopLossBps: { min: "0.01", max: "5000" },
  maxPositionUsd: { min: "1", max: "10000000" },
  maxOpenOrders: { min: 1, max: 1000 },
  activationBandBps: { min: "0.01", max: "10000" },
  postOnlyCushionBps: { min: "0", max: "1000" },
  parkFarExitsBps: { min: "0.01", max: "10000" },
});

export const DEFAULT_DYNAMIC: GridDynamic = deepFreeze({
  mode: "trailing",
  trailing_trigger_bps: "50",
  exit_grace_seconds: 300,
  schedule_minutes: 240,
  schedule_min_move_bps: "100",
  cooldown_seconds: 600,
  max_rebalances_per_day: 12,
});

export const DEFAULT_SIGNALS: GridSignals = deepFreeze({
  when_not_bullish: "pause_buys",
  timeframe: "1h",
  agreement: "majority",
  follow_regime: false,
  indicators: [],
});

export const DEFAULT_ADAPTATION: GridAdaptation = deepFreeze({
  enabled: false,
  spacing_from_volatility: 0,
  spacing_from_regime: 0,
  capital_from_regime: 0,
  weighting_from_momentum: 0,
  take_profit_from_regime: 0,
});

export const DEFAULT_RISK: GridRisk = deepFreeze({
  stop_loss_bps: null,
  max_position_usd: null,
  max_open_orders: null,
  activation_band_bps: "500",
  post_only_cushion_bps: "1",
  park_far_exits_bps: null,
});

/**
 * The advanced settings, in the order of §6.4, with their defaults. The editor's "N set" counts
 * how many of them differ from these (advancedSetCount).
 */
export const ADVANCED_FIELDS: readonly { path: string; default: unknown }[] = deepFreeze([
  { path: "ladder.spacing", default: "auto" },
  { path: "ladder.placement", default: 0 },
  { path: "capital.shape", default: "spot" },
  { path: "capital.weighting", default: 0 },
  { path: "capital.concentration", default: 0 },
  { path: "signals.when_not_bullish", default: "pause_buys" },
  { path: "signals.timeframe", default: "1h" },
  { path: "signals.agreement", default: "majority" },
  { path: "signals.follow_regime", default: false },
  { path: "signals.indicators", default: [] },
  { path: "adaptation.enabled", default: false },
  { path: "adaptation.spacing_from_volatility", default: 0 },
  { path: "adaptation.spacing_from_regime", default: 0 },
  { path: "adaptation.capital_from_regime", default: 0 },
  { path: "adaptation.weighting_from_momentum", default: 0 },
  { path: "adaptation.take_profit_from_regime", default: 0 },
  { path: "risk.stop_loss_bps", default: null },
  { path: "risk.max_position_usd", default: null },
  { path: "risk.max_open_orders", default: null },
  { path: "risk.activation_band_bps", default: "500" },
  { path: "risk.post_only_cushion_bps", default: "1" },
  { path: "risk.park_far_exits_bps", default: null },
]);

/**
 * A new grid on `meta`'s market with §6.2's defaults. The range is the ±5 % preset around the
 * reference price; with no price yet, both edges are empty strings and the editor asks for them
 * (validateDraft reports them until they are filled in).
 */
export function defaultGridConfig(meta: MarketMetaInput, ref: DecimalString | null): GridConfig {
  return {
    schema_version: 1,
    venue: meta.venue,
    account: "main",
    symbol: meta.symbol,
    market_type: meta.market_type,
    leverage: 1,
    grid_type: "static",
    range: ref === null ? { min_price: "", max_price: "" } : rangePreset(ref, 5, meta),
    bins: null,
    dynamic: null,
    ladder: { rungs: 12, spacing: "auto", spacing_bps: null, placement: 0 },
    take_profit_bps: "10",
    total_usd: "500",
    capital: { shape: "spot", weighting: 0, concentration: 0 },
    // Fresh copies: the defaults above are frozen, and the editor changes its draft in place
    // only through new objects, but a copy costs nothing and removes the question.
    signals: { ...DEFAULT_SIGNALS, indicators: [] },
    adaptation: { ...DEFAULT_ADAPTATION },
    risk: { ...DEFAULT_RISK },
  };
}

/** A new indicator of `kind` with §6.2's defaults; a null timeframe means signals.timeframe. */
export function defaultIndicator(kind: IndicatorKind): SignalIndicator {
  switch (kind) {
    case "ema":
      return { kind, timeframe: null, fast: 21, slow: 50 };
    case "rsi":
      return { kind, timeframe: null, period: 14, bullish_above: 50 };
    case "atr":
      return { kind, timeframe: null, period: 14 };
    case "regime":
      return { kind, timeframe: null, lookback: 100 };
  }
}
