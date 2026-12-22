// Checking and comparing the editor's draft (Phase 3 contract §6.2 – §6.4).
//
// validateDraft enforces §6.2 the way the engine's pydantic models do, but with one plain
// sentence per field (§6.3), so the editor can explain a mistake under the field itself. That
// includes the size limits the engine puts on every grid decimal (at most 50 digits, 60 decimals
// and 31 digits before the point). The engine stays the judge: it re-checks everything on Save.

import type Decimal from "decimal.js";

import { GD } from "./decimal";
import { ADVANCED_FIELDS, GRID_LIMITS } from "./defaults";
import type { FieldError, GridConfig, SignalIndicator } from "./types";

const NOT_APPLICABLE = "This setting does not apply to this grid type.";
const MAIN_ACCOUNT = "main";

/** Unsigned plain decimal text: digits, then an optional fraction. No sign, no exponent. */
const PLAIN_UNSIGNED = /^(\d+)(?:\.(\d+))?$/;
/** Any plain decimal text, for comparing two strings numerically. */
const PLAIN_SIGNED = /^[+-]?\d+(\.\d+)?$/;

// The size limits the engine puts on every grid decimal (GridDecimal in engine/app/grid/config.py,
// which applies decimal_within_bounds from engine/app/domain/types.py: MAX_DIGITS, MIN_EXPONENT
// and MAX_ADJUSTED). Without them the editor would accept "500." followed by 60 zeros, and Save
// would then fail with 422. Grid settings skip DecimalStr's "built from a float" fingerprint:
// every grid field has a rule a float's long expansion breaks (prices at most 20 significant
// digits, the others at most 2 decimals), and the fingerprint would refuse typed exact binary
// fractions such as 1.000003814697265625.
/** At most this many digits, counted like Python's Decimal: leading zeros dropped, trailing kept. */
const MAX_DIGITS = 50;
/** At most this many digits after the point (Python: an exponent of at least -60). */
const MAX_FRACTION_DIGITS = 60;
/** At most this many digits before the point, leading zeros dropped (just under 1E+31). */
const MAX_WHOLE_DIGITS = 31;

/**
 * The text as a GD when it is unsigned plain decimal text within the engine's size limits for a
 * grid decimal (above), else null.
 */
function parseUnsigned(text: unknown): Decimal | null {
  if (typeof text !== "string") return null;
  const match = PLAIN_UNSIGNED.exec(text);
  if (!match) return null;
  const whole = match[1]!;
  const fraction = match[2] ?? "";
  // Python's Decimal keeps a number's digits as typed, minus leading zeros: "0.0500" has 3.
  const coefficient = (whole + fraction).replace(/^0+(?=\d)/, "");
  if (coefficient.length > MAX_DIGITS || fraction.length > MAX_FRACTION_DIGITS) return null;
  if (whole.replace(/^0+/, "").length > MAX_WHOLE_DIGITS) return null;
  return new GD(text);
}

/**
 * True when unsigned plain decimal text passes the engine's size limits for a grid decimal
 * (before a field's own bounds). Exported for the tests, which check it against the engine.
 */
export function withinDecimalLimits(text: string): boolean {
  return parseUnsigned(text) !== null;
}

/** A decimal string between min and max (inclusive) with at most `maxDecimals` decimals. */
function decimalWithin(text: unknown, min: string, max: string, maxDecimals = 2): boolean {
  const value = parseUnsigned(text);
  return (
    value !== null &&
    value.gte(min) &&
    value.lte(max) &&
    // decimal.js keeps no trailing zeros, so "10.500" counts as 1 decimal, as §6.2 wants.
    value.decimalPlaces() <= maxDecimals
  );
}

/** A "price" of §6.2: from 1E-12 to 1E+12, with at most 20 significant digits. */
function isValidPrice(text: unknown): boolean {
  const value = parseUnsigned(text);
  return (
    value !== null &&
    value.gte(GRID_LIMITS.price.min) &&
    value.lte(GRID_LIMITS.price.max) &&
    value.sd() <= GRID_LIMITS.price.maxSignificantDigits
  );
}

/** A whole JS number between min and max (inclusive). */
function intWithin(value: unknown, min: number, max: number): boolean {
  return typeof value === "number" && Number.isInteger(value) && value >= min && value <= max;
}

function rangeMessage(min: number | string, max: number | string): string {
  return `Enter a value from ${min} to ${max}.`;
}

function indicatorErrors(indicator: SignalIndicator): string[] {
  const L = GRID_LIMITS;
  const errors: string[] = [];
  const check = (value: number, limits: { min: number; max: number }): void => {
    if (!intWithin(value, limits.min, limits.max)) {
      errors.push(rangeMessage(limits.min, limits.max));
    }
  };
  switch (indicator.kind) {
    case "ema":
      check(indicator.fast, L.emaFast);
      check(indicator.slow, L.emaSlow);
      if (errors.length === 0 && indicator.fast >= indicator.slow) {
        errors.push("The fast EMA must be shorter than the slow EMA.");
      }
      break;
    case "rsi":
      check(indicator.period, L.rsiPeriod);
      check(indicator.bullish_above, L.rsiBullishAbove);
      break;
    case "atr":
      check(indicator.period, L.atrPeriod);
      break;
    case "regime":
      check(indicator.lookback, L.regimeLookback);
      break;
  }
  return errors;
}

/**
 * Every field mistake in the draft, in §6.2's field order, with §6.3's exact messages. An empty
 * list means the engine's own validation will accept it (the market-dependent checks are the
 * preview's issues, not field errors).
 */
export function validateDraft(config: GridConfig): FieldError[] {
  const L = GRID_LIMITS;
  const errors: FieldError[] = [];
  const add = (field: string, message: string): void => {
    errors.push({ field, message });
  };
  const isBin = config.grid_type === "bin";
  const isDynamic = config.grid_type === "dynamic";

  if (config.account !== MAIN_ACCOUNT) {
    add("account", "Only the main account exists until Phase 5.");
  }

  if (config.market_type === "spot") {
    if (config.leverage !== 1) add("leverage", "Spot grids use no leverage (1x).");
  } else if (!intWithin(config.leverage, L.leverage.min, L.leverage.max)) {
    add("leverage", "Leverage must be a whole number from 1 to 100.");
  }

  // range: required for static and dynamic, null for bin.
  if (isBin) {
    if (config.range !== null) add("range", NOT_APPLICABLE);
  } else if (config.range === null) {
    add("range", NOT_APPLICABLE);
  } else {
    const priceMessage = "Enter a price above 0 (at most 20 significant digits).";
    const minOk = isValidPrice(config.range.min_price);
    const maxOk = isValidPrice(config.range.max_price);
    if (!minOk) add("range.min_price", priceMessage);
    if (!maxOk) add("range.max_price", priceMessage);
    if (minOk && maxOk) {
      const lo = new GD(config.range.min_price);
      const hi = new GD(config.range.max_price);
      if (!lo.lt(hi)) {
        add("range", "The minimum price must be below the maximum price.");
      } else if (hi.gt(lo.times(L.maxRangeRatio))) {
        add("range", "The maximum price may be at most 20 times the minimum price.");
      }
    }
  }

  // bins: required for bin, null otherwise.
  if (!isBin) {
    if (config.bins !== null) add("bins", NOT_APPLICABLE);
  } else if (config.bins === null) {
    add("bins", NOT_APPLICABLE);
  } else {
    const bins = config.bins;
    if (!isValidPrice(bins.anchor_price)) {
      add("bins.anchor_price", "Enter a price above 0 (at most 20 significant digits).");
    }
    if (!intWithin(bins.bin_step_bps, L.binStepBps.min, L.binStepBps.max)) {
      add("bins.bin_step_bps", "The bin step must be a whole number of bps from 1 to 1000.");
    }
    const indexesOk =
      intWithin(bins.lo, L.binIndex.min, L.binIndex.max) &&
      intWithin(bins.hi, L.binIndex.min, L.binIndex.max) &&
      bins.lo <= bins.hi &&
      intWithin(bins.hi - bins.lo + 1, L.bins.min, L.bins.max);
    if (!indexesOk) {
      add("bins", "A bin ladder needs 2 to 500 bins, between -100000 and 100000.");
    }
  }

  // dynamic: required for dynamic, null otherwise.
  if (!isDynamic) {
    if (config.dynamic !== null) add("dynamic", NOT_APPLICABLE);
  } else if (config.dynamic === null) {
    add("dynamic", NOT_APPLICABLE);
  } else {
    const d = config.dynamic;
    const decimalField = (name: string, value: string, lim: { min: string; max: string }): void => {
      if (!decimalWithin(value, lim.min, lim.max)) {
        add(`dynamic.${name}`, rangeMessage(lim.min, lim.max));
      }
    };
    const intField = (name: string, value: number, lim: { min: number; max: number }): void => {
      if (!intWithin(value, lim.min, lim.max))
        add(`dynamic.${name}`, rangeMessage(lim.min, lim.max));
    };
    decimalField("trailing_trigger_bps", d.trailing_trigger_bps, L.trailingTriggerBps);
    intField("exit_grace_seconds", d.exit_grace_seconds, L.exitGraceSeconds);
    intField("schedule_minutes", d.schedule_minutes, L.scheduleMinutes);
    decimalField("schedule_min_move_bps", d.schedule_min_move_bps, L.scheduleMinMoveBps);
    intField("cooldown_seconds", d.cooldown_seconds, L.cooldownSeconds);
    intField("max_rebalances_per_day", d.max_rebalances_per_day, L.maxRebalancesPerDay);
  }

  // ladder: rungs with auto spacing (static, dynamic); spacing_bps with manual; bins need neither.
  const ladder = config.ladder;
  const manual = ladder.spacing === "manual";
  if (!isBin && !manual) {
    if (ladder.rungs === null || !intWithin(ladder.rungs, L.rungs.min, L.rungs.max)) {
      add("ladder.rungs", "Use between 2 and 500 rungs.");
    }
  } else if (ladder.rungs !== null) {
    add("ladder.rungs", NOT_APPLICABLE);
  }
  if (isBin && manual) add("ladder.spacing", NOT_APPLICABLE);
  if (manual && !isBin) {
    if (!decimalWithin(ladder.spacing_bps, L.spacingBps.min, L.spacingBps.max)) {
      add(
        "ladder.spacing_bps",
        "Spacing must be between 0.01 and 5000 bps, with at most 2 decimals.",
      );
    }
  } else if (ladder.spacing_bps !== null) {
    add("ladder.spacing_bps", NOT_APPLICABLE);
  }
  if (manual || isBin) {
    if (ladder.placement !== 0) add("ladder.placement", NOT_APPLICABLE);
  } else if (!intWithin(ladder.placement, L.placement.min, L.placement.max)) {
    add("ladder.placement", rangeMessage(L.placement.min, L.placement.max));
  }

  if (!decimalWithin(config.take_profit_bps, L.takeProfitBps.min, L.takeProfitBps.max)) {
    add(
      "take_profit_bps",
      "Take profit must be between 0.01 and 5000 bps, with at most 2 decimals.",
    );
  }
  if (!decimalWithin(config.total_usd, L.totalUsd.min, L.totalUsd.max)) {
    add("total_usd", "Total size must be between $1 and $10,000,000, with at most 2 decimals.");
  }

  const capital = config.capital;
  if (!intWithin(capital.weighting, L.weighting.min, L.weighting.max)) {
    add("capital.weighting", rangeMessage(L.weighting.min, L.weighting.max));
  }
  if (!intWithin(capital.concentration, L.concentration.min, L.concentration.max)) {
    add("capital.concentration", rangeMessage(L.concentration.min, L.concentration.max));
  }

  const indicators = config.signals.indicators;
  if (indicators.length > L.indicators.max) {
    add("signals.indicators", "Use at most 8 indicators.");
  }
  for (const indicator of indicators) {
    for (const message of indicatorErrors(indicator)) add("signals.indicators", message);
  }

  const adaptation = config.adaptation;
  for (const name of [
    "spacing_from_volatility",
    "spacing_from_regime",
    "capital_from_regime",
    "weighting_from_momentum",
    "take_profit_from_regime",
  ] as const) {
    if (!intWithin(adaptation[name], L.adaptation.min, L.adaptation.max)) {
      add(`adaptation.${name}`, rangeMessage(L.adaptation.min, L.adaptation.max));
    }
  }

  // risk: an optional field is null when empty; "" is a mistake, not "empty".
  const risk = config.risk;
  const optionalDecimal = (value: string | null, lim: { min: string; max: string }): boolean =>
    value === null || decimalWithin(value, lim.min, lim.max);
  if (!optionalDecimal(risk.stop_loss_bps, L.stopLossBps)) {
    add("risk.stop_loss_bps", "Stop loss must be empty or between 0.01 and 5000 bps.");
  }
  if (!optionalDecimal(risk.max_position_usd, L.maxPositionUsd)) {
    add("risk.max_position_usd", "Max position must be empty or between $1 and $10,000,000.");
  }
  if (
    risk.max_open_orders !== null &&
    !intWithin(risk.max_open_orders, L.maxOpenOrders.min, L.maxOpenOrders.max)
  ) {
    add("risk.max_open_orders", "Max open orders must be empty or a whole number from 1 to 1000.");
  }
  if (!optionalDecimal(risk.activation_band_bps, L.activationBandBps)) {
    add("risk.activation_band_bps", "Activation band must be empty or between 0.01 and 10000 bps.");
  }
  if (
    !decimalWithin(risk.post_only_cushion_bps, L.postOnlyCushionBps.min, L.postOnlyCushionBps.max)
  ) {
    add("risk.post_only_cushion_bps", "Post-only cushion must be between 0 and 1000 bps.");
  }
  if (!optionalDecimal(risk.park_far_exits_bps, L.parkFarExitsBps)) {
    add("risk.park_far_exits_bps", "Park far exits must be empty or between 0.01 and 10000 bps.");
  }

  return errors;
}

/** The value at a dotted path such as "risk.max_open_orders". */
function valueAt(config: GridConfig, path: string): unknown {
  let value: unknown = config;
  for (const key of path.split(".")) {
    value =
      value !== null && typeof value === "object"
        ? (value as Record<string, unknown>)[key]
        : undefined;
  }
  return value;
}

/**
 * Two leaf values equal for the editor: decimal strings compare numerically ("10" = "10.0"), ""
 * equals only "", and anything else must be identical.
 */
function leavesEqual(a: unknown, b: unknown): boolean {
  if (typeof a === "string" && typeof b === "string") {
    if (a === b) return true;
    if (PLAIN_SIGNED.test(a) && PLAIN_SIGNED.test(b)) return new GD(a).eq(b);
    return false;
  }
  return a === b;
}

function deepEqual(a: unknown, b: unknown): boolean {
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    return a.every((item, i) => deepEqual(item, b[i]));
  }
  if (a !== null && b !== null && typeof a === "object" && typeof b === "object") {
    const ka = Object.keys(a);
    const kb = Object.keys(b);
    if (ka.length !== kb.length) return false;
    const rb = b as Record<string, unknown>;
    return ka.every(
      (k) => Object.hasOwn(rb, k) && deepEqual((a as Record<string, unknown>)[k], rb[k]),
    );
  }
  return leavesEqual(a, b);
}

/**
 * How many advanced settings (§6.4) differ from their default: decimals compare numerically,
 * null differs from any value, and a non-empty indicator list counts once.
 */
export function advancedSetCount(config: GridConfig): number {
  let count = 0;
  for (const field of ADVANCED_FIELDS) {
    const value = valueAt(config, field.path);
    if (field.path === "signals.indicators") {
      if (Array.isArray(value) && value.length > 0) count += 1;
    } else if (!leavesEqual(value, field.default)) {
      count += 1;
    }
  }
  return count;
}

/**
 * Deep equality of two configs, for "has the draft changed?". Decimal strings compare
 * numerically ("10" = "10.0"), so retyping a value in another form is not a change.
 */
export function configsEqual(a: GridConfig, b: GridConfig): boolean {
  return deepEqual(a, b);
}
