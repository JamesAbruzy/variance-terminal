import { describe, expect, it } from "vitest";
import {
  FROZEN_SCALE_REACH,
  FROZEN_SCALE_STEP_PX,
  MAX_BAR_PX,
  MIN_BAR_PX,
  MIN_FLAGGED_BAR_PX,
  freezePriceScale,
  overlayGeometry,
  sameGeometry,
  type OverlayRung,
} from "./overlayGeometry";

/** A straight price scale: 120 at y = 0 down to 100 at y = 400 (20 px per 1.00 of price). */
const linear = (price: number) => ((120 - price) / 20) * 400;

const rung = (
  price: string,
  notionalUsd: string,
  extra: Partial<OverlayRung> = {},
): OverlayRung => ({
  price,
  notionalUsd,
  status: "waiting",
  flagged: false,
  ...extra,
});

const base = {
  rangeMin: "104",
  rangeMax: "116",
  refPrice: "110",
  rungs: [] as OverlayRung[],
  paneWidth: 800,
  maxBarFraction: 0.45,
};

describe("overlayGeometry", () => {
  it("places the band, the two range lines and the mid line in pixels", () => {
    const g = overlayGeometry(base, linear);
    expect(g.maxLine).toEqual({ y: 80 });
    expect(g.minLine).toEqual({ y: 320 });
    expect(g.band).toEqual({ top: 80, bottom: 320 });
    expect(g.midLine).toEqual({ y: 200 });
    expect(g.bars).toEqual([]);
  });

  it("sizes each bar by its notional against the largest: up to maxBarFraction of the pane", () => {
    const g = overlayGeometry(
      {
        ...base,
        rungs: [
          rung("105", "41.66", { status: "resting" }),
          rung("107", "20.83"),
          rung("109", "0"),
        ],
      },
      linear,
    );
    expect(g.bars.map((b) => b.width)).toEqual([360, 180, 0]); // 0.45 × 800 = 360 for the largest
    expect(g.bars.map((b) => b.status)).toEqual(["resting", "waiting", "waiting"]);
  });

  it("makes a bar the gap to its nearest neighbour minus 1 px, between 1 and 6 px, centred on its price", () => {
    // Rungs 0.05 apart are 1 px apart: the bars hit the 1 px floor.
    const dense = overlayGeometry(
      { ...base, rungs: [rung("110", "1"), rung("110.05", "1"), rung("110.1", "1")] },
      linear,
    );
    expect(dense.bars.map((b) => b.height)).toEqual([MIN_BAR_PX, MIN_BAR_PX, MIN_BAR_PX]);
    // 4 px apart: 3 px bars, centred (top = y − 1.5).
    const mid = overlayGeometry({ ...base, rungs: [rung("110", "1"), rung("110.2", "1")] }, linear);
    // Pixels are floats: compare to the nearest 1/100 px.
    for (const bar of mid.bars) expect(bar.height).toBeCloseTo(3);
    expect(mid.bars[0]!.y).toBeCloseTo(200 - 1.5);
    // Far apart: the 6 px ceiling.
    const sparse = overlayGeometry(
      { ...base, rungs: [rung("105", "1"), rung("115", "1")] },
      linear,
    );
    expect(sparse.bars.map((b) => b.height)).toEqual([MAX_BAR_PX, MAX_BAR_PX]);
  });

  it("uses the nearer neighbour for a rung between two", () => {
    const g = overlayGeometry(
      { ...base, rungs: [rung("110", "1"), rung("110.15", "1"), rung("111", "1")] },
      linear,
    );
    // Rung 1 is 3 px from rung 0 and 17 px from rung 2: 2 px.
    expect(g.bars[1]!.height).toBeCloseTo(2);
  });

  it("carries the flagged state for the danger outline", () => {
    const g = overlayGeometry({ ...base, rungs: [rung("105", "1", { flagged: true })] }, linear);
    expect(g.bars[0]!.flagged).toBe(true);
  });

  it("gives a flagged rung a visible bar even when it holds nothing (every rung sized 0)", () => {
    // A coarse lot rounds every size to 0: no largest notional, so no capital width at all.
    const g = overlayGeometry(
      {
        ...base,
        rungs: [
          rung("105", "0", { flagged: true }),
          rung("107", "0", { flagged: true }),
          rung("109", "0"),
        ],
      },
      linear,
    );
    expect(g.bars.map((b) => b.width)).toEqual([MIN_FLAGGED_BAR_PX, MIN_FLAGGED_BAR_PX, 0]);
  });

  it("a flagged rung with capital keeps its capital width; a tiny one gets the minimum", () => {
    const g = overlayGeometry(
      {
        ...base,
        rungs: [
          rung("105", "100", { flagged: true }),
          rung("107", "0", { flagged: true }),
          rung("109", "1", { flagged: true }), // 1/100 of 360 px = 3.6 px: raised to the minimum
          rung("111", "50"),
        ],
      },
      linear,
    );
    expect(g.bars.map((b) => b.width)).toEqual([360, MIN_FLAGGED_BAR_PX, MIN_FLAGGED_BAR_PX, 180]);
  });

  it("a flagged bar never outgrows a pane too narrow for it", () => {
    const g = overlayGeometry(
      { ...base, paneWidth: 10, rungs: [rung("105", "0", { flagged: true })] },
      linear,
    );
    expect(g.bars[0]!.width).toBe(4.5); // 0.45 of 10 px
  });

  it("leaves out whatever the chart cannot place (priceToY null)", () => {
    // This chart can only place prices from 100 to 112.
    const partial = (price: number) => (price > 112 ? null : linear(price));
    const g = overlayGeometry(
      { ...base, rungs: [rung("105", "1"), rung("111", "1"), rung("115", "1")] },
      partial,
    );
    expect(g.maxLine).toBeNull();
    expect(g.band).toBeNull(); // a band needs both lines
    expect(g.minLine).toEqual({ y: 320 });
    expect(g.bars).toHaveLength(2); // the 115 rung is left out
  });

  it("draws nothing for missing or unreadable prices", () => {
    const g = overlayGeometry(
      { ...base, rangeMin: null, rangeMax: "", refPrice: "abc", rungs: [rung("x", "1")] },
      linear,
    );
    expect(g).toEqual({ band: null, minLine: null, maxLine: null, midLine: null, bars: [] });
  });

  it("sameGeometry tells a change from a repeat", () => {
    const a = overlayGeometry({ ...base, rungs: [rung("105", "1")] }, linear);
    const b = overlayGeometry({ ...base, rungs: [rung("105", "1")] }, linear);
    expect(sameGeometry(a, b)).toBe(true);
    const moved = overlayGeometry({ ...base, rangeMax: "117", rungs: [rung("105", "1")] }, linear);
    expect(sameGeometry(a, moved)).toBe(false);
    const recoloured = overlayGeometry(
      { ...base, rungs: [rung("105", "1", { status: "resting" })] },
      linear,
    );
    expect(sameGeometry(a, recoloured)).toBe(false);
  });

  it("keeps a running grid's holding rungs as holding (Phase 4), and redraws when one fills", () => {
    const rungs = [
      rung("105", "41.66", { status: "resting" }),
      rung("106", "41.66", { status: "holding" }),
      rung("107", "41.66"),
    ];
    const g = overlayGeometry({ ...base, rungs }, linear);
    expect(g.bars.map((b) => b.status)).toEqual(["resting", "holding", "waiting"]);
    // The bid at 105 filled: it now holds. The picture changes, so the overlay re-renders.
    const filled = overlayGeometry(
      { ...base, rungs: [{ ...rungs[0]!, status: "holding" }, rungs[1]!, rungs[2]!] },
      linear,
    );
    expect(sameGeometry(g, filled)).toBe(false);
  });
});

describe("freezePriceScale", () => {
  /** The inverse of `linear`: 120 at y = 0 down to 100 at y = 400. */
  const linearPrice = (y: number) => 120 - (y / 400) * 20;

  it("reads the chart's conversion once and never again", () => {
    let calls = 0;
    let scaleTop = 120;
    const live = (y: number) => {
      calls += 1;
      return scaleTop - (y / 400) * 20;
    };
    const frozen = freezePriceScale(live, 400)!;
    const sampled = calls;
    expect(sampled).toBe(((2 * FROZEN_SCALE_REACH + 1) * 400) / FROZEN_SCALE_STEP_PX + 1);
    scaleTop = 200; // the chart rescales afterwards
    expect(frozen(20)).toBe(119);
    expect(frozen(300)).toBe(105);
    expect(calls).toBe(sampled);
  });

  it("matches a straight scale everywhere: on sampled rows, between them and beyond them", () => {
    const frozen = freezePriceScale(linearPrice, 400)!;
    for (const y of [0, 1, 2.5, 103, 229, 399.9, 400, -1, -799, 1199, -2000, 3000]) {
      expect(frozen(y)).toBeCloseTo(linearPrice(y), 9);
    }
  });

  it("follows a logarithmic scale to a small fraction of a pixel", () => {
    // 1 000 at the top to 10 at the bottom of a 400 px pane: a steep log scale, ×10 per 200 px.
    const logPrice = (y: number) => 1000 * 10 ** (-y / 200);
    const frozen = freezePriceScale(logPrice, 400)!;
    for (const y of [0, 3, 57, 201, 333, 398, -150, 650]) {
      const exact = logPrice(y);
      const pricePerPixel = (exact * Math.log(10)) / 200;
      expect(Math.abs(frozen(y)! - exact)).toBeLessThan(0.1 * pricePerPixel);
    }
  });

  it("is null when the chart cannot convert yet or the pane has no height", () => {
    expect(freezePriceScale(() => null, 400)).toBeNull();
    expect(freezePriceScale(() => Number.NaN, 400)).toBeNull();
    expect(freezePriceScale(linearPrice, 0)).toBeNull();
    expect(freezePriceScale(linearPrice, Number.NaN)).toBeNull();
    expect(freezePriceScale(linearPrice, 400)!(Number.NaN)).toBeNull();
  });
});
