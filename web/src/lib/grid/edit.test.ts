import { describe, expect, it } from "vitest";

import { addEdgeBin, binPrice, binsFromRange, nearestBin, removeEdgeBin, shiftBins } from "./bins";
import { GD } from "./decimal";
import { DEFAULT_DYNAMIC } from "./defaults";
import { validateDraft } from "./draft";
import { applyRangeEdit, convertGridType, switchSpacing } from "./edit";
import { previewGrid } from "./preview";
import { HL_BTC_META, SOL_META, solConfig, solMarket } from "./testFixtures";
import type { GridBins, GridConfig } from "./types";

const BINS: GridBins = { anchor_price: "100", bin_step_bps: 100, lo: -20, hi: 20 };

const binConfig = (bins: GridBins = BINS): GridConfig => ({
  ...solConfig(),
  grid_type: "bin",
  range: null,
  bins,
  ladder: { rungs: null, spacing: "auto", spacing_bps: null, placement: 0 },
});

describe("binPrice", () => {
  it("bin 0 is the anchor; each bin is one step above the one below", () => {
    expect(binPrice(BINS, 0)).toBe("100");
    expect(binPrice(BINS, 1)).toBe("101");
    expect(binPrice(BINS, 2)).toBe("102.01");
    expect(binPrice(BINS, -1)).toBe("99.0099009900990099009900990099");
  });

  it("matches the bin ladder's raw prices (§7.2)", () => {
    const result = previewGrid(binConfig({ ...BINS, lo: -3, hi: 3 }), solMarket({ book: null }));
    expect(result.ladder.range_min).toBe(binPrice(BINS, -3));
    expect(result.ladder.range_max).toBe(binPrice(BINS, 3));
  });
});

describe("nearestBin", () => {
  it("finds the bin with the nearest price", () => {
    expect(nearestBin("100", BINS)).toBe(0);
    expect(nearestBin("101", BINS)).toBe(1);
    expect(nearestBin("100.4", BINS)).toBe(0);
    expect(nearestBin("100.6", BINS)).toBe(1);
    expect(nearestBin("95", BINS)).toBe(-5);
    expect(nearestBin("110", BINS)).toBe(10);
  });

  it("on an exact tie keeps the logarithm's bin (a neighbour must be strictly closer)", () => {
    // 100.5 is exactly half-way between bin 0 (100) and bin 1 (101); ln(1.005) / ln(1.01) is
    // 0.50125, which rounds to 1, and bin 0 is not closer.
    expect(nearestBin("100.5", BINS)).toBe(1);
  });

  it("is never beaten by a neighbour, over a wide span of prices", () => {
    for (const price of ["1", "3.7", "57.123", "1000", "123456.789"]) {
      const k = nearestBin(price, BINS);
      const distance = (bin: number) => new GD(binPrice(BINS, bin)).minus(price).abs();
      expect(distance(k).lte(distance(k - 1))).toBe(true);
      expect(distance(k).lte(distance(k + 1))).toBe(true);
    }
  });
});

describe("bin edits", () => {
  it("shiftBins moves both edges, refused past ±100000", () => {
    expect(shiftBins(BINS, 5)).toEqual({ ...BINS, lo: -15, hi: 25 });
    expect(shiftBins(BINS, -3)).toEqual({ ...BINS, lo: -23, hi: 17 });
    const edge = { ...BINS, lo: -100000, hi: -99990 };
    expect(shiftBins(edge, -1)).toBe(edge);
  });

  it("addEdgeBin adds one bin at an edge, refused at 500 bins", () => {
    expect(addEdgeBin(BINS, "top")).toEqual({ ...BINS, hi: 21 });
    expect(addEdgeBin(BINS, "bottom")).toEqual({ ...BINS, lo: -21 });
    const full = { ...BINS, lo: 0, hi: 499 };
    expect(addEdgeBin(full, "top")).toBe(full);
    expect(addEdgeBin(full, "bottom")).toBe(full);
  });

  it("removeEdgeBin removes one bin at an edge, refused at 2 bins", () => {
    expect(removeEdgeBin(BINS, "top")).toEqual({ ...BINS, hi: 19 });
    expect(removeEdgeBin(BINS, "bottom")).toEqual({ ...BINS, lo: -19 });
    const two = { ...BINS, lo: 4, hi: 5 };
    expect(removeEdgeBin(two, "top")).toBe(two);
    expect(removeEdgeBin(two, "bottom")).toBe(two);
  });

  it("binsFromRange covers a price range, keeping the anchor and the step", () => {
    expect(binsFromRange("95", "110", BINS)).toEqual({ ...BINS, lo: -5, hi: 10 });
    // Too many bins (1 bps over 50 -> 150) or a single bin: refused.
    const fine = { ...BINS, bin_step_bps: 1 };
    expect(binsFromRange("50", "150", fine)).toBe(fine);
    expect(binsFromRange("100.1", "100.2", BINS)).toBe(BINS);
  });
});

describe("applyRangeEdit: static and dynamic", () => {
  const range = (c: GridConfig) => c.range;

  it("drags an edge to the chart price, rounded to the nearest step", () => {
    expect(
      range(applyRangeEdit(solConfig(), { kind: "min", chartPrice: 104.0004 }, SOL_META)),
    ).toEqual({
      min_price: "104",
      max_price: "117.776",
    });
    expect(
      range(applyRangeEdit(solConfig(), { kind: "max", chartPrice: 120.12345 }, SOL_META)),
    ).toEqual({
      min_price: "104.15",
      max_price: "120.123",
    });
  });

  it("moves the band", () => {
    const edit = { kind: "move", minChartPrice: 100.1, maxChartPrice: 113.7261 } as const;
    expect(range(applyRangeEdit(solConfig(), edit, SOL_META))).toEqual({
      min_price: "100.1",
      max_price: "113.726",
    });
  });

  it("steps an edge by one price step, or ten with big", () => {
    const up = applyRangeEdit(
      solConfig(),
      { kind: "step", edge: "min", direction: 1, big: false },
      SOL_META,
    );
    expect(range(up)?.min_price).toBe("104.151");
    const down = applyRangeEdit(
      solConfig(),
      { kind: "step", edge: "max", direction: -1, big: true },
      SOL_META,
    );
    expect(range(down)?.max_price).toBe("117.766");
  });

  it("steps on Hyperliquid's significant-figure steps, across 10000", () => {
    const config: GridConfig = {
      ...solConfig({ venue: "hyperliquid", symbol: "BTC-PERP" }),
      range: { min_price: "9000", max_price: "10000" },
    };
    const lower = applyRangeEdit(
      config,
      { kind: "step", edge: "max", direction: -1, big: false },
      HL_BTC_META,
    );
    expect(range(lower)?.max_price).toBe("9999"); // the step at 10000 is 1
    const wide: GridConfig = { ...config, range: { min_price: "9999.5", max_price: "10500" } };
    const raised = applyRangeEdit(
      wide,
      { kind: "step", edge: "min", direction: 1, big: true },
      HL_BTC_META,
    );
    expect(range(raised)?.min_price).toBe("10001"); // 9999.5 + 1.0 = 10000.5, up onto a step of 1
  });

  it("refuses an edit that would break the range (returns the same config)", () => {
    const config = solConfig();
    for (const edit of [
      { kind: "min", chartPrice: 120 },
      { kind: "max", chartPrice: 100 },
      { kind: "min", chartPrice: 0 },
      { kind: "min", chartPrice: Number.NaN },
      { kind: "max", chartPrice: 3000 },
      { kind: "move", minChartPrice: -5, maxChartPrice: 110 },
    ] as const) {
      expect(applyRangeEdit(config, edit, SOL_META)).toBe(config);
    }
    const tight: GridConfig = { ...config, range: { min_price: "110", max_price: "110.001" } };
    expect(
      applyRangeEdit(tight, { kind: "step", edge: "min", direction: 1, big: false }, SOL_META),
    ).toBe(tight);
  });

  it("still applies to a range while another field is half typed", () => {
    const draft = solConfig({ total_usd: "" });
    const next = applyRangeEdit(draft, { kind: "min", chartPrice: 105 }, SOL_META);
    expect(next.range?.min_price).toBe("105");
    expect(next.total_usd).toBe("");
  });

  it("leaves an empty range as it is", () => {
    const empty = solConfig({ range: { min_price: "", max_price: "" } });
    expect(
      applyRangeEdit(empty, { kind: "step", edge: "min", direction: 1, big: false }, SOL_META),
    ).toBe(empty);
    const filled = applyRangeEdit(
      empty,
      { kind: "move", minChartPrice: 100, maxChartPrice: 110 },
      SOL_META,
    );
    expect(filled.range).toEqual({ min_price: "100", max_price: "110" });
  });
});

describe("applyRangeEdit: bins", () => {
  const bins = (c: GridConfig) => c.bins;

  it("drags an edge to the nearest bin, keeping 2 to 500 bins", () => {
    expect(bins(applyRangeEdit(binConfig(), { kind: "min", chartPrice: 95.2 }, SOL_META))).toEqual({
      ...BINS,
      lo: -5,
    });
    expect(bins(applyRangeEdit(binConfig(), { kind: "max", chartPrice: 110.3 }, SOL_META))).toEqual(
      {
        ...BINS,
        hi: 10,
      },
    );
    // Dragging the bottom above the top stops one bin under it.
    expect(bins(applyRangeEdit(binConfig(), { kind: "min", chartPrice: 150 }, SOL_META))).toEqual({
      ...BINS,
      lo: 19,
    });
    // Dragging the top far up stops at 500 bins.
    expect(bins(applyRangeEdit(binConfig(), { kind: "max", chartPrice: 1e9 }, SOL_META))).toEqual({
      ...BINS,
      hi: 479,
    });
  });

  it("moves the whole ladder by whole bins", () => {
    // The middle of bins -20..20 is near bin 0 (about 100.4); moving it to about 110.5 is 10 bins.
    const lo = new GD(binPrice(BINS, -10)).toNumber();
    const hi = new GD(binPrice(BINS, 30)).toNumber();
    const moved = applyRangeEdit(
      binConfig(),
      { kind: "move", minChartPrice: lo, maxChartPrice: hi },
      SOL_META,
    );
    expect(bins(moved)).toEqual({ ...BINS, lo: -10, hi: 30 });
  });

  it("steps an edge by one bin, or ten with big; refused below 2 bins", () => {
    expect(
      bins(
        applyRangeEdit(
          binConfig(),
          { kind: "step", edge: "max", direction: 1, big: false },
          SOL_META,
        ),
      ),
    ).toEqual({ ...BINS, hi: 21 });
    expect(
      bins(
        applyRangeEdit(
          binConfig(),
          { kind: "step", edge: "min", direction: -1, big: true },
          SOL_META,
        ),
      ),
    ).toEqual({ ...BINS, lo: -30 });
    const two = binConfig({ ...BINS, lo: 0, hi: 1 });
    expect(
      applyRangeEdit(two, { kind: "step", edge: "min", direction: 1, big: false }, SOL_META),
    ).toBe(two);
  });
});

describe("convertGridType", () => {
  it("static <-> dynamic keeps everything; only the dynamic settings come and go", () => {
    const dynamic = convertGridType(solConfig(), "dynamic", SOL_META);
    expect(dynamic).toEqual({ ...solConfig(), grid_type: "dynamic", dynamic: DEFAULT_DYNAMIC });
    expect(convertGridType(dynamic, "static", SOL_META)).toEqual(solConfig());
  });

  it("to bin: anchored on the minimum, the step from the nominal gap, bins up to the maximum", () => {
    // §6.1: G = 112.4 bps -> step 112; 104.15 × 1.0112^11 is about 117.8 -> hi = 11.
    const bin = convertGridType(solConfig(), "bin", SOL_META);
    expect(bin).toEqual({
      ...solConfig(),
      grid_type: "bin",
      range: null,
      bins: { anchor_price: "104.15", bin_step_bps: 112, lo: 0, hi: 11 },
      dynamic: null,
      ladder: { rungs: null, spacing: "auto", spacing_bps: null, placement: 0 },
    });
    expect(validateDraft(bin)).toEqual([]);
  });

  it("to bin rounds the anchor down to the tick and clamps the step to 1 to 1000", () => {
    const wide = solConfig({ range: { min_price: "50.0005", max_price: "1000" } });
    const bins = convertGridType(
      { ...wide, ladder: { ...wide.ladder, rungs: 2 } },
      "bin",
      SOL_META,
    ).bins;
    expect(bins?.anchor_price).toBe("50");
    expect(bins?.bin_step_bps).toBe(1000);
    const tight = solConfig({ range: { min_price: "100", max_price: "100.5" } });
    expect(
      convertGridType({ ...tight, ladder: { ...tight.ladder, rungs: 500 } }, "bin", SOL_META).bins,
    ).toEqual({
      anchor_price: "100",
      bin_step_bps: 1,
      lo: 0,
      hi: 50,
    });
  });

  it("from bin: the range is the ladder's first and last rung prices, the rung count its N", () => {
    const fromBins = convertGridType(binConfig({ ...BINS, lo: -2, hi: 2 }), "static", SOL_META);
    expect(fromBins.grid_type).toBe("static");
    expect(fromBins.bins).toBeNull();
    // 100 / 1.01^2 = 98.0296... -> 98.029; 100 × 1.01^2 = 102.01
    expect(fromBins.range).toEqual({ min_price: "98.029", max_price: "102.01" });
    expect(fromBins.ladder).toEqual({ rungs: 5, spacing: "auto", spacing_bps: null, placement: 0 });
    const dynamic = convertGridType(binConfig(), "dynamic", SOL_META);
    expect(dynamic.dynamic).toEqual(DEFAULT_DYNAMIC);
  });

  it("returns the same config for the same type, or when the conversion is impossible", () => {
    const config = solConfig();
    expect(convertGridType(config, "static", SOL_META)).toBe(config);
    const noRange = solConfig({ range: { min_price: "", max_price: "" } });
    expect(convertGridType(noRange, "bin", SOL_META)).toBe(noRange);
    const tooFar = binConfig({ ...BINS, lo: 310, hi: 320 });
    expect(convertGridType(tooFar, "static", SOL_META)).toBe(tooFar);
  });
});

describe("switchSpacing", () => {
  it("to manual: the auto ladder's nominal gap, 2 decimals", () => {
    expect(switchSpacing(solConfig(), "manual", SOL_META).ladder).toEqual({
      rungs: null,
      spacing: "manual",
      spacing_bps: "112.4",
      placement: 0,
    });
    const packed = solConfig();
    const fromPacked = switchSpacing(
      { ...packed, ladder: { ...packed.ladder, placement: -60 } },
      "manual",
      SOL_META,
    );
    expect(fromPacked.ladder.placement).toBe(0);
  });

  it("to auto: the manual ladder's rung count", () => {
    const manual: GridConfig = {
      ...solConfig(),
      ladder: { rungs: null, spacing: "manual", spacing_bps: "25.5", placement: 0 },
    };
    const n = previewGrid(manual, solMarket()).ladder.rungs;
    expect(switchSpacing(manual, "auto", SOL_META).ladder).toEqual({
      rungs: n,
      spacing: "auto",
      spacing_bps: null,
      placement: 0,
    });
    // More than 500 rungs fit at 1 bps: clamped to 500.
    const many = { ...manual, ladder: { ...manual.ladder, spacing_bps: "1" } };
    expect(switchSpacing(many, "auto", SOL_META).ladder.rungs).toBe(500);
    // Only one fits at 5000 bps: clamped to 2.
    const few = { ...manual, ladder: { ...manual.ladder, spacing_bps: "5000" } };
    expect(switchSpacing(few, "auto", SOL_META).ladder.rungs).toBe(2);
  });

  it("refuses a gap outside 0.01 to 5000 bps, the same mode, and bin grids", () => {
    const wide = solConfig({ range: { min_price: "1", max_price: "20" } });
    const twoRungs = { ...wide, ladder: { ...wide.ladder, rungs: 2 } }; // a 190000 bps gap
    expect(switchSpacing(twoRungs, "manual", SOL_META)).toBe(twoRungs);
    const config = solConfig();
    expect(switchSpacing(config, "auto", SOL_META)).toBe(config);
    const bin = binConfig();
    expect(switchSpacing(bin, "manual", SOL_META)).toBe(bin);
  });
});
