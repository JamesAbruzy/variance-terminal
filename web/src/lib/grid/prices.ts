// Rounding prices to a market's price step, and the price helpers the editor's range uses
// (Phase 3 contract §5.4 and §7.13).
//
// roundPrice mirrors the engine's app.core.money.round_price_to_tick exactly. The important rule
// (Part 2 §8.12): never divide first and round the quotient. At 50 digits a quotient such as
// 199.999...98 can already have been rounded UP to 200 before the "round down" runs, and a bid
// would then sit one step ABOVE its price. Counting whole steps with exact integer division
// avoids that.

import type Decimal from "decimal.js";

import type { DecimalString } from "../../api/types";
import { D, GD, HALF_EVEN, canon, dec, q, snap } from "./decimal";
import type { GridRange, MarketMetaInput } from "./types";

export type PriceRounding = "down" | "up" | "nearest";

/**
 * r + r below can need one digit more than r; 51 digits keep it exact, as the engine does.
 * Used only for that one comparison, and its result never flows back into a GD value.
 */
const GD51 = GD.clone({ precision: 51 });

const ONE = new GD(1);

/**
 * The price step at `raw` (§5.4): the tick, or, on a venue that limits significant figures
 * (Hyperliquid: 5), the value of the last allowed digit, never finer than the tick and never
 * coarser than 1. With tick 0.000001 and 5 figures: 1234.5 -> 0.1; 0.001234 -> 0.000001.
 */
export function priceStep(raw: Decimal, tick: Decimal, maxSigFigs: number | null): Decimal {
  if (maxSigFigs === null) return tick;
  // raw.e is the power of ten of the first digit: 1234.5 -> 3, 0.0012 -> -3.
  const k = raw.e - (maxSigFigs - 1);
  const sigStep = new GD(`1e${k}`); // built from a string: exact
  return GD.max(tick, GD.min(sigStep, ONE));
}

/**
 * Round a positive price to a whole number of steps: "down" for a bid, "up" for an ask,
 * "nearest" (a half step rounds up) for a price picked on the chart.
 */
export function roundPrice(
  raw: Decimal,
  tick: Decimal,
  maxSigFigs: number | null,
  mode: PriceRounding,
): Decimal {
  if (!raw.gt(0)) throw new RangeError(`A price to round must be above 0, got ${canon(raw)}`);
  const step = priceStep(raw, tick, maxSigFigs);
  let steps = raw.dividedToIntegerBy(step); // q: whole steps, exact
  const rest = raw.minus(steps.times(step)); // r: what is left over, exact
  if (mode === "up") {
    if (!rest.isZero()) steps = steps.plus(1);
  } else if (mode === "nearest") {
    if (new GD51(rest).plus(rest).gte(step)) steps = steps.plus(1);
  }
  return steps.times(step);
}

/** roundPrice with the market's own tick and significant-figure limit. */
export function roundMarketPrice(
  raw: Decimal,
  meta: MarketMetaInput,
  mode: PriceRounding,
): Decimal {
  return roundPrice(raw, dec(meta.tick_size), meta.max_price_sig_figs, mode);
}

/**
 * A range `pct` percent below and above `ref`: the bottom rounds down and the top rounds up to
 * the market's price step, so the range always contains the band the preset promises.
 */
export function rangePreset(
  ref: DecimalString,
  pct: 2 | 5 | 10 | 20,
  meta: MarketMetaInput,
): GridRange {
  const r = dec(ref);
  const f = D(pct).div(100);
  const below = r.times(ONE.minus(f));
  const above = r.times(ONE.plus(f));
  return {
    min_price: canon(roundMarketPrice(snap(below), meta, "down")),
    max_price: canon(roundMarketPrice(snap(above), meta, "up")),
  };
}

/** How far `price` is from `ref`, in percent with one decimal: "+6.8", "-5.6", "0". */
export function pctFrom(price: DecimalString, ref: DecimalString): string {
  const ratio = dec(price).div(dec(ref));
  const change = ratio.minus(1);
  const pct = change.times(100);
  const text = canon(q(pct, 1, HALF_EVEN));
  return q(pct, 1, HALF_EVEN).gt(0) ? `+${text}` : text;
}

/**
 * The market price nearest to a price read off the chart (a JS number from a pixel position),
 * or null when there is none. This is the only place a JS number becomes a price: it is first
 * written with 15 significant digits (all a double holds reliably), then rounded to the step.
 */
export function priceFromChart(chartPrice: number, meta: MarketMetaInput): DecimalString | null {
  if (!Number.isFinite(chartPrice) || chartPrice <= 0) return null;
  const price = roundMarketPrice(new GD(chartPrice.toPrecision(15)), meta, "nearest");
  // Less than half a step above zero rounds to 0, which is not a price.
  return price.isZero() ? null : canon(price);
}
