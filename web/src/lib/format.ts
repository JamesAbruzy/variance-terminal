// Display formatters. These only turn values into text for the screen: never use their output
// (or a float parsed from a Decimal string) for money math. All use the en-US locale.

import { isPlainDecimal, padDecimals } from "./decimal";

export const DASH = "—";

type Numeric = number | string | null | undefined;

/** Turn an API value into a finite number, or null for "no value". */
function toNumber(value: Numeric): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") {
    if (value.trim() === "") return null;
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }
  return Number.isFinite(value) ? value : null;
}

// Cache formatters: building an Intl.NumberFormat is slow, and tables call these a lot.
const numberFormats = new Map<string, Intl.NumberFormat>();

function fixed(n: number, minDecimals: number, maxDecimals: number = minDecimals): string {
  const key = `${minDecimals}:${maxDecimals}`;
  let fmt = numberFormats.get(key);
  if (!fmt) {
    fmt = new Intl.NumberFormat("en-US", {
      minimumFractionDigits: minDecimals,
      maximumFractionDigits: maxDecimals,
    });
    numberFormats.set(key, fmt);
  }
  return withSign(n < 0, fmt.format(Math.abs(n)));
}

/** Prefix a minus sign, but never print "-0" for a value that rounded to zero. */
function withSign(negative: boolean, text: string): string {
  return negative && /[1-9]/.test(text) ? `-${text}` : text;
}

const COMPACT_UNITS = [
  { size: 1e9, suffix: "B" },
  { size: 1e6, suffix: "M" },
  { size: 1e3, suffix: "K" },
] as const;

/** 24_800_000 -> "24.8M", 6_000_000 -> "6M" (one decimal, trailing ".0" dropped). */
function compact(abs: number, decimals: number): string {
  for (let i = 0; i < COMPACT_UNITS.length; i++) {
    const unit = COMPACT_UNITS[i]!;
    if (abs < unit.size) continue;
    const scaled = abs / unit.size;
    const bigger = COMPACT_UNITS[i - 1];
    // 999_960 would print as "1,000K"; move up a unit so it reads "1M" instead.
    if (bigger && Number(scaled.toFixed(1)) >= 1000) {
      return fixed(abs / bigger.size, 0, 1) + bigger.suffix;
    }
    return fixed(scaled, 0, 1) + unit.suffix;
  }
  if (Number(abs.toFixed(decimals)) >= 1000) return "1K"; // e.g. 999.7 rounds up to 1,000
  return fixed(abs, decimals);
}

/** "$1,619", "-$81", "$42.50" (decimals: 2), "$1.1B" (compact). */
export function formatUsd(
  value: Numeric,
  opts: { decimals?: number; compact?: boolean } = {},
): string {
  const n = toNumber(value);
  if (n === null) return DASH;
  const decimals = opts.decimals ?? 0;
  const abs = Math.abs(n);
  const body = opts.compact ? compact(abs, decimals) : fixed(abs, decimals);
  return withSign(n < 0, `$${body}`);
}

/** Basis points: "10 bps", "0.2 bps" (decimals: 1), "-5 bps". */
export function formatBps(value: Numeric, decimals = 0): string {
  const n = toNumber(value);
  if (n === null) return DASH;
  return `${fixed(n, decimals)} bps`;
}

const PLAIN_DECIMAL = /^([+-]?)(\d+)(?:\.(\d+))?$/;

function groupThousands(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/**
 * Prices.
 * - A Decimal string with no `decimals`: keep its digits exactly (no float round trip), only add
 *   thousands separators: "0.00000123" stays "0.00000123", "110.30" stays "110.30".
 * - A number with no `decimals`: up to 8 fraction digits, trailing zeros trimmed.
 * - With `decimals`: fixed number of decimals.
 */
export function formatPrice(value: Numeric, decimals?: number): string {
  if (typeof value === "string" && decimals === undefined) {
    const match = PLAIN_DECIMAL.exec(value.trim());
    if (match) {
      const [, sign, intPart, fracPart] = match;
      const grouped = groupThousands(intPart!);
      return `${sign === "-" ? "-" : ""}${grouped}${fracPart ? `.${fracPart}` : ""}`;
    }
  }
  const n = toNumber(value);
  if (n === null) return DASH;
  return decimals === undefined ? fixed(n, 0, 8) : fixed(n, decimals);
}

/**
 * A market price or size lined up to the market's precision: at least `decimals` decimals (padded
 * with zeros, never rounded, see padDecimals in decimal.ts), plus thousands separators.
 * "86.2", 3 -> "86.200"; "83034.33500000", 2 -> "83,034.335"; null -> "—".
 * `decimals` null (precision unknown) or a value that is not a plain decimal string: formatPrice,
 * which shows the value exactly as given.
 */
export function formatDecimal(
  value: string | null | undefined,
  decimals: number | null | undefined,
): string {
  if (typeof value !== "string" || decimals === null || decimals === undefined) {
    return formatPrice(value);
  }
  if (!isPlainDecimal(value)) return formatPrice(value);
  return formatPrice(padDecimals(value, decimals));
}

/** How long ago, from an age in milliseconds: "<1s ago", "2s ago", "1m ago", "2h ago", "3d ago". */
export function formatAgo(ageMs: Numeric): string {
  const age = toNumber(ageMs);
  if (age === null) return DASH;
  if (age < 1000) return "<1s ago"; // also covers small negative ages from clock jitter
  const seconds = Math.floor(age / 1000);
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

/** Venue latency as seconds with one decimal, like the reference header ("Lighter 0.0s"). */
export function formatLatency(ms: Numeric): string {
  const n = toNumber(ms);
  if (n === null) return "n/c";
  // Round in whole tenths of a second with integer math, so 50 ms is reliably "0.1s".
  const tenths = Math.round(Math.max(0, n) / 100);
  return `${(tenths / 10).toFixed(1)}s`;
}

/**
 * Time of day in UTC from an ISO time, "12:00:01" (the chart's time axis is UTC too, so the two
 * always agree). "—" for a missing or unreadable time.
 */
export function formatClockUtc(iso: string | null | undefined): string {
  if (!iso) return DASH;
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return DASH;
  return new Date(ms).toISOString().slice(11, 19);
}

/** The largest time a Date holds (ms from 1970, either way); beyond it toISOString throws. */
const MAX_DATE_MS = 8.64e15;

/** Milliseconds of a time given as ms or as an ISO string; null when missing or unreadable. */
function msOf(value: number | string | null | undefined): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) && Math.abs(value) <= MAX_DATE_MS ? value : null;
  }
  if (typeof value !== "string" || value === "") return null;
  const ms = Date.parse(value);
  return Number.isNaN(ms) ? null : ms;
}

/**
 * A UTC time with as much of the date as it needs, for records that can be days old (open
 * orders, fills, the reconciliation log; Phase 4 review: a clock time alone made yesterday's
 * 14:02 look like today's):
 * - "14:02:05" on the same UTC day as `now`;
 * - "10-16 14:02:05" (month-day) on another day of the same UTC year;
 * - "2025-12-31 23:59:59" in another year, or when `now` is missing or unreadable (the full date
 *   is never wrong).
 * `now` is ms or an ISO time; prefer the engine's `server_time` of the same answer, so a browser
 * clock that is off cannot hide a date. "—" for a missing or unreadable time.
 */
export function formatDateTimeUtc(
  iso: string | null | undefined,
  now: number | string | null | undefined,
): string {
  const ms = msOf(iso);
  if (ms === null) return DASH;
  const text = new Date(ms).toISOString(); // "2026-10-16T14:02:05.123Z"
  const clock = text.slice(11, 19);
  const nowMs = msOf(now);
  // Years before 0 or after 9999 do not fit "YYYY-": show the full ISO date as it is.
  if (text.length !== 24) return `${text.slice(0, -14)} ${clock}`;
  if (nowMs === null) return `${text.slice(0, 10)} ${clock}`;
  const nowText = new Date(nowMs).toISOString();
  if (nowText.slice(0, 10) === text.slice(0, 10)) return clock;
  if (nowText.slice(0, 4) === text.slice(0, 4)) return `${text.slice(5, 10)} ${clock}`;
  return `${text.slice(0, 10)} ${clock}`;
}

/**
 * The full UTC time for a title attribute ("2026-10-16T14:02:05.123Z"), so a shortened time can
 * be read in full; undefined for a missing or unreadable time (no title).
 */
export function fullTimeUtc(iso: string | null | undefined): string | undefined {
  const ms = msOf(iso);
  return ms === null ? undefined : new Date(ms).toISOString();
}
