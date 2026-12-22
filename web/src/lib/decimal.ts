// Exact helpers for the engine's Decimal strings ("109.675", "-0.0000041462").
//
// The engine computes every market number with Decimal and sends it as a plain-notation string
// (DECISIONS D-063). The browser must never turn those into floats for anything but drawing the
// chart, because a float cannot hold most decimal fractions exactly (0.1 + 0.2 !== 0.3). So these
// helpers work on the digits themselves, with BigInt where they need arithmetic.

import type { DecimalString, MarketListing } from "../api/types";

/** A plain decimal: optional sign, digits, optional fraction. No exponent, no separators. */
const PLAIN = /^([+-]?)(\d+)(?:\.(\d+))?$/;

interface Parsed {
  negative: boolean;
  /** All digits without the point, as an integer (sign not included). */
  digits: bigint;
  /** How many of those digits are after the point. */
  scale: number;
  intPart: string;
  fracPart: string;
}

function parse(value: DecimalString): Parsed {
  const match = PLAIN.exec(value.trim());
  if (!match) throw new RangeError(`Not a plain decimal string: '${value}'`);
  const [, sign, intPart = "0", fracPart = ""] = match;
  return {
    negative: sign === "-",
    digits: BigInt(intPart + fracPart),
    scale: fracPart.length,
    intPart,
    fracPart,
  };
}

/** True for a plain decimal string these helpers can read: "109.66", "-0.5", "3" (not "1e-8"). */
export function isPlainDecimal(value: string): boolean {
  return PLAIN.test(value.trim());
}

/**
 * Number of decimals a step implies, ignoring trailing zeros: "0.0100" -> 2, "1" -> 0, "10" -> 0.
 * Used for how many decimals to show for a market's tick size.
 */
export function decimalsOf(step: DecimalString): number {
  return parse(step).fracPart.replace(/0+$/, "").length;
}

/**
 * A decimal string with at least `minDecimals` decimals, so a column of prices or sizes lines up:
 * a shorter fraction is padded with zeros, and trailing zeros past `minDecimals` are dropped.
 * It never rounds, so a digit that carries value is never lost (a mid half-way between two ticks
 * keeps its extra digit):
 *   "86.2", 3 -> "86.200";  "83034.33500000", 2 -> "83034.335";  "83034.33000000", 2 -> "83034.33";
 *   "5", 2 -> "5.00";  "0.40", 0 -> "0.4";  "-0.000", 2 -> "0.00" (never a negative zero).
 */
export function padDecimals(value: DecimalString, minDecimals: number): string {
  if (!Number.isInteger(minDecimals) || minDecimals < 0) {
    throw new RangeError(`minDecimals must be a whole number >= 0, got ${minDecimals}`);
  }
  const { negative, digits, intPart, fracPart } = parse(value);
  const frac = fracPart.replace(/0+$/, "").padEnd(minDecimals, "0");
  const body = frac === "" ? intPart : `${intPart}.${frac}`;
  return negative && digits !== 0n ? `-${body}` : body;
}

/**
 * A fraction as a percent string with exactly `decimals` decimals, rounded half away from zero:
 * "0.0000125", 4 -> "0.0013"; "-0.0000041462", 4 -> "-0.0004"; "0", 4 -> "0.0000".
 * A value that rounds to zero never prints as "-0.0000".
 */
export function fractionToPercent(value: DecimalString, decimals: number): string {
  if (!Number.isInteger(decimals) || decimals < 0) {
    throw new RangeError(`decimals must be a whole number >= 0, got ${decimals}`);
  }
  const { negative, digits, scale } = parse(value);
  // value = digits * 10^-scale, so percent = digits * 10^(2 - scale). We want it as a whole number
  // of 10^-decimals units: digits * 10^(2 - scale + decimals), rounded.
  const shift = 2 - scale + decimals;
  let units: bigint;
  if (shift >= 0) {
    units = digits * 10n ** BigInt(shift);
  } else {
    const divisor = 10n ** BigInt(-shift);
    units = digits / divisor;
    // Half away from zero: we round the magnitude, the sign is added back afterwards.
    if ((digits % divisor) * 2n >= divisor) units += 1n;
  }
  const text = units.toString().padStart(decimals + 1, "0");
  const intText = text.slice(0, text.length - decimals);
  const fracText = text.slice(text.length - decimals);
  const body = decimals > 0 ? `${intText}.${fracText}` : intText;
  return negative && units !== 0n ? `-${body}` : body;
}

/** Exact comparison of two decimal strings: -1 when a < b, 0 when equal, 1 when a > b. */
export function compareDecimal(a: DecimalString, b: DecimalString): -1 | 0 | 1 {
  const pa = parse(a);
  const pb = parse(b);
  // Bring both to the same number of fraction digits, then compare signed integers.
  const scale = Math.max(pa.scale, pb.scale);
  const va = (pa.negative ? -1n : 1n) * pa.digits * 10n ** BigInt(scale - pa.scale);
  const vb = (pb.negative ? -1n : 1n) * pb.digits * 10n ** BigInt(scale - pb.scale);
  return va < vb ? -1 : va > vb ? 1 : 0;
}

/**
 * How many decimals to show for a market's prices: the tick size's decimals, reduced on venues
 * that limit significant figures (Hyperliquid allows 5): a BTC price of "82794" has 5 digits before
 * the point, so it gets 0 decimals even though the tick is 0.1.
 *
 * "Digits before the point" ignores leading zeros: "0.0123" has none, so a sub-1 price keeps up to
 * `max_price_sig_figs` decimals (still capped by the tick).
 */
export function pricePrecision(market: MarketListing, refPrice: DecimalString | null): number {
  const tickDecimals = decimalsOf(market.tick_size);
  if (market.max_price_sig_figs === null || refPrice === null) return tickDecimals;
  const integerDigits = parse(refPrice).intPart.replace(/^0+/, "").length;
  return Math.min(tickDecimals, Math.max(0, market.max_price_sig_figs - integerDigits));
}
