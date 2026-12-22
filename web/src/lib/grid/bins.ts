// Bin ladders, like Meteora DLMM bins (Phase 3 contract §7.2 "Bin" and §7.13).
//
// A bin grid is a set of discrete price bins. Bin k sits at A × (1 + step/10000)^k, where A is
// the anchor price (bin 0). Shifting, adding or removing bins only changes the integer bin
// numbers lo and hi; every bin keeps its price, so a shifted ladder lines up with the old one.

import type Decimal from "decimal.js";

import type { DecimalString } from "../../api/types";
import { D, HALF_EVEN, canon, dec, q, snap } from "./decimal";
import { GRID_LIMITS } from "./defaults";
import type { GridBins } from "./types";

const ONE = dec("1");

/** ln(1 + step/10000), computed exactly as §7.2 writes it. */
function lnStep(bins: GridBins): Decimal {
  const f = D(bins.bin_step_bps).div(10000);
  const r = ONE.plus(f);
  return r.ln();
}

function binPriceDecimal(anchor: Decimal, lnr: Decimal, k: number): Decimal {
  const e = D(k).times(lnr);
  const x = e.exp();
  const y = anchor.times(x);
  return snap(y);
}

/** The price of bin k (the raw ladder price of §7.2, before any tick rounding). */
export function binPrice(bins: GridBins, k: number): DecimalString {
  return canon(binPriceDecimal(dec(bins.anchor_price), lnStep(bins), k));
}

/**
 * The bin whose price is nearest to `price`. First the bin number from logarithms (rounded
 * half-even), then a check of the neighbours, because the logarithm is only nearly exact and a
 * bin's price is snapped to 30 digits.
 */
export function nearestBin(price: DecimalString, bins: GridBins): number {
  const target = dec(price);
  const anchor = dec(bins.anchor_price);
  const lnr = lnStep(bins);
  const estimate = target.div(anchor).ln().div(lnr);
  // A whole number from rounding, so parseInt reads it exactly (it never goes through a float).
  let k = parseInt(canon(q(estimate, 0, HALF_EVEN)), 10);
  const distance = (bin: number): Decimal => binPriceDecimal(anchor, lnr, bin).minus(target).abs();
  let best = distance(k);
  for (const direction of [1, -1]) {
    for (;;) {
      const next = distance(k + direction);
      if (!next.lt(best)) break;
      k += direction;
      best = next;
    }
  }
  return k;
}

/** True when lo and hi make a valid bin ladder (§6.2: 2 to 500 bins, indexes within bounds). */
function validBins(lo: number, hi: number): boolean {
  const { binIndex, bins } = GRID_LIMITS;
  const count = hi - lo + 1;
  return (
    Number.isInteger(lo) &&
    Number.isInteger(hi) &&
    lo >= binIndex.min &&
    hi <= binIndex.max &&
    count >= bins.min &&
    count <= bins.max
  );
}

/** The same bins with new edges, or the input unchanged when the edges would break §6.2. */
function withEdges(bins: GridBins, lo: number, hi: number): GridBins {
  return validBins(lo, hi) ? { ...bins, lo, hi } : bins;
}

/** Bins covering the range from `min` to `max`, keeping the anchor and the step. */
export function binsFromRange(min: DecimalString, max: DecimalString, bins: GridBins): GridBins {
  return withEdges(bins, nearestBin(min, bins), nearestBin(max, bins));
}

/** Move every bin up (n > 0) or down (n < 0) by n bins. */
export function shiftBins(bins: GridBins, n: number): GridBins {
  return withEdges(bins, bins.lo + n, bins.hi + n);
}

/** One more bin at the top or the bottom edge. */
export function addEdgeBin(bins: GridBins, edge: "top" | "bottom"): GridBins {
  return edge === "top"
    ? withEdges(bins, bins.lo, bins.hi + 1)
    : withEdges(bins, bins.lo - 1, bins.hi);
}

/** One bin fewer at the top or the bottom edge; refused (unchanged) at 2 bins. */
export function removeEdgeBin(bins: GridBins, edge: "top" | "bottom"): GridBins {
  return edge === "top"
    ? withEdges(bins, bins.lo, bins.hi - 1)
    : withEdges(bins, bins.lo + 1, bins.hi);
}
