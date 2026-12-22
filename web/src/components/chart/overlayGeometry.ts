// Where the grid editor's range overlay draws its band, lines and rung bars, in pixels, and the
// fixed pixel-to-price conversion a drag uses (freezePriceScale).
//
// Pure, so it is easy to test: the caller passes `priceToY` (the chart's own price-to-pixel
// conversion, `candleSeries.priceToCoordinate`). Prices are turned into JavaScript numbers here
// ONLY to find pixels on the chart (Phase 3 contract rule 4: Number is allowed for pixel
// geometry). Nothing computed here is ever sent back as a price; the editor's real prices come
// from the grid maths (src/lib/grid) as decimal strings.

/** A rung bar's colour: resting (blue), waiting (green/grey) or holding (amber, Phase 4). */
export type OverlayRungStatus = "resting" | "waiting" | "holding";

/** One rung as the overlay draws it. */
export interface OverlayRung {
  /** The rung's bid price (a canonical decimal string from the preview). */
  price: string;
  /** The rung's order value in USD (decimal string); sets the bar's length. */
  notionalUsd: string;
  /**
   * Blue (resting: on the book now), green/grey (waiting for price to come) or, for a running
   * grid only (Phase 4), amber (holding: inventory the grid bought and has not sold yet).
   */
  status: OverlayRungStatus;
  /** The rung has an issue (below a venue minimum, or colliding with its neighbour). */
  flagged: boolean;
}

export interface OverlayGeometry {
  /** The shaded band between the two range lines (top < bottom in pixels). */
  band: { top: number; bottom: number } | null;
  minLine: { y: number } | null;
  maxLine: { y: number } | null;
  /** The current-price line. */
  midLine: { y: number } | null;
  /** One bar per rung that can be placed: `y` is the bar's top edge, `height` its thickness. */
  bars: {
    y: number;
    height: number;
    width: number;
    status: OverlayRungStatus;
    flagged: boolean;
  }[];
}

/** A bar is never thinner than this, so a dense ladder still shows every rung. */
export const MIN_BAR_PX = 1;
/** Nor thicker than this, so a sparse ladder still reads as a ladder, not a block. */
export const MAX_BAR_PX = 6;
/**
 * A flagged rung's bar is at least this long. A rung below the venue's minimum is often sized 0
 * (so its bar would be 0 px wide), and those are exactly the rungs the red outline must point at.
 */
export const MIN_FLAGGED_BAR_PX = 8;

/** A decimal string as a chart number (pixels only); null when it is not a usable price. */
function chartNumber(value: string | null): number | null {
  if (value === null || value.trim() === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** The pixel row of a price, or null when the chart cannot place it. */
function yOf(price: string | null, priceToY: (price: number) => number | null): number | null {
  const n = chartNumber(price);
  if (n === null) return null;
  const y = priceToY(n);
  return y === null || !Number.isFinite(y) ? null : y;
}

/**
 * Compute the overlay's shapes.
 *
 * - `priceToY` returns null for a price the chart cannot place (no data yet, or the caller treats
 *   it as off-screen); such an item is left out. Coordinates outside the pane are kept: the
 *   overlay's SVG clips them at the pane's edge, so a band that runs off the top still shades the
 *   visible part.
 * - A bar starts at the pane's left edge and is `notional / largest notional × maxBarFraction ×
 *   paneWidth` wide; a flagged bar is at least MIN_FLAGGED_BAR_PX wide, so its red outline shows
 *   even when the rung holds nothing. Its thickness is the pixel distance to the nearest
 *   neighbouring rung minus 1 px (so neighbouring bars never touch), kept between MIN_BAR_PX and
 *   MAX_BAR_PX, and it is centred on the rung's price.
 */
export function overlayGeometry(
  input: {
    rangeMin: string | null;
    rangeMax: string | null;
    refPrice: string | null;
    rungs: readonly OverlayRung[];
    paneWidth: number;
    maxBarFraction: number;
  },
  priceToY: (price: number) => number | null,
): OverlayGeometry {
  const minY = yOf(input.rangeMin, priceToY);
  const maxY = yOf(input.rangeMax, priceToY);
  const midY = yOf(input.refPrice, priceToY);

  const band =
    minY !== null && maxY !== null
      ? { top: Math.min(minY, maxY), bottom: Math.max(minY, maxY) }
      : null;

  // Every rung's row first (null = cannot be placed), so each bar can look at its neighbours.
  const ys = input.rungs.map((r) => yOf(r.price, priceToY));
  const notionals = input.rungs.map((r) => chartNumber(r.notionalUsd) ?? 0);
  const largest = notionals.reduce((a, b) => Math.max(a, b), 0);
  const fullWidth = Math.max(0, input.paneWidth) * input.maxBarFraction;

  const bars: OverlayGeometry["bars"] = [];
  input.rungs.forEach((rung, i) => {
    const y = ys[i];
    if (y === null || y === undefined) return; // off-screen: left out
    // The nearest placed neighbour above or below (rungs are in price order, lowest first).
    let gap = Infinity;
    for (const j of [i - 1, i + 1]) {
      const other = ys[j];
      if (other !== null && other !== undefined) gap = Math.min(gap, Math.abs(other - y));
    }
    const height = Math.min(MAX_BAR_PX, Math.max(MIN_BAR_PX, gap - 1));
    const capitalWidth = largest > 0 ? (notionals[i]! / largest) * fullWidth : 0;
    const width = rung.flagged
      ? Math.max(capitalWidth, Math.min(MIN_FLAGGED_BAR_PX, fullWidth))
      : capitalWidth;
    bars.push({ y: y - height / 2, height, width, status: rung.status, flagged: rung.flagged });
  });

  return {
    band,
    minLine: minY === null ? null : { y: minY },
    maxLine: maxY === null ? null : { y: maxY },
    midLine: midY === null ? null : { y: midY },
    bars,
  };
}

/** A frozen scale samples the chart's conversion every this many pixels. */
export const FROZEN_SCALE_STEP_PX = 4;
/** ... from this many pane heights above the pane to this many below it. */
export const FROZEN_SCALE_REACH = 2;

/**
 * The chart's pixel-to-price conversion as it is NOW, kept fixed for the length of one drag.
 *
 * WHY: the chart rescales whenever the range changes (the overlay keeps the whole range in view),
 * and later in a drag the same pixel row would then mean another price. Converting pointer rows
 * with the live scale feeds that back into the drag: the line runs ahead of the pointer and a
 * "move" changes the range's width. So a drag reads the chart's own `coordinateToPrice` once, at
 * every FROZEN_SCALE_STEP_PX rows from FROZEN_SCALE_REACH pane heights above the pane to as many
 * below it, and converts every later pointer row from that table: a straight line between the
 * two nearest sampled rows, and the end segment extended beyond them. Sampling the chart itself
 * (not two rows and a formula) keeps this right on a logarithmic scale too; within a 4 px
 * segment a log scale differs from a straight line by a small fraction of a pixel.
 *
 * Returns null when the chart cannot convert yet (no data, or the pane has no height).
 */
export function freezePriceScale(
  coordinateToPrice: (y: number) => number | null,
  paneHeight: number,
): ((y: number) => number | null) | null {
  if (!Number.isFinite(paneHeight) || paneHeight <= 0) return null;
  const start = -FROZEN_SCALE_REACH * paneHeight;
  const span = (2 * FROZEN_SCALE_REACH + 1) * paneHeight;
  const count = Math.ceil(span / FROZEN_SCALE_STEP_PX) + 1;
  const prices: number[] = [];
  for (let i = 0; i < count; i++) {
    const price = coordinateToPrice(start + i * FROZEN_SCALE_STEP_PX);
    if (price === null || !Number.isFinite(price)) return null;
    prices.push(price);
  }
  return (y: number) => {
    if (!Number.isFinite(y)) return null;
    const position = (y - start) / FROZEN_SCALE_STEP_PX;
    // The segment the row falls in; rows beyond either end use the end segment.
    const i = Math.min(Math.max(Math.floor(position), 0), count - 2);
    const lo = prices[i]!;
    const hi = prices[i + 1]!;
    return lo + (position - i) * (hi - lo);
  };
}

function sameY(a: { y: number } | null, b: { y: number } | null): boolean {
  return a === null || b === null ? a === b : a.y === b.y;
}

/**
 * True when two geometries would draw the same picture. The overlay recomputes its geometry every
 * animation frame (the chart's price scale has no change event) and re-renders only when this is
 * false, so it must be cheap: plain field comparisons, no allocation.
 */
export function sameGeometry(a: OverlayGeometry, b: OverlayGeometry): boolean {
  if (a.band === null || b.band === null) {
    if (a.band !== b.band) return false;
  } else if (a.band.top !== b.band.top || a.band.bottom !== b.band.bottom) {
    return false;
  }
  if (!sameY(a.minLine, b.minLine) || !sameY(a.maxLine, b.maxLine)) return false;
  if (!sameY(a.midLine, b.midLine) || a.bars.length !== b.bars.length) return false;
  for (let i = 0; i < a.bars.length; i++) {
    const x = a.bars[i]!;
    const y = b.bars[i]!;
    if (
      x.y !== y.y ||
      x.height !== y.height ||
      x.width !== y.width ||
      x.status !== y.status ||
      x.flagged !== y.flagged
    ) {
      return false;
    }
  }
  return true;
}
