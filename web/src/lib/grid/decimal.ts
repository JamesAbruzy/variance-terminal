// The grid library's number type and its basic helpers (Phase 3 contract §5.2, §5.3, §5.5).
//
// WHY a private Decimal clone: the engine computes every grid with Python's decimal module at
// 50 significant digits, rounding half-even, and the browser must give the same answer to the
// last digit (the golden vectors check it). `GD` is decimal.js configured exactly like that.
// It is a clone, so nothing else in the app can change its settings with Decimal.set(), and
// its huge toExpNeg/toExpPos mean it never prints an exponent ("1e-8").
//
// Rule of the library: every price, size, USD amount, bps or percent is a GD value or a decimal
// string. It never goes through a JS number, because a number cannot hold 0.1 exactly.

import Decimal from "decimal.js";

import type { DecimalString } from "../../api/types";

export const GD = Decimal.clone({
  precision: 50,
  rounding: Decimal.ROUND_HALF_EVEN,
  toExpNeg: -9e15,
  toExpPos: 9e15,
  minE: -9e15,
  maxE: 9e15,
  modulo: Decimal.ROUND_DOWN,
  crypto: false,
});

/** The rounding modes the contract names (§5.3), as decimal.js constants. */
export const HALF_EVEN = Decimal.ROUND_HALF_EVEN;
export const DOWN = Decimal.ROUND_DOWN; // toward zero
export const CEILING = Decimal.ROUND_CEIL; // toward +infinity
export const FLOOR = Decimal.ROUND_FLOOR; // toward -infinity
export type RoundingMode = Decimal.Rounding;

/** Significant digits a computed price keeps before it is rounded to the tick (§5.6). */
export const SNAP_DIGITS = 30;

/** An integer (a count, an index, a slider position) as an exact GD: the contract's D(i). */
export function D(i: number): Decimal {
  return new GD(i);
}

/** A decimal string as an exact GD (building from a string never rounds). */
export function dec(value: DecimalString): Decimal {
  return new GD(value);
}

/**
 * SNAP(a): keep 30 significant digits, half-even.
 * WHY: exp() and ln() are correct to 50 digits, but a rung that is mathematically exactly on a
 * tick (6.25) can come out as 6.2499...98, which would then round DOWN a whole tick. Cutting to
 * 30 digits first removes that noise while keeping far more precision than any tick needs.
 */
export function snap(a: Decimal): Decimal {
  return a.toSignificantDigits(SNAP_DIGITS, HALF_EVEN);
}

/** Q(a, dp, MODE): round to `dp` decimal places with the given mode. */
export function q(a: Decimal, dp: number, mode: RoundingMode): Decimal {
  return a.toDecimalPlaces(dp, mode);
}

/**
 * canon(a): the canonical string of a decimal (§5.5): plain notation, no exponent, no trailing
 * fractional zeros, never "-0". "110.670" -> "110.67", "500.00" -> "500".
 */
export function canon(value: Decimal): string {
  // decimal.js keeps no trailing zeros, and toFixed() without an argument never uses an exponent.
  const text = value.toFixed();
  return text === "-0" ? "0" : text;
}

/** fixed2(a): half-even to 2 decimals, always printed with 2 ("41.6" -> "41.60"). */
export function fixed2(value: Decimal): string {
  const rounded = q(value, 2, HALF_EVEN);
  // A tiny negative value rounds to zero; never print "-0.00".
  return rounded.isZero() ? "0.00" : rounded.toFixed(2);
}

/**
 * fixed2Down(a): rounded DOWN (toward zero) to 2 decimals, always printed with 2 ("9.9984" ->
 * "9.99", "80" -> "80.00"). For an amount a message compares with a minimum: an order worth
 * $9.9984 is below a $10 minimum, and half-even would print it as "$10.00".
 */
export function fixed2Down(value: Decimal): string {
  const rounded = q(value, 2, DOWN);
  return rounded.isZero() ? "0.00" : rounded.toFixed(2);
}

/** dp(step): how many decimals a step has once trailing zeros are dropped ("0.010" -> 2). */
export function stepDecimals(step: Decimal): number {
  return step.decimalPlaces();
}

/**
 * Round a decimal string half-even to `decimals` places and print exactly that many:
 * ("208.05", 0) -> "208"; ("112.4", 0) -> "112"; ("0.5", 0) -> "0"; ("1.5", 0) -> "2".
 * For display only (the editor's "$208" and "112 bps"); never feed the result back into maths.
 */
export function roundForDisplay(value: DecimalString, decimals: number): string {
  if (!Number.isInteger(decimals) || decimals < 0) {
    throw new RangeError(`decimals must be a whole number >= 0, got ${decimals}`);
  }
  const rounded = new GD(value).toDecimalPlaces(decimals, HALF_EVEN);
  // decimal.js prints "-0" for a small negative value that rounds to zero; a zero has no sign.
  return rounded.isZero() ? new GD(0).toFixed(decimals) : rounded.toFixed(decimals);
}

const PLAIN_UNSIGNED = /^\d+(\.\d+)?$/;

/**
 * True for text a price or amount input may hold: digits with an optional fraction, no sign, no
 * exponent, no spaces, and above zero. "110.30" yes; "0", "-1", "1e3", " 5", ".5", "5." no.
 */
export function isPlainPositiveDecimal(text: string): boolean {
  return PLAIN_UNSIGNED.test(text) && new GD(text).gt(0);
}
