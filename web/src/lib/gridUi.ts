// Display helpers for the grid list and the grid editor (Phase 3 contract §11). Pure functions:
// they only turn configs and preview results into text. They never do money arithmetic; the
// numbers come from the grid maths (src/lib/grid) as decimal strings, the only rounding here is
// roundForDisplay's, for "$208"-style labels (D-079), and the only sum is the split legend's
// whole-dollar subtraction, done with GD.

import type {
  ApiFieldError,
  DecimalString,
  GridConfig,
  GridStatus,
  Issue,
  PreviewResult,
} from "../api/types";
import type { PillTone } from "../components/ui/Pill";
import { GD, canon, roundForDisplay, type FieldError, type SignalIndicator } from "./grid";
import { decimalsOf, isPlainDecimal } from "./decimal";
import { DASH, formatDecimal, formatPrice } from "./format";

// ---------------------------------------------------------------------------------------------
// Statuses (D-087)
// ---------------------------------------------------------------------------------------------

/**
 * The 13 grid statuses, most serious first, with the sentence the list page's legend shows.
 * The same sentences as the engine's GRID_STATUS_MEANINGS (engine/app/grid/status.py) and the
 * ARCHITECTURE §9.11 legend table: change all three together.
 */
export const GRID_STATUSES: readonly { status: GridStatus; meaning: string }[] = [
  {
    // Phase 4 review: an ERROR grid is not "stopped". It stays ON, its take-profits keep resting
    // (they can fill) and its stop loss is still checked (it can still cancel and sell).
    status: "error",
    meaning:
      "An error it could not recover from: its bids are cancelled and nothing new is placed, but its take-profits keep resting and its stop loss is still checked; open the grid to see why, and switch it off and on to retry.",
  },
  {
    // Phase 4 review: a stop that fires while the engine is DISARMED cancels the grid's orders
    // but cannot sell; the grid stays ON holding everything, and the next arm sells it at once.
    // "Closed its position" read as flat.
    status: "stop_loss_hit",
    meaning:
      "The stop loss fired: the grid cancels its orders and sells what it holds (while DISARMED the sale waits for the arm; switch the grid off to cancel it); it then stays off until you switch it on again.",
  },
  {
    status: "reconcile_mismatch",
    meaning:
      "The venue's orders or position disagree with the grid's records; trading is paused until they match.",
  },
  {
    status: "venue_down",
    meaning:
      "The venue is disconnected or its data is stale; the grid places nothing new until it is back.",
  },
  {
    status: "rate_limited",
    meaning: "The venue's request budget is used up; order changes wait until it refills.",
  },
  {
    status: "stopping",
    meaning: "Switched off and cancelling its orders; some may still rest until this finishes.",
  },
  {
    status: "max_position",
    meaning: "Holding its max position: buys are paused, take-profits still rest.",
  },
  {
    status: "out_of_range",
    meaning: "Price is outside the range: the grid rests nothing until it comes back inside.",
  },
  { status: "paused_by_signal", meaning: "The signal panel is not bullish, so buys are paused." },
  { status: "rebalancing", meaning: "A dynamic grid is moving its range." },
  {
    status: "running",
    meaning: "Switched on, the engine is armed, and the grid is resting orders.",
  },
  {
    status: "disarmed",
    meaning:
      "Switched on, but the engine is disarmed: it places no new orders. Orders left from before a restart can still fill.",
  },
  // Phase 4 (Part 5 §9.11): grids run now, so "stopped" just says what it is.
  { status: "stopped", meaning: "Switched off: no orders." },
];

/** The status pill's colour: danger for the three worst, warning for the middle, ok, muted. */
export function statusTone(status: GridStatus): PillTone {
  switch (status) {
    case "error":
    case "stop_loss_hit":
    case "reconcile_mismatch":
      return "danger";
    case "venue_down":
    case "rate_limited":
    case "stopping":
    case "max_position":
    case "out_of_range":
    case "paused_by_signal":
      return "warn";
    case "rebalancing":
    case "running":
      return "ok";
    case "disarmed":
    case "stopped":
      return "neutral";
  }
}

// ---------------------------------------------------------------------------------------------
// Numbers as text (the editor's display rules, §11.4)
// ---------------------------------------------------------------------------------------------

/**
 * A USD amount as "$" plus whole dollars with thousands separators: "208.05" -> "$208",
 * "2900" -> "$2,900". Rounded half-even for display only. "—" for null or unreadable text.
 */
export function displayUsd(value: DecimalString | null | undefined): string {
  if (typeof value !== "string" || !isPlainDecimal(value)) return DASH;
  return `$${formatPrice(roundForDisplay(value.trim(), 0))}`;
}

/**
 * A USD amount with cents: "9.99" -> "$9.99", "2900" -> "$2,900.00". For amounts read against a
 * minimum (a rung below the venue's minimum order value), where whole dollars would round $9.99
 * up to "$10". The maths already rounded the value to cents; this only pads it.
 */
export function displayUsdCents(value: DecimalString | null | undefined): string {
  if (typeof value !== "string" || !isPlainDecimal(value)) return DASH;
  return `$${formatPrice(roundForDisplay(value.trim(), 2))}`;
}

/**
 * The capital split bar's legend: resting now, waiting and the total, as whole dollars that add
 * up. The maths gives resting + waiting = total exactly, but rounding each of the three on its
 * own can leave the legend a dollar out ("$7,132 + $49,627" next to "total $56,758"), which reads
 * as a maths error. So waiting is shown as the rounded total minus the rounded resting amount,
 * worked out exactly with GD (never a JS number). Anything missing or unreadable shows "—".
 */
export function capitalSplitLegend(
  resting: DecimalString | null | undefined,
  waiting: DecimalString | null | undefined,
  total: DecimalString | null | undefined,
): { resting: string; waiting: string; total: string } {
  const separately = {
    resting: displayUsd(resting),
    waiting: displayUsd(waiting),
    total: displayUsd(total),
  };
  if (typeof resting !== "string" || !isPlainDecimal(resting)) return separately;
  if (typeof total !== "string" || !isPlainDecimal(total)) return separately;
  const restingWhole = roundForDisplay(resting.trim(), 0);
  const totalWhole = roundForDisplay(total.trim(), 0);
  const waitingWhole = new GD(totalWhole).minus(restingWhole);
  // Resting never exceeds the total, so this cannot be negative; if it ever were, show the
  // three amounts as they are rather than a made-up difference.
  if (waitingWhole.isNegative()) return separately;
  return {
    resting: `$${formatPrice(restingWhole)}`,
    waiting: `$${formatPrice(canon(waitingWhole))}`,
    total: `$${formatPrice(totalWhole)}`,
  };
}

/** A price padded to the market's tick decimals (never rounded): "110.3" -> "110.300". */
export function displayPrice(
  value: DecimalString | null | undefined,
  tickSize: DecimalString | null | undefined,
): string {
  if (typeof value !== "string") return DASH;
  const decimals =
    typeof tickSize === "string" && isPlainDecimal(tickSize) ? decimalsOf(tickSize) : null;
  return formatDecimal(value, decimals);
}

/** A canonical string with a unit, or "—": ("112.4", " bps") -> "112.4 bps". */
export function withUnit(value: string | number | null | undefined, unit: string): string {
  return value === null || value === undefined || value === "" ? DASH : `${value}${unit}`;
}

// ---------------------------------------------------------------------------------------------
// The grid list's GRID column, and the editor's slider readouts
// ---------------------------------------------------------------------------------------------

const DYNAMIC_MODE_WORD: Record<NonNullable<GridConfig["dynamic"]>["mode"], string> = {
  trailing: "trailing",
  rebalance_on_exit: "rebalance on exit",
  schedule: "schedule",
};

/**
 * "static", "dynamic · trailing ↻3" (the mode, then how many times the range moved: the runtime's
 * rebalance count) or "bin · 50 bps".
 */
export function gridTypeText(config: GridConfig, rebalances = 0): string {
  if (config.grid_type === "dynamic" && config.dynamic) {
    return `dynamic · ${DYNAMIC_MODE_WORD[config.dynamic.mode]} ↻${rebalances}`;
  }
  if (config.grid_type === "bin" && config.bins) return `bin · ${config.bins.bin_step_bps} bps`;
  return config.grid_type;
}

/** RUNG PLACEMENT's readout: "even", "packed low 40%", "packed high 25%". */
export function placementReadout(p: number): string {
  if (p === 0) return "even";
  return p < 0 ? `packed low ${-p}%` : `packed high ${p}%`;
}

/** CAPITAL WEIGHTING's readout: "even", "bottom 30%", "top 30%". */
export function weightingReadout(w: number): string {
  if (w === 0) return "even";
  return w < 0 ? `bottom ${-w}%` : `top ${w}%`;
}

/** An adaptation slider's readout: "off" at 0, else "40%". */
export function adaptationReadout(n: number): string {
  return n === 0 ? "off" : `${n}%`;
}

const INDICATOR_NAME: Record<SignalIndicator["kind"], string> = {
  ema: "EMA",
  rsi: "RSI",
  atr: "ATR",
  regime: "regime",
};

/** The three summary chips of the signal panel: which indicators cover trend, momentum, volatility. */
export function indicatorChips(indicators: readonly SignalIndicator[]): {
  trend: string;
  momentum: string;
  volatility: string;
} {
  const names = (kinds: SignalIndicator["kind"][]) => {
    const present = kinds.filter((k) => indicators.some((i) => i.kind === k));
    return present.length === 0 ? "none" : present.map((k) => INDICATOR_NAME[k]).join(" + ");
  };
  return {
    trend: names(["ema", "regime"]),
    momentum: names(["rsi"]),
    volatility: names(["atr"]),
  };
}

// ---------------------------------------------------------------------------------------------
// The summary chip line (§11.4)
// ---------------------------------------------------------------------------------------------

const TYPE_WORD: Record<GridConfig["grid_type"], string> = {
  static: "Static",
  dynamic: "Dynamic",
  bin: "Bin",
};

/** "12 rungs $500 · 10 bps · Static". `rungs` null (not known yet) shows "—". */
export function summaryHeadline(config: GridConfig, rungs: number | null): string {
  const count = rungs === null ? DASH : String(rungs);
  return `${count} rungs ${displayUsd(config.total_usd)} · ${config.take_profit_bps} bps · ${TYPE_WORD[config.grid_type]}`;
}

/**
 * The tags after the headline, in the contract's order, each only when it applies:
 * SIGNALS OFF / SIGNALS n, MAX POS $x, x OF n ORDERS, CURVE / BID ASK, CONCENTRATED c%,
 * PACKED LOW / HIGH p%, TILT BOTTOM / TOP w%, MANUAL SPACING, STOP x BPS, ADAPTIVE, the dynamic
 * mode, BIN x BPS.
 *
 * "x OF n ORDERS" applies only when the order cap is below the rung count, i.e. when it really
 * limits how many rungs can rest ("8 OF 12 ORDERS"). Lighter's cap of 30 on a 12-rung grid
 * would read "30 OF 12 ORDERS", which says nothing; the venue_order_cap warning still explains
 * the cap in the issues list.
 */
export function summaryTags(config: GridConfig, preview: PreviewResult | null): string[] {
  const tags: string[] = [];
  const n = config.signals.indicators.length;
  tags.push(n === 0 ? "SIGNALS OFF" : `SIGNALS ${n}`);
  if (config.risk.max_position_usd !== null) {
    tags.push(`MAX POS ${displayUsd(config.risk.max_position_usd)}`);
  }
  if (
    preview &&
    preview.ladder.rest_cap !== null &&
    preview.ladder.rest_cap < preview.ladder.rungs
  ) {
    tags.push(`${preview.ladder.rest_cap} OF ${preview.ladder.rungs} ORDERS`);
  }
  const { shape, concentration: c, weighting: w } = config.capital;
  if (shape === "curve") tags.push("CURVE");
  if (shape === "bid_ask") tags.push("BID ASK");
  if (shape !== "spot" && c > 0) tags.push(`CONCENTRATED ${c}%`);
  const p = config.ladder.placement;
  if (p < 0) tags.push(`PACKED LOW ${-p}%`);
  if (p > 0) tags.push(`PACKED HIGH ${p}%`);
  if (w < 0) tags.push(`TILT BOTTOM ${-w}%`);
  if (w > 0) tags.push(`TILT TOP ${w}%`);
  if (config.ladder.spacing === "manual") tags.push("MANUAL SPACING");
  if (config.risk.stop_loss_bps !== null) tags.push(`STOP ${config.risk.stop_loss_bps} BPS`);
  if (config.adaptation.enabled) tags.push("ADAPTIVE");
  if (config.grid_type === "dynamic" && config.dynamic) {
    tags.push(DYNAMIC_MODE_WORD[config.dynamic.mode].toUpperCase());
  }
  if (config.grid_type === "bin" && config.bins) tags.push(`BIN ${config.bins.bin_step_bps} BPS`);
  return tags;
}

// ---------------------------------------------------------------------------------------------
// The issues list (§11.4)
// ---------------------------------------------------------------------------------------------

export type IssueItem =
  | { kind: "single"; issue: Issue }
  | { kind: "group"; code: string; severity: Issue["severity"]; summary: string; issues: Issue[] };

/** Per-rung codes that are grouped into one line when several rungs have them. */
const RUNG_GROUP_TEXT: Record<string, (n: number) => string> = {
  rung_below_min_notional: (n) =>
    n === 1
      ? "1 rung is below the minimum order value"
      : `${n} rungs are below the minimum order value`,
  rung_below_min_size: (n) =>
    n === 1
      ? "1 rung is below the minimum order size"
      : `${n} rungs are below the minimum order size`,
  rung_prices_collide: (n) =>
    n === 1
      ? "1 rung rounds to the same price as the rung below it"
      : `${n} rungs round to the same price as the rung below them`,
};

/**
 * Errors first, then warnings, each in the order the maths reported them. Several issues of one
 * per-rung kind become one group ("12 rungs are below the minimum order value") whose single
 * messages sit behind a disclosure; a kind that hit one rung stays a single line.
 */
export function groupIssues(issues: readonly Issue[]): IssueItem[] {
  const items: IssueItem[] = [];
  for (const severity of ["error", "warning"] as const) {
    const ofSeverity = issues.filter((i) => i.severity === severity);
    const done = new Set<string>();
    for (const issue of ofSeverity) {
      const text = RUNG_GROUP_TEXT[issue.code];
      if (!text) {
        items.push({ kind: "single", issue });
        continue;
      }
      if (done.has(issue.code)) continue;
      done.add(issue.code);
      const same = ofSeverity.filter((i) => i.code === issue.code);
      items.push(
        same.length === 1
          ? { kind: "single", issue }
          : { kind: "group", code: issue.code, severity, summary: text(same.length), issues: same },
      );
    }
  }
  return items;
}

// ---------------------------------------------------------------------------------------------
// The engine's own field errors (a 422 validation_error on Save)
// ---------------------------------------------------------------------------------------------

/**
 * The engine's field errors as the editor's: where in the saved config each one is, as a dotted
 * path ("total_usd", "range.min_price"), with the engine's own words. The request's wrapper
 * ("body", "config") is dropped, and a list index ends the path, so an indicator's error belongs
 * to "signals.indicators" like the editor's own. An error about the whole config is "config".
 *
 * The editor's validateDraft checks the same rules first, so this only shows up when the two
 * disagree; it then says which setting the engine refused instead of a bare "Invalid request."
 */
export function engineFieldErrors(fields: readonly ApiFieldError[]): FieldError[] {
  return fields.map(({ loc, msg }) => {
    const parts = [...loc];
    if (parts[0] === "body") parts.shift();
    if (parts[0] === "config") parts.shift();
    const names: string[] = [];
    for (const part of parts) {
      if (typeof part !== "string") break;
      names.push(part);
    }
    return {
      field: names.length > 0 ? names.join(".") : "config",
      message: `The engine refused this value: ${msg}`,
    };
  });
}

// ---------------------------------------------------------------------------------------------
// The engine check (§11.8)
// ---------------------------------------------------------------------------------------------

export interface Difference {
  /** "stats.avg_cost_if_filled", "rungs[3].price", or "(whole result)". */
  path: string;
  browser: unknown;
  engine: unknown;
}

function isObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

/**
 * The first place where two JSON values differ (depth first, in key order), or null when they
 * are exactly equal. Strings are compared as text: "110.67" and "110.670" differ, on purpose,
 * because both sides print canonical strings and must agree to the last character.
 */
export function firstDifference(browser: unknown, engine: unknown, path = ""): Difference | null {
  const here = path === "" ? "(whole result)" : path;
  if (Array.isArray(browser) && Array.isArray(engine)) {
    const n = Math.max(browser.length, engine.length);
    for (let i = 0; i < n; i++) {
      if (i >= browser.length || i >= engine.length) {
        return { path: `${path}.length`, browser: browser.length, engine: engine.length };
      }
      const d = firstDifference(browser[i], engine[i], `${path}[${i}]`);
      if (d) return d;
    }
    return null;
  }
  if (isObject(browser) && isObject(engine)) {
    const keys = [...Object.keys(browser), ...Object.keys(engine).filter((k) => !(k in browser))];
    for (const key of keys) {
      const sub = path === "" ? key : `${path}.${key}`;
      if (!(key in browser) || !(key in engine)) {
        return { path: sub, browser: browser[key], engine: engine[key] };
      }
      const d = firstDifference(browser[key], engine[key], sub);
      if (d) return d;
    }
    return null;
  }
  return Object.is(browser, engine) ? null : { path: here, browser, engine };
}

// ---------------------------------------------------------------------------------------------
// Inputs
// ---------------------------------------------------------------------------------------------

/**
 * What an integer input's text puts into the draft: a whole number; null for an empty optional
 * field; otherwise the raw text itself. Keeping the raw text (like the decimal inputs do) means
 * the field keeps showing what was typed and validateDraft reports it under the field; such a
 * draft can never be saved, because Save stays disabled while any field has an error.
 */
export function intFromText(text: string, nullable: boolean): number | null {
  const t = text.trim();
  if (t === "" && nullable) return null;
  // Up to 9 digits: every integer setting fits (bin numbers go to ±100000), and Number() of a
  // whole number this size is exact.
  if (/^-?\d{1,9}$/.test(t)) return Number(t);
  return text as unknown as number;
}

/** A decimal input's text for the draft: null for an empty optional field, else the text. */
export function decimalFromText(text: string, nullable: boolean): string | null {
  return nullable && text.trim() === "" ? null : text;
}
