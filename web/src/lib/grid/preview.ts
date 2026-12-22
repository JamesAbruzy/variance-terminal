// The grid maths (Phase 3 contract §7): rung prices, take-profits, capital per rung, sizes,
// issues, the resting rule and the preview stats.
//
// The engine (engine/app/grid/maths.py) is authoritative; this file mirrors it so the editor
// can preview every change instantly. The two were written separately from the same text, and
// shared golden vectors prove they agree to the last digit. So the formulas below follow the
// contract LINE BY LINE: each written operation is one GD call (one rounding to 50 digits,
// half-even), with the operands in the written order. Do not "simplify" a formula here, even
// into something mathematically equal: the last digit would change and the vectors would fail.

import type Decimal from "decimal.js";

import type { DecimalString } from "../../api/types";
import { venueName } from "../venues";
import {
  CEILING,
  D,
  DOWN,
  FLOOR,
  GD,
  HALF_EVEN,
  canon,
  dec,
  fixed2,
  fixed2Down,
  q,
  snap,
  stepDecimals,
} from "./decimal";
import { BOOK_DEPTH_MAX, ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS, MAX_RUNGS } from "./defaults";
import { advancedSetCount } from "./draft";
import { priceStep, roundPrice } from "./prices";
import type {
  BookSnapshot,
  GridConfig,
  Issue,
  IssueCode,
  IssueSeverity,
  Ladder,
  MarketContext,
  MarketMetaInput,
  PreviewResult,
  PreviewStats,
  RungPreview,
  TickerPrices,
} from "./types";

const ZERO = new GD(0);
const ONE = new GD(1);
const TWO = new GD(2);
const BPS = 10000;
/** Above this, the exit slippage is worth a warning: what the engine budgets for (D-084). */
const ASSUMED_SLIPPAGE = new GD(ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS);
/**
 * The bounds the engine puts on any maker fee (MarketMeta's MIN_MAKER_FEE and MAX_FEE): a rebate of
 * at most 0.1 %, a fee of at most 0.5 %. A value outside is a unit mistake (bps or percent where a
 * fraction belongs), so it is refused, never used.
 */
const MIN_MAKER_FEE = new GD("-0.001");
const MAX_FEE = new GD("0.005");
const SIGNED_PLAIN_DECIMAL = /^-?\d+(\.\d+)?$/;

/** The account's maker fee as a GD, or null when unknown; throws for anything else (like the engine). */
function checkMakerFee(fee: DecimalString | null): Decimal | null {
  if (fee === null) return null;
  if (typeof fee !== "string" || !SIGNED_PLAIN_DECIMAL.test(fee)) {
    throw new Error(`maker_fee must be a decimal string or null, got ${String(fee)}.`);
  }
  const value = dec(fee);
  if (value.lt(MIN_MAKER_FEE) || value.gt(MAX_FEE)) {
    throw new Error(
      `maker_fee must be a fraction from -0.001 to 0.005 (0.0002 = 2 bps), or null; got ${fee}.`,
    );
  }
  return value;
}

// ---------------------------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------------------------

/** Σ: start at 0 and add left to right, in index order (§5.3). */
function sum(values: readonly Decimal[]): Decimal {
  let total = ZERO;
  for (const v of values) total = total.plus(v);
  return total;
}

/** The smallest / largest value; the first one wins a tie (like Python's min and max). */
function smallest(values: readonly Decimal[]): Decimal {
  let best = values[0] as Decimal;
  for (const v of values) if (v.lt(best)) best = v;
  return best;
}
function largest(values: readonly Decimal[]): Decimal {
  let best = values[0] as Decimal;
  for (const v of values) if (v.gt(best)) best = v;
  return best;
}

/** A wide clone, used only to prove that a product below really was exact. */
const GD_WIDE = GD.clone({ precision: 200 });

/**
 * a × b where the contract says the result is exact (sizes and notionals, §7.5). The engine traps
 * Inexact there; here a product with more digits than 50 can hold fails loudly the same way,
 * instead of being rounded without anyone noticing.
 */
function exactTimes(a: Decimal, b: Decimal): Decimal {
  const product = a.times(b);
  // Fewer than 50 digits in total can never round, so the wide check runs only near the limit.
  if (a.sd() + b.sd() > 50 && !new GD_WIDE(a).times(b).eq(product)) {
    throw new Error(`Internal error: ${canon(a)} × ${canon(b)} cannot be computed exactly.`);
  }
  return product;
}

function issue(
  code: IssueCode,
  severity: IssueSeverity,
  field: string,
  rung: number | null,
  message: string,
): Issue {
  return { code, severity, field, rung, message };
}

/** The smaller of two order caps, ignoring nulls; null when both are null (§7.8's `cap`). */
function restCapOf(maxOpenOrders: number | null, venueOrderCap: number | null): number | null {
  if (maxOpenOrders === null) return venueOrderCap;
  if (venueOrderCap === null) return maxOpenOrders;
  return Math.min(maxOpenOrders, venueOrderCap);
}

// ---------------------------------------------------------------------------------------------
// §7.2 The raw ladder
// ---------------------------------------------------------------------------------------------

type StopCode = "too_many_rungs" | "too_few_rungs" | "bins_too_far" | "range_too_wide";

export interface RawLadder {
  /** The raw (unrounded) rung prices, lowest first. Empty when the ladder stopped. */
  raw: Decimal[];
  /** The capital positions x_i, each in [0, 1]. */
  positions: Decimal[];
  /** The range bounds R_lo and R_hi; null when the ladder stopped. */
  rangeLo: Decimal | null;
  rangeHi: Decimal | null;
  /** The nominal gap G in bps (also when a manual ladder stopped: it is the spacing itself). */
  gap: Decimal | null;
  /** How many raw prices there were: N, or the count when a manual ladder stopped. */
  count: number;
  stop: StopCode | null;
}

function stoppedRaw(stop: StopCode, count: number, gap: Decimal | null): RawLadder {
  return { raw: [], positions: [], rangeLo: null, rangeHi: null, gap, count, stop };
}

/** x_i = D(i) ÷ D(N−1): evenly spread positions for manual and bin ladders. */
function evenPositions(n: number): Decimal[] {
  const out: Decimal[] = [];
  for (let i = 0; i < n; i++) out.push(D(i).div(D(n - 1)));
  return out;
}

/** Static and dynamic grids with auto spacing: N rungs, warped by the placement slider. */
function autoLadder(lo: Decimal, hi: Decimal, n: number, p: number): RawLadder {
  const ratio = hi.div(lo); // q = hi ÷ lo
  const L = ratio.ln();
  // K = (D(-2) × D(p)) ÷ (D(125) + D(p)): 0 for even, 8 for packed low, −8/9 for packed high.
  const top = D(-2).times(D(p));
  const bottom = D(125).plus(D(p));
  const K = top.div(bottom);
  const raw: Decimal[] = [];
  const positions: Decimal[] = [];
  for (let i = 0; i < n; i++) {
    const t = D(i).div(D(n - 1));
    const om = ONE.minus(t);
    let den = K.times(om);
    den = den.plus(ONE);
    const u = t.div(den); // the warped position: 0 for the first rung, 1 for the last
    if (i === 0) {
      raw.push(lo);
    } else if (i === n - 1) {
      raw.push(hi);
    } else {
      const e = L.times(u);
      const x = e.exp();
      const y = lo.times(x);
      raw.push(snap(y));
    }
    positions.push(u);
  }
  const z = L.div(D(n - 1));
  const r = z.exp();
  const r1 = r.minus(ONE);
  const gap = r1.times(BPS);
  return { raw, positions, rangeLo: lo, rangeHi: hi, gap, count: n, stop: null };
}

/** Static and dynamic grids with manual spacing: a rung every g bps from the bottom up. */
function manualLadder(lo: Decimal, hi: Decimal, g: Decimal): RawLadder {
  const f = g.div(BPS);
  const r = ONE.plus(f);
  const raw: Decimal[] = [lo];
  let y = lo;
  for (;;) {
    // The chain keeps its 50 digits; SNAP is applied to each price, never fed back into y.
    y = y.times(r);
    const s = snap(y);
    if (s.gt(hi)) break;
    raw.push(s);
    if (raw.length > MAX_RUNGS) return stoppedRaw("too_many_rungs", raw.length, g);
  }
  const n = raw.length;
  if (n < 2) return stoppedRaw("too_few_rungs", n, g);
  return {
    raw,
    positions: evenPositions(n),
    rangeLo: lo,
    rangeHi: hi,
    gap: g,
    count: n,
    stop: null,
  };
}

/** Bin grids: bin k sits at A × (1 + b/10000)^k, computed as A × exp(k × ln(1 + b/10000)). */
function binLadder(anchor: Decimal, stepBps: number, lo: number, hi: number): RawLadder {
  const f = D(stepBps).div(BPS);
  const r = ONE.plus(f);
  const lnr = r.ln();
  const raw: Decimal[] = [];
  for (let k = lo; k <= hi; k++) {
    const e = D(k).times(lnr);
    const x = e.exp();
    const y = anchor.times(x);
    raw.push(snap(y)); // bin 0 is exactly the anchor
  }
  const n = hi - lo + 1;
  const gap = D(stepBps);
  const first = raw[0] as Decimal;
  const last = raw[n - 1] as Decimal;
  const a20 = anchor.div(20);
  const A20 = anchor.times(20);
  if (first.lt(a20) || last.gt(A20)) return stoppedRaw("bins_too_far", n, gap);
  const w20 = first.times(20);
  if (last.gt(w20)) return stoppedRaw("range_too_wide", n, gap);
  return {
    raw,
    positions: evenPositions(n),
    rangeLo: first,
    rangeHi: last,
    gap,
    count: n,
    stop: null,
  };
}

/**
 * The nominal gap G of §7.2 in bps, without building the rungs (no exp per rung): the editing
 * helpers need it when switching to manual spacing or to a bin ladder. The operations are those
 * of §7.2, so the value is exactly the ladder's own G.
 */
export function nominalGap(config: GridConfig): Decimal {
  if (config.grid_type === "bin") {
    if (config.bins === null) throw new Error("A bin grid needs its bins.");
    return D(config.bins.bin_step_bps);
  }
  if (config.ladder.spacing === "manual") {
    if (config.ladder.spacing_bps === null) throw new Error("Manual spacing needs spacing_bps.");
    return dec(config.ladder.spacing_bps);
  }
  const range = config.range;
  const n = config.ladder.rungs;
  if (range === null || n === null) throw new Error("Auto spacing needs a range and rungs.");
  const ratio = dec(range.max_price).div(dec(range.min_price));
  const L = ratio.ln();
  const z = L.div(D(n - 1));
  const r = z.exp();
  const r1 = r.minus(ONE);
  return r1.times(BPS);
}

/** §7.2 for any grid type. Assumes a draft that passes validateDraft. */
export function rawLadder(config: GridConfig): RawLadder {
  if (config.grid_type === "bin") {
    const bins = config.bins;
    if (bins === null) throw new Error("A bin grid needs its bins.");
    return binLadder(dec(bins.anchor_price), bins.bin_step_bps, bins.lo, bins.hi);
  }
  const range = config.range;
  if (range === null) throw new Error("A static or dynamic grid needs its range.");
  const lo = dec(range.min_price);
  const hi = dec(range.max_price);
  if (config.ladder.spacing === "manual") {
    if (config.ladder.spacing_bps === null) throw new Error("Manual spacing needs spacing_bps.");
    return manualLadder(lo, hi, dec(config.ladder.spacing_bps));
  }
  if (config.ladder.rungs === null) throw new Error("Auto spacing needs a rung count.");
  return autoLadder(lo, hi, config.ladder.rungs, config.ladder.placement);
}

// ---------------------------------------------------------------------------------------------
// §7.3 – §7.6 The ladder (everything that does not depend on the book or the ticker)
// ---------------------------------------------------------------------------------------------

interface RungData {
  price: Decimal;
  tp: Decimal;
  budget: Decimal;
  size: Decimal;
  notional: Decimal;
  belowMinSize: boolean;
  belowMinNotional: boolean;
}

/** What buildLadder computes; previewFromLadder reads it. */
interface LadderState {
  config: GridConfig;
  meta: MarketMetaInput;
  tickDecimals: number;
  total: Decimal;
  issues: Issue[];
  stopped: boolean;
  restCap: number | null;
  advancedSetCount: number;
  rangeLo: Decimal | null;
  rangeHi: Decimal | null;
  gap: Decimal | null;
  rungs: RungData[];
  positions: Decimal[];
  weights: Decimal[];
  /**
   * One completed buy-then-sell, in bps of the buy price (exact, before display rounding): both
   * maker fees, and the take-profit left after them. null when the fee is unknown or the ladder
   * stopped.
   */
  roundTripFee: Decimal | null;
  netTakeProfit: Decimal | null;
}

// The Ladder handed out is an empty frozen object; its contents stay here, so nothing outside
// this file can read or change them (and a garbage-collected handle frees its state).
const LADDERS = new WeakMap<Ladder, LadderState>();

function toHandle(state: LadderState): Ladder {
  const handle = Object.freeze({}) as Ladder;
  LADDERS.set(handle, state);
  return handle;
}

function fromHandle(ladder: Ladder): LadderState {
  const state = LADDERS.get(ladder);
  if (state === undefined) throw new Error("Not a Ladder from buildLadder().");
  return state;
}

/** §7.4: the relative capital weight of each rung, from its position x in [0, 1]. */
function capitalWeights(config: GridConfig, positions: readonly Decimal[]): Decimal[] {
  const c = config.capital.concentration;
  const w = config.capital.weighting;
  const a = D(c).times(24).div(100).plus(ONE); // a = ((D(c) × 24) ÷ 100) + 1, from 1 to 25
  const W = D(w).times(8).div(1000); // W = (D(w) × 8) ÷ 1000, from −0.8 to 0.8
  return positions.map((x) => {
    const v = TWO.times(x).minus(ONE); // −1 at the bottom of the ladder, +1 at the top
    const d = v.abs(); // 0 in the middle, 1 at the edges
    let s: Decimal;
    if (config.capital.shape === "curve") {
      const dd = d.times(d);
      const ad = a.times(dd);
      const den = ONE.plus(ad);
      s = ONE.div(den);
    } else if (config.capital.shape === "bid_ask") {
      const e = ONE.minus(d);
      const ee = e.times(e);
      const ae = a.times(ee);
      const den = ONE.plus(ae);
      s = ONE.div(den);
    } else {
      s = ONE; // spot: even capital
    }
    const Wv = W.times(v);
    const tilt = ONE.plus(Wv); // from 0.2 to 1.8
    return s.times(tilt);
  });
}

/**
 * §7.5: split total_usd into whole cents by weight (the largest remainders get the leftover
 * cents), then buy as many whole lots as each rung's budget pays for. A size is never rounded
 * from a quotient, so a rung never spends more than its budget.
 */
function sizeRungs(
  total: Decimal,
  prices: readonly Decimal[],
  weights: readonly Decimal[],
  meta: MarketMetaInput,
): Omit<RungData, "tp">[] {
  const n = prices.length;
  const lot = dec(meta.lot_size);
  const minSize = dec(meta.min_size);
  const minNotional = dec(meta.min_notional);
  const Tc = total.times(100); // whole cents: total_usd has at most 2 decimals, so this is exact
  const S = sum(weights);
  const floors: Decimal[] = [];
  const fracs: Decimal[] = [];
  for (const w of weights) {
    const m = Tc.times(w);
    const share = m.div(S);
    const fl = share.floor();
    floors.push(fl);
    fracs.push(share.minus(fl));
  }
  const R = Tc.minus(sum(floors));
  if (!R.isInteger() || R.lt(0) || R.gt(n)) {
    throw new Error(`Internal error: ${canon(R)} cents left over for ${n} rungs.`);
  }
  const leftover = parseInt(canon(R), 10); // a whole number from 0 to N
  // One extra cent to the rungs with the largest fractions; ties go to the lower index first.
  const order = fracs
    .map((_, i) => i)
    .sort((i, j) => (fracs[j] as Decimal).cmp(fracs[i] as Decimal) || i - j);
  const extra = new Set(order.slice(0, leftover));
  return prices.map((price, i) => {
    const cents = (floors[i] as Decimal).plus(extra.has(i) ? ONE : ZERO);
    const budget = cents.div(100); // exact
    const unit = exactTimes(price, lot); // the cost of one lot
    const lots = budget.dividedToIntegerBy(unit); // whole lots, exact
    const size = exactTimes(lots, lot);
    const notional = exactTimes(size, price); // never more than the budget
    const belowMinSize = size.isZero() || size.lt(minSize);
    const belowMinNotional = notional.lt(minNotional);
    return { price, budget, size, notional, belowMinSize, belowMinNotional };
  });
}

/**
 * The expensive half of a preview: every exp and ln. It depends only on the config, the market's
 * metadata, the venue's order cap and the account's maker fee (a fraction, or null when unknown),
 * so the editor builds it once per edit and re-runs the cheap previewFromLadder on every book and
 * ticker update. Assumes validateDraft(config) is empty.
 */
export function buildLadder(
  config: GridConfig,
  meta: MarketMetaInput,
  venueOrderCap: number | null,
  makerFee: DecimalString | null,
): Ladder {
  const fee = checkMakerFee(makerFee);
  const tick = dec(meta.tick_size);
  const state: LadderState = {
    config,
    meta,
    tickDecimals: stepDecimals(tick),
    total: dec(config.total_usd),
    issues: [],
    stopped: true,
    restCap: restCapOf(config.risk.max_open_orders, venueOrderCap),
    advancedSetCount: advancedSetCount(config),
    rangeLo: null,
    rangeHi: null,
    gap: null,
    rungs: [],
    positions: [],
    weights: [],
    roundTripFee: null,
    netTakeProfit: null,
  };
  const issues = state.issues;
  const symbol = config.symbol;
  const venue = venueName(config.venue);
  const isBin = config.grid_type === "bin";

  // 1. The config must be for the market whose data we have.
  if (
    config.venue !== meta.venue ||
    config.symbol !== meta.symbol ||
    config.market_type !== meta.market_type
  ) {
    issues.push(
      issue(
        "market_mismatch",
        "error",
        "symbol",
        null,
        `This grid is for ${symbol} on ${venue}, but the market data is for ${meta.symbol} on ${venueName(meta.venue)}.`,
      ),
    );
    return toHandle(state);
  }

  // 2–3. Leverage against the market's published maximum (perps only).
  if (config.market_type === "perp") {
    if (meta.max_leverage !== null) {
      const max = dec(meta.max_leverage).floor();
      if (D(config.leverage).gt(max)) {
        issues.push(
          issue(
            "leverage_too_high",
            "error",
            "leverage",
            null,
            `${venue} allows at most ${canon(max)}x on ${symbol}.`,
          ),
        );
      }
    } else {
      issues.push(
        issue(
          "leverage_unchecked",
          "warning",
          "leverage",
          null,
          `${venue} does not publish the maximum leverage for ${symbol}; it is checked when trading starts.`,
        ),
      );
    }
  }

  // 4–7. The raw ladder; it can stop.
  const raw = rawLadder(config);
  if (raw.stop !== null) {
    const g = config.ladder.spacing_bps === null ? "" : canon(dec(config.ladder.spacing_bps));
    switch (raw.stop) {
      case "too_many_rungs":
        issues.push(
          issue(
            "too_many_rungs",
            "error",
            "ladder.spacing_bps",
            null,
            `More than 500 rungs fit between the minimum and maximum price at ${g} bps: raise the spacing or narrow the range.`,
          ),
        );
        break;
      case "too_few_rungs":
        issues.push(
          issue(
            "too_few_rungs",
            "error",
            "ladder.spacing_bps",
            null,
            `Only one rung fits between the minimum and maximum price at ${g} bps: widen the range or lower the spacing.`,
          ),
        );
        break;
      case "bins_too_far": {
        const anchor = canon(dec((config.bins as NonNullable<GridConfig["bins"]>).anchor_price));
        issues.push(
          issue(
            "bins_too_far",
            "error",
            "bins",
            null,
            `Every bin must stay within 20 times the anchor price ${anchor}: shift the bins back or re-anchor the ladder.`,
          ),
        );
        break;
      }
      case "range_too_wide":
        issues.push(
          issue(
            "range_too_wide",
            "error",
            "bins",
            null,
            "The bins span more than 20 times their lowest price: remove bins or use a smaller bin step.",
          ),
        );
        break;
    }
    return toHandle(state);
  }

  // §7.3: rung prices round DOWN (bids); take-profits round UP (asks) from the ROUNDED price.
  const sigFigs = meta.max_price_sig_figs;
  const prices = raw.raw.map((r) => roundPrice(r, tick, sigFigs, "down"));
  const raw0 = raw.raw[0] as Decimal;
  if ((prices[0] as Decimal).isZero()) {
    // 8. The lowest rung is below one price step: it would be a price of 0.
    issues.push(
      issue(
        "price_below_tick",
        "error",
        isBin ? "bins" : "range.min_price",
        null,
        `The lowest rung, ${canon(raw0)}, is below one price step (${canon(priceStep(raw0, tick, sigFigs))}) of ${symbol}: raise the minimum price.`,
      ),
    );
    return toHandle(state);
  }
  const f = dec(config.take_profit_bps).div(BPS);
  const tf = ONE.plus(f);
  const tps = prices.map((p) => roundPrice(snap(p.times(tf)), tick, sigFigs, "up"));

  // §7.4 and §7.5: capital per rung, then sizes.
  const weights = capitalWeights(config, raw.positions);
  const sized = sizeRungs(state.total, prices, weights, meta);
  const rungs: RungData[] = sized.map((r, i) => ({ ...r, tp: tps[i] as Decimal }));

  // 9a–9c, rung by rung.
  const minSize = canon(dec(meta.min_size));
  const minNotional = canon(dec(meta.min_notional));
  rungs.forEach((r, i) => {
    const n = i + 1;
    const price = canon(r.price);
    if (i >= 1 && r.price.lte((rungs[i - 1] as RungData).price)) {
      issues.push(
        issue(
          "rung_prices_collide",
          "error",
          isBin ? "bins" : "ladder",
          i,
          `Rungs ${i} and ${n} both round to ${price}: they are closer than one price step of ${symbol}.`,
        ),
      );
    }
    if (r.belowMinSize) {
      issues.push(
        issue(
          "rung_below_min_size",
          "error",
          "capital",
          i,
          `Rung ${n} at ${price} gets ${canon(r.size)} ${meta.base}, below the minimum order size of ${minSize} ${meta.base} on ${symbol}.`,
        ),
      );
    } else if (r.belowMinNotional) {
      issues.push(
        issue(
          "rung_below_min_notional",
          "error",
          "capital",
          i,
          // Rounded DOWN: a $9.9984 order must not print as "$10.00" next to a $10 minimum.
          `Rung ${n} at ${price} would be a $${fixed2Down(r.notional)} order, below the minimum order value of $${minNotional} on ${symbol}.`,
        ),
      );
    }
  });

  // 10. Max position below the total size.
  const maxPos = config.risk.max_position_usd;
  if (maxPos !== null && dec(maxPos).lt(state.total)) {
    const mp = fixed2(dec(maxPos));
    issues.push(
      issue(
        "max_position_below_total",
        "warning",
        "risk.max_position_usd",
        null,
        `Max position ($${mp}) is below the total size ($${fixed2(state.total)}): the grid stops buying once it holds $${mp}.`,
      ),
    );
  }

  // 11. The venue's own cap on open orders per market (Lighter's account tier).
  const maxOpen = config.risk.max_open_orders;
  if (venueOrderCap !== null && (maxOpen === null || maxOpen > venueOrderCap)) {
    issues.push(
      issue(
        "venue_order_cap",
        "warning",
        "risk.max_open_orders",
        null,
        `${venue} allows at most ${venueOrderCap} open orders per market on your account tier: at most ${venueOrderCap} rungs and take-profits can rest at once.`,
      ),
    );
  }

  // 12, 13. The take-profit must cover the maker fee on the buy AND on the sell. An error here
  // blocks Save; the Phase 4 runner must also refuse to arm such a grid with the fee at that time.
  const tpText = canon(dec(config.take_profit_bps));
  if (fee === null) {
    // Never read an unknown fee as zero (D-060): say what cannot be checked.
    issues.push(
      issue(
        "fees_unknown",
        "warning",
        "take_profit_bps",
        null,
        `${venue} does not publish your maker fee without API keys, so the preview cannot check that the ${tpText} bps take-profit covers it on both the buy and the sell: keep the take-profit above twice your maker fee.`,
      ),
    );
  } else {
    const fb = fee.times(BPS); // one side's fee, in bps of that side's price
    const fs = fb.times(tf); // the sell's fee in bps of the BUY price: the sell is tf × the buy
    const fees = fb.plus(fs);
    const net = dec(config.take_profit_bps).minus(fees);
    state.roundTripFee = fees;
    state.netTakeProfit = net;
    if (net.lte(ZERO)) {
      const feesText = canon(q(fees, 2, CEILING));
      issues.push(
        issue(
          "take_profit_below_fees",
          "error",
          "take_profit_bps",
          null,
          `A ${tpText} bps take-profit does not cover the maker fee on ${symbol}: ${canon(fb)} bps on the buy and again on the sell, about ${feesText} bps a cycle, so every completed cycle would lose money. Raise the take-profit above ${feesText} bps.`,
        ),
      );
    }
  }

  state.stopped = false;
  state.rangeLo = raw.rangeLo;
  state.rangeHi = raw.rangeHi;
  state.gap = raw.gap;
  state.rungs = rungs;
  state.positions = raw.positions;
  state.weights = weights;
  return toHandle(state);
}

// ---------------------------------------------------------------------------------------------
// §7.1 The reference price
// ---------------------------------------------------------------------------------------------

function referenceDecimal(book: BookSnapshot | null, ticker: TickerPrices | null): Decimal | null {
  const bid = book?.bids[0];
  const ask = book?.asks[0];
  if (bid !== undefined && ask !== undefined) {
    const s = dec(bid[0]).plus(dec(ask[0]));
    return s.div(2); // exact
  }
  if (ticker !== null) {
    const fromTicker = ticker.mid ?? ticker.last ?? ticker.mark;
    if (fromTicker !== null) return dec(fromTicker);
  }
  return null;
}

/** The reference price as a canonical string: the book's mid, else the ticker's mid, last, mark. */
export function referencePrice(
  book: BookSnapshot | null,
  ticker: TickerPrices | null,
): DecimalString | null {
  const ref = referenceDecimal(book, ticker);
  return ref === null ? null : canon(ref);
}

// ---------------------------------------------------------------------------------------------
// §7.7 – §7.11 The preview
// ---------------------------------------------------------------------------------------------

function stoppedResult(state: LadderState, ref: Decimal | null): PreviewResult {
  return {
    ref_price: ref === null ? null : canon(ref),
    in_range: null,
    ladder: {
      rungs: 0,
      range_min: null,
      range_max: null,
      gap_bps: null,
      gap_min_bps: null,
      gap_max_bps: null,
      rest_cap: state.restCap,
    },
    rungs: [],
    stats: {
      avg_cost_if_filled: null,
      avg_to_current_price: null,
      committed_now_usd: null,
      can_rest_now: 0,
      resting_now_usd: "0",
      waiting_usd: canon(state.total),
      per_rung_usd_min: null,
      per_rung_usd_max: null,
      per_rung_size_min: null,
      per_rung_size_max: null,
      position_if_filled: null,
      cost_if_filled_usd: null,
      unallocated_usd: null,
      avg_entry: null,
      exit_price: null,
      exit_slippage_bps: null,
      engine_assumed_slippage_bps: ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS,
      book_can_absorb_pct: null,
      book_fully_absorbs: null,
      book_levels: null,
      round_trip_fee_bps: null,
      net_take_profit_bps: null,
    },
    issues: [...state.issues],
    advanced_set_count: state.advancedSetCount,
    debug: { positions: [], weights: [] },
  };
}

/** §7.8: which of the rungs below the price could rest on the book right now. */
function restingRungs(
  state: LadderState,
  below: readonly number[],
  ref: Decimal,
  book: BookSnapshot | null,
): { resting: Set<number>; held: Decimal } {
  const risk = state.config.risk;
  const bestAsk = book?.asks[0];
  const ask = bestAsk === undefined ? ref : dec(bestAsk[0]);
  // A post-only bid must stay this far under the best ask, or the venue rejects it for crossing.
  const c = dec(risk.post_only_cushion_bps).div(BPS);
  const m = ONE.minus(c);
  const askCap = ask.times(m);
  // Only rungs within the activation band below the price rest; deeper ones wait.
  let bandFloor: Decimal | null = null;
  if (risk.activation_band_bps !== null) {
    const bb = dec(risk.activation_band_bps).div(BPS);
    const m2 = ONE.minus(bb);
    bandFloor = ref.times(m2);
  }
  const cap = state.restCap;
  const maxPos = risk.max_position_usd === null ? null : dec(risk.max_position_usd);
  const resting = new Set<number>();
  let held = ZERO;
  // Highest rung first: the rungs nearest the price matter most when a cap cuts the list short.
  for (let k = below.length - 1; k >= 0; k--) {
    const i = below[k] as number;
    const rung = state.rungs[i] as RungData;
    if (rung.belowMinSize || rung.belowMinNotional) continue;
    if (!rung.price.lt(askCap)) continue;
    if (bandFloor !== null && rung.price.lt(bandFloor)) continue;
    if (cap !== null && resting.size >= cap) break;
    if (maxPos !== null && held.plus(rung.notional).gt(maxPos)) break;
    resting.add(i);
    held = held.plus(rung.notional);
  }
  return { resting, held };
}

/**
 * When the bids do not take the whole position (fullyAbsorbs false), exitPrice and slippage cover
 * only the part they take: the exit price is then an UPPER bound for a full exit and the slippage a
 * LOWER bound (the rest would sell below every visible bid).
 */
interface ExitWalk {
  levels: number;
  fullyAbsorbs: boolean;
  absorbPct: string;
  exitPrice: string;
  slippage: Decimal | null;
}

/** §7.9's exit walk: sell the whole position-if-filled into the bids, best first. */
function exitWalk(
  book: BookSnapshot,
  position: Decimal,
  ref: Decimal | null,
  tickDecimals: number,
): ExitWalk {
  const levels = book.bids.slice(0, BOOK_DEPTH_MAX);
  let rem = position;
  let proceeds = ZERO;
  for (const [p, s] of levels) {
    if (rem.isZero()) break;
    const take = GD.min(rem, dec(s));
    const pv = take.times(dec(p));
    proceeds = proceeds.plus(pv);
    rem = rem.minus(take);
  }
  const absorbed = position.minus(rem);
  const fa = absorbed.div(position);
  const pct = fa.times(100);
  const vwap = proceeds.div(absorbed);
  let slippage: Decimal | null = null;
  if (ref !== null) {
    const diff = ref.minus(vwap);
    const fr = diff.div(ref);
    const sb = fr.times(BPS);
    slippage = q(sb, 2, CEILING);
  }
  return {
    levels: levels.length,
    fullyAbsorbs: rem.isZero(),
    absorbPct: canon(q(pct, 2, DOWN)),
    exitPrice: canon(q(vwap, tickDecimals, DOWN)),
    slippage,
  };
}

/**
 * The cheap half of a preview: places the ladder against the current book and ticker. No exp or
 * ln here, so it can run on every book update.
 */
export function previewFromLadder(
  ladder: Ladder,
  book: BookSnapshot | null,
  ticker: TickerPrices | null,
): PreviewResult {
  const state = fromHandle(ladder);
  const ref = referenceDecimal(book, ticker);
  if (state.stopped) return stoppedResult(state, ref);

  const { config, rungs, tickDecimals } = state;
  const rangeLo = state.rangeLo as Decimal;
  const rangeHi = state.rangeHi as Decimal;
  const gap = state.gap as Decimal;
  const T = state.total;
  const symbol = config.symbol;
  const isBin = config.grid_type === "bin";

  // §7.7: in range, and the rungs strictly below the price.
  const inRange = ref === null ? null : rangeLo.lte(ref) && ref.lte(rangeHi);
  const below: number[] = [];
  if (inRange === true && ref !== null) {
    rungs.forEach((r, i) => {
      if (r.price.lt(ref)) below.push(i);
    });
  }

  // §7.8: the resting rule.
  const { resting, held } =
    inRange === true && ref !== null
      ? restingRungs(state, below, ref, book)
      : { resting: new Set<number>(), held: ZERO };

  // §7.9: the stats.
  const sizes = rungs.map((r) => r.size);
  const notionals = rungs.map((r) => r.notional);
  const P = sum(sizes);
  const C = sum(notionals);
  const P_B = sum(below.map((i) => (rungs[i] as RungData).size));
  const C_B = sum(below.map((i) => (rungs[i] as RungData).notional));
  const gaps: Decimal[] = [];
  for (let j = 1; j < rungs.length; j++) {
    const qj = (rungs[j] as RungData).price.div((rungs[j - 1] as RungData).price);
    const q1 = qj.minus(ONE);
    gaps.push(q1.times(BPS));
  }
  const avgCost = P.isZero() ? null : canon(q(C.div(P), tickDecimals, HALF_EVEN));
  const heldUsd = q(held, 2, HALF_EVEN);
  const hasBids = book !== null && book.bids.length > 0;
  const walk = hasBids && !P.isZero() ? exitWalk(book, P, ref, tickDecimals) : null;

  const stats: PreviewStats = {
    avg_cost_if_filled: avgCost,
    avg_to_current_price:
      below.length === 0 || P_B.isZero() ? null : canon(q(C_B.div(P_B), tickDecimals, HALF_EVEN)),
    committed_now_usd: below.length === 0 ? null : canon(q(C_B, 2, HALF_EVEN)),
    can_rest_now: resting.size,
    resting_now_usd: canon(heldUsd),
    waiting_usd: canon(T.minus(heldUsd)),
    // Rounded DOWN, so a rung below a $10 minimum never shows as "$10" here.
    per_rung_usd_min: canon(q(smallest(notionals), 2, DOWN)),
    per_rung_usd_max: canon(q(largest(notionals), 2, HALF_EVEN)),
    per_rung_size_min: canon(smallest(sizes)),
    per_rung_size_max: canon(largest(sizes)),
    position_if_filled: canon(P),
    cost_if_filled_usd: canon(q(C, 2, HALF_EVEN)),
    unallocated_usd: canon(q(T.minus(C), 2, HALF_EVEN)),
    avg_entry: avgCost,
    exit_price: walk === null ? null : walk.exitPrice,
    exit_slippage_bps: walk === null || walk.slippage === null ? null : canon(walk.slippage),
    engine_assumed_slippage_bps: ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS,
    book_can_absorb_pct: walk === null ? null : walk.absorbPct,
    book_fully_absorbs: walk === null ? null : walk.fullyAbsorbs,
    book_levels: walk === null ? null : walk.levels,
    // Rounded against the operator: the fees up, what is left of the take-profit down.
    round_trip_fee_bps:
      state.roundTripFee === null ? null : canon(q(state.roundTripFee, 2, CEILING)),
    net_take_profit_bps:
      state.netTakeProfit === null ? null : canon(q(state.netTakeProfit, 2, FLOOR)),
  };

  // §7.10: the preview's own warnings follow the ladder's issues.
  const issues = [...state.issues];
  if (ref === null) {
    issues.push(
      issue(
        "no_price",
        "warning",
        "market",
        null,
        `There is no current price for ${symbol} yet, so the preview cannot place anything against the market.`,
      ),
    );
  }
  if (inRange === false && ref !== null) {
    issues.push(
      issue(
        "price_outside_range",
        "warning",
        isBin ? "bins" : "range",
        null,
        `Price (${canon(q(ref, tickDecimals, HALF_EVEN))}) is outside your range, so the grid will rest nothing until it comes back inside.`,
      ),
    );
  }
  if (!hasBids) {
    issues.push(
      issue(
        "no_book",
        "warning",
        "market",
        null,
        `There is no order book for ${symbol} yet, so exit slippage and book depth are not shown.`,
      ),
    );
  }
  if (walk !== null && !walk.fullyAbsorbs) {
    issues.push(
      issue(
        "book_too_thin",
        "warning",
        "market",
        null,
        // The exit price and slippage next to it cover only the absorbed part; a beginner must
        // not read them as the cost of a full exit.
        `The top ${walk.levels} bids absorb only ${walk.absorbPct}% of the full position: the exit price and slippage shown cover only that part, and the rest would sell below every visible bid, so a full exit costs more.`,
      ),
    );
  }
  if (walk !== null && walk.slippage !== null && walk.slippage.gt(ASSUMED_SLIPPAGE)) {
    issues.push(
      issue(
        "exit_slippage_high",
        "warning",
        "market",
        null,
        `Selling the full position into the current book would cost about ${canon(walk.slippage)} bps, more than the 30 bps the engine assumes.`,
      ),
    );
  }

  const rungPreviews: RungPreview[] = rungs.map((r, i) => ({
    index: i,
    price: canon(r.price),
    tp_price: canon(r.tp),
    budget_usd: canon(r.budget),
    size: canon(r.size),
    notional_usd: canon(r.notional),
    status: resting.has(i) ? "resting" : "waiting",
    below_min_size: r.belowMinSize,
    below_min_notional: r.belowMinNotional,
  }));

  return {
    ref_price: ref === null ? null : canon(ref),
    in_range: inRange,
    ladder: {
      rungs: rungs.length,
      range_min: canon(rangeLo),
      range_max: canon(rangeHi),
      gap_bps: canon(q(gap, 2, HALF_EVEN)),
      gap_min_bps: canon(q(smallest(gaps), 2, HALF_EVEN)),
      gap_max_bps: canon(q(largest(gaps), 2, HALF_EVEN)),
      rest_cap: state.restCap,
    },
    rungs: rungPreviews,
    stats,
    issues,
    advanced_set_count: state.advancedSetCount,
    debug: {
      positions: state.positions.map(canon),
      weights: state.weights.map(canon),
    },
  };
}

/** The whole preview in one call: previewFromLadder(buildLadder(...), book, ticker). */
export function previewGrid(config: GridConfig, market: MarketContext): PreviewResult {
  return previewFromLadder(
    buildLadder(config, market.meta, market.venue_order_cap, market.maker_fee),
    market.book,
    market.ticker,
  );
}

/** The issues that block Save (severity "error"). */
export function blockingIssues(result: PreviewResult): Issue[] {
  return result.issues.filter((i) => i.severity === "error");
}
