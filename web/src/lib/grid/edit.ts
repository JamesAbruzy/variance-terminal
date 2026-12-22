// Turning editor gestures into config values (Phase 3 contract §7.13).
//
// The rule for every helper here: the result is a config that passes §6.2, or, when the edit
// would break it (a range of 0, 600 bins, a spacing above 5000 bps), the input unchanged. The
// editor can therefore apply any gesture without first checking it.

import type Decimal from "decimal.js";

import { binPrice, nearestBin, shiftBins } from "./bins";
import { HALF_EVEN, canon, dec, q } from "./decimal";
import { DEFAULT_DYNAMIC, GRID_LIMITS } from "./defaults";
import { validateDraft } from "./draft";
import { nominalGap, rawLadder } from "./preview";
import { priceFromChart, priceStep, roundMarketPrice } from "./prices";
import type {
  GridBins,
  GridConfig,
  GridLadder,
  GridType,
  MarketMetaInput,
  RangeEdit,
  SpacingMode,
} from "./types";

/**
 * `next` if it adds no field error that `before` did not already have, else `before`.
 * Comparing with the input's own errors (instead of requiring none at all) lets a gesture on the
 * range work while, say, the total size field is still half typed.
 */
function accept(before: GridConfig, next: GridConfig): GridConfig {
  const known = new Set(validateDraft(before).map((e) => `${e.field}\n${e.message}`));
  const added = validateDraft(next).some((e) => !known.has(`${e.field}\n${e.message}`));
  return added ? before : next;
}

/** Run an edit; any value that cannot be read (an empty price, say) leaves the config as it is. */
function attempt(config: GridConfig, edit: () => GridConfig): GridConfig {
  try {
    return accept(config, edit());
  } catch {
    return config;
  }
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max);
}

/** A whole-number GD as a JS integer (via its digits, never through a float). */
function toInt(value: Decimal): number {
  return parseInt(canon(value), 10);
}

const AUTO_LADDER_FOR_BINS: GridLadder = {
  rungs: null,
  spacing: "auto",
  spacing_bps: null,
  placement: 0,
};

// ---------------------------------------------------------------------------------------------
// Chart gestures
// ---------------------------------------------------------------------------------------------

/** Move a price edge by one price step (ten with `big`), rounding onto the step in that direction. */
function stepPrice(price: string, direction: 1 | -1, big: boolean, meta: MarketMetaInput): string {
  const current = dec(price);
  const step = priceStep(current, dec(meta.tick_size), meta.max_price_sig_figs);
  const delta = step.times(big ? 10 : 1);
  const moved = direction === 1 ? current.plus(delta) : current.minus(delta);
  // Rounding toward the move keeps the result on the step grid (the step can change size at a
  // power of ten on Hyperliquid) and never moves the edge backwards.
  return canon(roundMarketPrice(moved, meta, direction === 1 ? "up" : "down"));
}

function editPriceRange(config: GridConfig, edit: RangeEdit, meta: MarketMetaInput): GridConfig {
  const range = config.range;
  if (range === null) return config;
  switch (edit.kind) {
    case "min": {
      const price = priceFromChart(edit.chartPrice, meta);
      return price === null ? config : { ...config, range: { ...range, min_price: price } };
    }
    case "max": {
      const price = priceFromChart(edit.chartPrice, meta);
      return price === null ? config : { ...config, range: { ...range, max_price: price } };
    }
    case "move": {
      const min = priceFromChart(edit.minChartPrice, meta);
      const max = priceFromChart(edit.maxChartPrice, meta);
      return min === null || max === null
        ? config
        : { ...config, range: { min_price: min, max_price: max } };
    }
    case "step": {
      const key = edit.edge === "min" ? "min_price" : "max_price";
      return {
        ...config,
        range: { ...range, [key]: stepPrice(range[key], edit.direction, edit.big, meta) },
      };
    }
  }
}

function editBins(config: GridConfig, edit: RangeEdit, meta: MarketMetaInput): GridConfig {
  const bins = config.bins;
  if (bins === null) return config;
  const maxBins = GRID_LIMITS.bins.max;
  const withBins = (next: GridBins): GridConfig => ({ ...config, bins: next });
  switch (edit.kind) {
    case "min": {
      const price = priceFromChart(edit.chartPrice, meta);
      if (price === null) return config;
      // Keep 2 to 500 bins: the bottom edge stops one bin under the top and 499 bins below it.
      const lo = clamp(nearestBin(price, bins), bins.hi - (maxBins - 1), bins.hi - 1);
      return withBins({ ...bins, lo });
    }
    case "max": {
      const price = priceFromChart(edit.chartPrice, meta);
      if (price === null) return config;
      const hi = clamp(nearestBin(price, bins), bins.lo + 1, bins.lo + (maxBins - 1));
      return withBins({ ...bins, hi });
    }
    case "move": {
      const min = priceFromChart(edit.minChartPrice, meta);
      const max = priceFromChart(edit.maxChartPrice, meta);
      if (min === null || max === null) return config;
      // The band moved by the middle's distance, counted in whole bins.
      const newMiddle = canon(dec(min).plus(dec(max)).div(2));
      const oldMiddle = canon(
        dec(binPrice(bins, bins.lo))
          .plus(dec(binPrice(bins, bins.hi)))
          .div(2),
      );
      return withBins(shiftBins(bins, nearestBin(newMiddle, bins) - nearestBin(oldMiddle, bins)));
    }
    case "step": {
      const n = edit.direction * (edit.big ? 10 : 1);
      return withBins(
        edit.edge === "min" ? { ...bins, lo: bins.lo + n } : { ...bins, hi: bins.hi + n },
      );
    }
  }
}

/** Apply a gesture on the chart's range overlay to the config. */
export function applyRangeEdit(
  config: GridConfig,
  edit: RangeEdit,
  meta: MarketMetaInput,
): GridConfig {
  return attempt(config, () =>
    config.grid_type === "bin" ? editBins(config, edit, meta) : editPriceRange(config, edit, meta),
  );
}

// ---------------------------------------------------------------------------------------------
// Switching the grid type and the spacing mode
// ---------------------------------------------------------------------------------------------

function toBins(config: GridConfig, meta: MarketMetaInput): GridConfig {
  const range = config.range;
  if (range === null) return config;
  // The anchor is the bottom of the range on the price step; the bin step is the current gap.
  const anchor = canon(roundMarketPrice(dec(range.min_price), meta, "down"));
  const step = clamp(toInt(q(nominalGap(config), 0, HALF_EVEN)), 1, 1000);
  const draft: GridBins = { anchor_price: anchor, bin_step_bps: step, lo: 0, hi: 1 };
  const hi = clamp(nearestBin(range.max_price, draft), 1, 499);
  return {
    ...config,
    grid_type: "bin",
    range: null,
    bins: { ...draft, hi },
    dynamic: null,
    ladder: { ...AUTO_LADDER_FOR_BINS },
  };
}

function fromBins(config: GridConfig, to: "static" | "dynamic", meta: MarketMetaInput): GridConfig {
  const raw = rawLadder(config);
  const first = raw.raw[0];
  const last = raw.raw[raw.raw.length - 1];
  if (raw.stop !== null || first === undefined || last === undefined) return config;
  // The range is the bin ladder's first and last rung prices (bids round down, §7.3).
  return {
    ...config,
    grid_type: to,
    range: {
      min_price: canon(roundMarketPrice(first, meta, "down")),
      max_price: canon(roundMarketPrice(last, meta, "down")),
    },
    bins: null,
    dynamic: to === "dynamic" ? { ...DEFAULT_DYNAMIC } : null,
    ladder: { rungs: raw.count, spacing: "auto", spacing_bps: null, placement: 0 },
  };
}

/** Switch between static, dynamic and bin, keeping the ladder as close as the new type allows. */
export function convertGridType(
  config: GridConfig,
  to: GridType,
  meta: MarketMetaInput,
): GridConfig {
  if (to === config.grid_type) return config;
  return attempt(config, () => {
    if (to === "bin") return toBins(config, meta);
    if (config.grid_type === "bin") return fromBins(config, to, meta);
    // static <-> dynamic: everything is kept; only the dynamic settings appear or go.
    return { ...config, grid_type: to, dynamic: to === "dynamic" ? { ...DEFAULT_DYNAMIC } : null };
  });
}

/**
 * Switch between auto spacing (a rung count) and manual spacing (a gap in bps). To manual, the
 * gap is the auto ladder's nominal gap; to auto, the rung count is the manual ladder's.
 */
export function switchSpacing(
  config: GridConfig,
  to: SpacingMode,
  meta: MarketMetaInput,
): GridConfig {
  void meta; // the spacing does not depend on the market; kept for a uniform helper signature
  if (to === config.ladder.spacing || config.grid_type === "bin") return config;
  return attempt(config, () => {
    if (to === "manual") {
      const spacing = canon(q(nominalGap(config), 2, HALF_EVEN));
      return {
        ...config,
        ladder: { rungs: null, spacing: "manual", spacing_bps: spacing, placement: 0 },
      };
    }
    const { min, max } = GRID_LIMITS.rungs;
    const rungs = clamp(rawLadder(config).count, min, max);
    return { ...config, ladder: { rungs, spacing: "auto", spacing_bps: null, placement: 0 } };
  });
}
