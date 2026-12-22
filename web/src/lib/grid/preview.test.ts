import { describe, expect, it } from "vitest";

import { GD } from "./decimal";
import {
  blockingIssues,
  buildLadder,
  previewFromLadder,
  previewGrid,
  referencePrice,
} from "./preview";
import {
  BINANCE_BTC_META,
  HL_BTC_META,
  LIT_SPOT_META,
  PRL_META,
  SOL_META,
  solConfig,
  solMarket,
} from "./testFixtures";
import type {
  BookSnapshot,
  GridConfig,
  Issue,
  MarketContext,
  MarketMetaInput,
  PreviewResult,
} from "./types";

/** The same config with a few nested fields changed. */
function sol(changes: {
  range?: [string, string];
  rungs?: number;
  placement?: number;
  capital?: Partial<GridConfig["capital"]>;
  risk?: Partial<GridConfig["risk"]>;
  total?: string;
  tp?: string;
}): GridConfig {
  const base = solConfig();
  return {
    ...base,
    range: changes.range
      ? { min_price: changes.range[0], max_price: changes.range[1] }
      : base.range,
    ladder: {
      ...base.ladder,
      rungs: changes.rungs ?? base.ladder.rungs,
      placement: changes.placement ?? base.ladder.placement,
    },
    capital: { ...base.capital, ...changes.capital },
    risk: { ...base.risk, ...changes.risk },
    total_usd: changes.total ?? base.total_usd,
    take_profit_bps: changes.tp ?? base.take_profit_bps,
  };
}

/** Within 1E-45 of a value: for results that are only nearly exact (a rounded 8/9, say). */
function near(actual: string, expected: string): boolean {
  return new GD(actual).minus(expected).abs().lt("1e-45");
}

const codes = (result: PreviewResult): string[] => result.issues.map((i) => i.code);
const issueOf = (result: PreviewResult, code: string): Issue | undefined =>
  result.issues.find((i) => i.code === code);

describe("§7.12, the worked example (golden vector 001)", () => {
  const result = previewGrid(solConfig(), solMarket());

  it("has the reference price, the range and the gaps", () => {
    expect(result.ref_price).toBe("110.2995");
    expect(result.in_range).toBe(true);
    expect(result.ladder).toEqual({
      rungs: 12,
      range_min: "104.15",
      range_max: "117.776",
      gap_bps: "112.4",
      gap_min_bps: "112.34",
      gap_max_bps: "112.48",
      rest_cap: 8,
    });
  });

  it("has the rung table", () => {
    const table = [
      ["104.15", "104.255", "41.67", "0.4", "41.66", "waiting"],
      ["105.32", "105.426", "41.67", "0.395", "41.6014", "resting"],
      ["106.504", "106.611", "41.67", "0.391", "41.643064", "resting"],
      ["107.701", "107.809", "41.67", "0.386", "41.572586", "resting"],
      ["108.912", "109.021", "41.67", "0.382", "41.604384", "resting"],
      ["110.136", "110.247", "41.67", "0.378", "41.631408", "resting"],
      ["111.374", "111.486", "41.67", "0.374", "41.653876", "waiting"],
      ["112.626", "112.739", "41.67", "0.369", "41.558994", "waiting"],
      ["113.892", "114.006", "41.66", "0.365", "41.57058", "waiting"],
      ["115.172", "115.288", "41.66", "0.361", "41.577092", "waiting"],
      ["116.466", "116.583", "41.66", "0.357", "41.578362", "waiting"],
      ["117.776", "117.894", "41.66", "0.353", "41.574928", "waiting"],
    ];
    expect(result.rungs).toEqual(
      table.map(([price, tp_price, budget_usd, size, notional_usd, status], index) => ({
        index,
        price,
        tp_price,
        budget_usd,
        size,
        notional_usd,
        status,
        below_min_size: false,
        below_min_notional: false,
      })),
    );
  });

  it("has the stats of §7.11", () => {
    expect(result.stats).toEqual({
      avg_cost_if_filled: "110.669",
      avg_to_current_price: "107.081",
      committed_now_usd: "249.71",
      can_rest_now: 5,
      resting_now_usd: "208.05",
      waiting_usd: "291.95",
      // 41.558994 rounded DOWN, so a rung below a minimum never reads as meeting it.
      per_rung_usd_min: "41.55",
      per_rung_usd_max: "41.66",
      per_rung_size_min: "0.353",
      per_rung_size_max: "0.4",
      position_if_filled: "4.511",
      cost_if_filled_usd: "499.23",
      unallocated_usd: "0.77",
      avg_entry: "110.669",
      exit_price: "110.299",
      exit_slippage_bps: "0.05",
      engine_assumed_slippage_bps: "30",
      book_can_absorb_pct: "100",
      book_fully_absorbs: true,
      book_levels: 3,
      round_trip_fee_bps: "0",
      net_take_profit_bps: "10",
    });
  });

  it("has no issues, 1 advanced setting, and the full 50-digit debug values", () => {
    expect(result.issues).toEqual([]);
    expect(blockingIssues(result)).toEqual([]);
    expect(result.advanced_set_count).toBe(1);
    expect(result.debug.positions[0]).toBe("0");
    expect(result.debug.positions[1]).toBe("0.090909090909090909090909090909090909090909090909091");
    expect(result.debug.positions[11]).toBe("1");
    expect(result.debug.weights).toEqual(Array(12).fill("1"));
  });

  it("previewFromLadder(buildLadder(...)) is the same, and a ladder can be reused", () => {
    const market = solMarket();
    const ladder = buildLadder(solConfig(), market.meta, market.venue_order_cap, market.maker_fee);
    expect(previewFromLadder(ladder, market.book, market.ticker)).toStrictEqual(result);
    // The same ladder against another price: only the market-dependent parts change.
    const other = previewFromLadder(ladder, null, { mid: "120", last: null, mark: null });
    expect(other.rungs.map((r) => r.price)).toEqual(result.rungs.map((r) => r.price));
    expect(other.in_range).toBe(false);
  });

  it("refuses a Ladder it did not build", () => {
    expect(() => previewFromLadder({} as never, null, null)).toThrow(/Not a Ladder/);
  });
});

describe("§7.2 the raw ladder", () => {
  const positions = (config: GridConfig) => previewGrid(config, solMarket()).debug.positions;

  it("placement -100 (K = 8) puts the middle rung 10 % of the way up; N = 5 gives u = 0, 1/28, 0.1, 0.25, 1", () => {
    const u = positions(sol({ rungs: 5, placement: -100 }));
    expect(u[0]).toBe("0");
    expect(u[1]).toBe("0.035714285714285714285714285714285714285714285714286");
    expect(u[2]).toBe("0.1");
    expect(u[3]).toBe("0.25");
    expect(u[4]).toBe("1");
    expect(positions(sol({ rungs: 3, placement: -100 }))[1]).toBe("0.1");
  });

  it("placement 0 (K = 0) spaces the positions evenly", () => {
    expect(positions(sol({ rungs: 3, placement: 0 }))).toEqual(["0", "0.5", "1"]);
  });

  it("placement +100 (K = -8/9) puts the middle rung 90 % of the way up", () => {
    const u = positions(sol({ rungs: 3, placement: 100 }));
    expect(u[0]).toBe("0");
    expect(near(u[1] as string, "0.9")).toBe(true);
    expect(u[2]).toBe("1");
  });

  it("keeps the first and last rung exactly on the range edges", () => {
    const result = previewGrid(sol({ rungs: 7, placement: 37 }), solMarket());
    expect(result.rungs[0]?.price).toBe("104.15");
    expect(result.rungs[6]?.price).toBe("117.776");
  });

  it("SNAP keeps a rung that is exactly on a tick (1 to 15.625, 4 rungs: rung 2 is 6.25)", () => {
    const meta: MarketMetaInput = {
      ...SOL_META,
      tick_size: "0.01",
      lot_size: "0.01",
      min_size: "0.01",
    };
    const config = {
      ...sol({ range: ["1", "15.625"], rungs: 4, risk: { max_open_orders: null } }),
    };
    const result = previewGrid(config, { ...solMarket(), meta, book: null });
    expect(result.rungs.map((r) => r.price)).toEqual(["1", "2.5", "6.25", "15.62"]);
  });

  it("manual spacing: a rung every g bps from the bottom, the top not necessarily a rung", () => {
    const config: GridConfig = {
      ...solConfig(),
      ladder: { rungs: null, spacing: "manual", spacing_bps: "100", placement: 0 },
      range: { min_price: "100", max_price: "104" },
    };
    const result = previewGrid(config, solMarket({ book: null }));
    // 100, 101, 102.01, 103.0301, (104.060401 > 104 stops)
    expect(result.rungs.map((r) => r.price)).toEqual(["100", "101", "102.01", "103.03"]);
    expect(result.ladder.range_max).toBe("104");
    expect(result.ladder.gap_bps).toBe("100");
    expect(result.debug.positions).toEqual([
      "0",
      "0.33333333333333333333333333333333333333333333333333",
      "0.66666666666666666666666666666666666666666666666667",
      "1",
    ]);
  });

  it("bins: bin 0 is exactly the anchor and each bin is one step above the last", () => {
    const config: GridConfig = {
      ...solConfig(),
      grid_type: "bin",
      range: null,
      bins: { anchor_price: "100", bin_step_bps: 100, lo: -1, hi: 2 },
      ladder: { rungs: null, spacing: "auto", spacing_bps: null, placement: 0 },
    };
    const result = previewGrid(config, solMarket({ book: null }));
    // 100 / 1.01 = 99.0099..., 100, 101, 102.01
    expect(result.rungs.map((r) => r.price)).toEqual(["99.009", "100", "101", "102.01"]);
    expect(result.ladder.range_min).toBe("99.0099009900990099009900990099");
    expect(result.ladder.range_max).toBe("102.01");
    expect(result.ladder.gap_bps).toBe("100");
  });
});

describe("§7.4 capital weights", () => {
  // Three rungs with even placement sit at x = 0, 0.5 and 1.
  const weights = (capital: Partial<GridConfig["capital"]>) =>
    previewGrid(sol({ rungs: 3, capital }), solMarket()).debug.weights;
  const ONE_26TH = "0.038461538461538461538461538461538461538461538461538";

  it("spot gives every rung the same weight", () => {
    expect(weights({ shape: "spot", concentration: 100 })).toEqual(["1", "1", "1"]);
  });

  it("curve: the middle gets 2x (a = 1) to 26x (a = 25) the edges' weight", () => {
    expect(weights({ shape: "curve", concentration: 0 })).toEqual(["0.5", "1", "0.5"]);
    expect(weights({ shape: "curve", concentration: 100 })).toEqual([ONE_26TH, "1", ONE_26TH]);
  });

  it("bid-ask is the reverse", () => {
    expect(weights({ shape: "bid_ask", concentration: 0 })).toEqual(["1", "0.5", "1"]);
    expect(weights({ shape: "bid_ask", concentration: 100 })).toEqual(["1", ONE_26TH, "1"]);
  });

  it("weighting tilts from 0.2 to 1.8 across the ladder", () => {
    expect(weights({ weighting: 100 })).toEqual(["0.2", "1", "1.8"]);
    expect(weights({ weighting: -100 })).toEqual(["1.8", "1", "0.2"]);
    expect(weights({ shape: "curve", concentration: 0, weighting: 50 })).toEqual([
      "0.3",
      "1",
      "0.7",
    ]);
  });
});

describe("§7.5 budgets and sizes", () => {
  it("splits the total into whole cents; leftover cents go to the largest fractions, ties to the lower index", () => {
    const result = previewGrid(sol({ rungs: 7, total: "123.45" }), solMarket());
    expect(result.rungs.map((r) => r.budget_usd)).toEqual([
      "17.64",
      "17.64",
      "17.64",
      "17.64",
      "17.63",
      "17.63",
      "17.63",
    ]);
    const sum = result.rungs.reduce((acc, r) => acc.plus(r.budget_usd), new GD(0));
    expect(sum.eq("123.45")).toBe(true);
  });

  it("gives the leftover cents to the largest fractions first", () => {
    // Weights 0.2, 1, 1.8 over 3 cents... use $1.00: shares 6.666, 33.333, 60 -> floors 6, 33, 60
    // (99), 1 cent left for the largest fraction (rung 0's 0.666).
    const result = previewGrid(
      sol({ rungs: 3, total: "1", capital: { weighting: 100 }, range: ["1", "1.5"] }),
      solMarket({ book: null }),
    );
    expect(result.rungs.map((r) => r.budget_usd)).toEqual(["0.07", "0.33", "0.6"]);
  });

  it("buys whole lots and never spends more than the budget", () => {
    const result = previewGrid(sol({ rungs: 30 }), solMarket());
    for (const rung of result.rungs) {
      expect(new GD(rung.notional_usd).lte(rung.budget_usd)).toBe(true);
      expect(new GD(rung.size).mod("0.001").isZero()).toBe(true);
      expect(new GD(rung.notional_usd).eq(new GD(rung.size).times(rung.price))).toBe(true);
    }
    expect(result.stats.unallocated_usd).toBe(
      new GD(500).minus(result.stats.cost_if_filled_usd as string).toFixed(),
    );
  });

  it("a coarse lot can leave a rung with size 0", () => {
    const config: GridConfig = {
      ...solConfig({ venue: "binance", symbol: "BTC-PERP" }),
      range: { min_price: "60000", max_price: "61000" },
    };
    const result = previewGrid(config, { ...solMarket(), meta: BINANCE_BTC_META, book: null });
    expect(result.rungs[0]).toMatchObject({ size: "0", notional_usd: "0", below_min_size: true });
    expect(issueOf(result, "rung_below_min_size")?.message).toBe(
      "Rung 1 at 60000 gets 0 BTC, below the minimum order size of 0.001 BTC on BTC-PERP.",
    );
  });
});

describe("§7.3 take-profits", () => {
  it("rounds up from the rounded bid", () => {
    const result = previewGrid(sol({ tp: "0.5" }), solMarket());
    // 104.15 × 1.00005 = 104.1552075 -> 104.156
    expect(result.rungs[0]?.tp_price).toBe("104.156");
  });

  it("goes to the next tick when the take-profit is smaller than a tick", () => {
    const meta: MarketMetaInput = { ...SOL_META, tick_size: "0.5" };
    const result = previewGrid(sol({ tp: "0.5", range: ["100", "110"] }), { ...solMarket(), meta });
    expect(result.rungs[0]?.price).toBe("100");
    expect(result.rungs[0]?.tp_price).toBe("100.5");
  });

  it("uses the coarser step above 10000 with 5 significant figures", () => {
    const config: GridConfig = {
      ...solConfig({ venue: "hyperliquid", symbol: "BTC-PERP" }),
      range: { min_price: "9990", max_price: "10500" },
      take_profit_bps: "5",
    };
    const result = previewGrid(config, { ...solMarket(), meta: HL_BTC_META, book: null });
    // 9990 × 1.0005 = 9994.995 -> up on 0.1: 9995
    expect(result.rungs[0]?.tp_price).toBe("9995");
    // 10500 × 1.0005 = 10505.25 -> up on 1: 10506
    expect(result.rungs[11]?.tp_price).toBe("10506");
  });
});

describe("§7.6 issues", () => {
  it("market_mismatch stops everything", () => {
    const result = previewGrid(solConfig(), { ...solMarket(), meta: BINANCE_BTC_META });
    expect(result.issues).toEqual([
      {
        code: "market_mismatch",
        severity: "error",
        field: "symbol",
        rung: null,
        message:
          "This grid is for SOL-PERP on Lighter, but the market data is for BTC-PERP on Binance.",
      },
    ]);
    expect(result.rungs).toEqual([]);
    expect(result.in_range).toBeNull();
  });

  it("a market type mismatch alone is a mismatch too", () => {
    const meta: MarketMetaInput = { ...SOL_META, market_type: "spot" };
    expect(codes(previewGrid(solConfig(), { ...solMarket(), meta }))).toEqual(["market_mismatch"]);
  });

  it("leverage_too_high, against floor(max_leverage)", () => {
    const config: GridConfig = {
      ...solConfig({ symbol: "PRL-PERP", leverage: 10 }),
      range: { min_price: "0.5", max_price: "0.6" },
      total_usd: "1000",
    };
    const result = previewGrid(config, { ...solMarket(), meta: PRL_META, book: null });
    expect(issueOf(result, "leverage_too_high")).toEqual({
      code: "leverage_too_high",
      severity: "error",
      field: "leverage",
      rung: null,
      message: "Lighter allows at most 5x on PRL-PERP.",
    });
    const fractional: MarketMetaInput = { ...PRL_META, max_leverage: "5.9" };
    const r2 = previewGrid({ ...config, leverage: 6 }, { ...solMarket(), meta: fractional });
    expect(issueOf(r2, "leverage_too_high")?.message).toBe(
      "Lighter allows at most 5x on PRL-PERP.",
    );
    expect(
      issueOf(
        previewGrid({ ...config, leverage: 5 }, { ...solMarket(), meta: PRL_META }),
        "leverage_too_high",
      ),
    ).toBeUndefined();
  });

  it("leverage_unchecked when the venue publishes no maximum; nothing for spot", () => {
    const config: GridConfig = {
      ...solConfig({ venue: "binance", symbol: "BTC-PERP" }),
      range: { min_price: "60000", max_price: "61000" },
      total_usd: "100000",
    };
    const result = previewGrid(config, { ...solMarket(), meta: BINANCE_BTC_META, book: null });
    expect(result.issues[0]).toEqual({
      code: "leverage_unchecked",
      severity: "warning",
      field: "leverage",
      rung: null,
      message:
        "Binance does not publish the maximum leverage for BTC-PERP; it is checked when trading starts.",
    });
    const spot: GridConfig = {
      ...solConfig({ symbol: "LIT/USDC", market_type: "spot" }),
      range: { min_price: "4", max_price: "5" },
    };
    const spotResult = previewGrid(spot, { ...solMarket(), meta: LIT_SPOT_META, book: null });
    expect(codes(spotResult).filter((c) => c.startsWith("leverage"))).toEqual([]);
  });

  it("too_many_rungs and too_few_rungs stop a manual ladder, after the leverage issues", () => {
    const manual = (g: string): GridConfig => ({
      ...solConfig({ leverage: 60 }),
      ladder: { rungs: null, spacing: "manual", spacing_bps: g, placement: 0 },
    });
    const many = previewGrid(manual("1.00"), solMarket());
    expect(codes(many)).toEqual(["leverage_too_high", "too_many_rungs"]);
    expect(issueOf(many, "too_many_rungs")).toMatchObject({
      field: "ladder.spacing_bps",
      rung: null,
      message:
        "More than 500 rungs fit between the minimum and maximum price at 1 bps: raise the spacing or narrow the range.",
    });
    const few = previewGrid(manual("5000"), solMarket());
    expect(codes(few)).toEqual(["leverage_too_high", "too_few_rungs"]);
    expect(issueOf(few, "too_few_rungs")?.message).toBe(
      "Only one rung fits between the minimum and maximum price at 5000 bps: widen the range or lower the spacing.",
    );
  });

  const binConfig = (bins: GridConfig["bins"]): GridConfig => ({
    ...solConfig(),
    grid_type: "bin",
    range: null,
    bins,
    ladder: { rungs: null, spacing: "auto", spacing_bps: null, placement: 0 },
    risk: { ...solConfig().risk, max_open_orders: null },
  });

  it("bins_too_far stops a bin ladder that strays more than 20x from its anchor", () => {
    const result = previewGrid(
      binConfig({ anchor_price: "100", bin_step_bps: 100, lo: 310, hi: 320 }),
      solMarket(),
    );
    expect(result.issues).toEqual([
      {
        code: "bins_too_far",
        severity: "error",
        field: "bins",
        rung: null,
        message:
          "Every bin must stay within 20 times the anchor price 100: shift the bins back or re-anchor the ladder.",
      },
    ]);
  });

  it("range_too_wide stops bins that span more than 20x", () => {
    const result = previewGrid(
      binConfig({ anchor_price: "100", bin_step_bps: 1000, lo: -16, hi: 16 }),
      solMarket(),
    );
    expect(result.issues).toEqual([
      {
        code: "range_too_wide",
        severity: "error",
        field: "bins",
        rung: null,
        message:
          "The bins span more than 20 times their lowest price: remove bins or use a smaller bin step.",
      },
    ]);
    // 32 steps of 10 % is 21.1x; 30 steps is 17.4x and passes.
    const ok = previewGrid(
      binConfig({ anchor_price: "100", bin_step_bps: 1000, lo: -15, hi: 15 }),
      solMarket(),
    );
    expect(codes(ok)).not.toContain("range_too_wide");
  });

  it("price_below_tick stops a ladder whose lowest rung rounds to 0", () => {
    const result = previewGrid(sol({ range: ["0.0004", "0.001"] }), solMarket());
    expect(result.issues).toEqual([
      {
        code: "price_below_tick",
        severity: "error",
        field: "range.min_price",
        rung: null,
        message:
          "The lowest rung, 0.0004, is below one price step (0.001) of SOL-PERP: raise the minimum price.",
      },
    ]);
    const bins = previewGrid(
      binConfig({ anchor_price: "0.0004", bin_step_bps: 10, lo: 0, hi: 5 }),
      solMarket(),
    );
    expect(issueOf(bins, "price_below_tick")?.field).toBe("bins");
  });

  it("rung_prices_collide, rung by rung", () => {
    const result = previewGrid(sol({ range: ["100", "100.002"], rungs: 3 }), solMarket());
    expect(result.rungs.map((r) => r.price)).toEqual(["100", "100", "100.002"]);
    expect(result.issues.filter((i) => i.code === "rung_prices_collide")).toEqual([
      {
        code: "rung_prices_collide",
        severity: "error",
        field: "ladder",
        rung: 1,
        message:
          "Rungs 1 and 2 both round to 100: they are closer than one price step of SOL-PERP.",
      },
    ]);
  });

  it("rung_below_min_notional (and not when the size is already too small)", () => {
    const config: GridConfig = {
      ...solConfig({ venue: "binance", symbol: "BTC-PERP" }),
      range: { min_price: "60000", max_price: "61000" },
      ladder: { rungs: 2, spacing: "auto", spacing_bps: null, placement: 0 },
      total_usd: "180",
    };
    const result = previewGrid(config, { ...solMarket(), meta: BINANCE_BTC_META, book: null });
    expect(result.issues.filter((i) => i.rung !== null)).toEqual([
      {
        code: "rung_below_min_notional",
        severity: "error",
        field: "capital",
        rung: 0,
        message:
          "Rung 1 at 60000 would be a $60.00 order, below the minimum order value of $100 on BTC-PERP.",
      },
      {
        code: "rung_below_min_notional",
        severity: "error",
        field: "capital",
        rung: 1,
        message:
          "Rung 2 at 61000 would be a $61.00 order, below the minimum order value of $100 on BTC-PERP.",
      },
    ]);
  });

  it("orders each rung's own issues 9a, 9b, 9c, rung by rung", () => {
    // Collisions and tiny sizes together: 3 rungs of $1 at 100 with a 0.002 range.
    const market = solMarket({ book: null, ticker: { mid: "100.001", last: null, mark: null } });
    const result = previewGrid(sol({ range: ["100", "100.002"], rungs: 3, total: "3" }), market);
    expect(result.issues.map((i) => [i.code, i.rung])).toEqual([
      ["rung_below_min_size", 0],
      ["rung_prices_collide", 1],
      ["rung_below_min_size", 1],
      ["rung_below_min_size", 2],
      ["no_book", null],
    ]);
  });

  it("max_position_below_total and venue_order_cap come last, as warnings", () => {
    const result = previewGrid(
      sol({ risk: { max_position_usd: "200", max_open_orders: null } }),
      solMarket(),
    );
    expect(result.issues).toEqual([
      {
        code: "max_position_below_total",
        severity: "warning",
        field: "risk.max_position_usd",
        rung: null,
        message:
          "Max position ($200.00) is below the total size ($500.00): the grid stops buying once it holds $200.00.",
      },
      {
        code: "venue_order_cap",
        severity: "warning",
        field: "risk.max_open_orders",
        rung: null,
        message:
          "Lighter allows at most 30 open orders per market on your account tier: at most 30 rungs and take-profits can rest at once.",
      },
    ]);
    expect(result.ladder.rest_cap).toBe(30);
    expect(blockingIssues(result)).toEqual([]);
  });

  it("venue_order_cap also warns when max_open_orders is above the venue's cap, not at it", () => {
    expect(codes(previewGrid(sol({ risk: { max_open_orders: 31 } }), solMarket()))).toContain(
      "venue_order_cap",
    );
    expect(codes(previewGrid(sol({ risk: { max_open_orders: 30 } }), solMarket()))).not.toContain(
      "venue_order_cap",
    );
    expect(
      codes(
        previewGrid(sol({ risk: { max_open_orders: null } }), solMarket({ venue_order_cap: null })),
      ),
    ).not.toContain("venue_order_cap");
  });
});

describe("§7.6 rows 12 and 13: the take-profit against the maker fee", () => {
  const premium = (tp: string) => previewGrid(sol({ tp }), solMarket({ maker_fee: "0.00004" }));

  it("take_profit_below_fees when the take-profit does not cover the fee on the buy and the sell", () => {
    // 0.4 bps on the buy, 0.4 x 1.00008 on the sell: 0.800032 bps a cycle, above the 0.8 bps TP.
    const result = premium("0.8");
    expect(result.issues).toEqual([
      {
        code: "take_profit_below_fees",
        severity: "error",
        field: "take_profit_bps",
        rung: null,
        message:
          "A 0.8 bps take-profit does not cover the maker fee on SOL-PERP: 0.4 bps on the buy and again on the sell, about 0.81 bps a cycle, so every completed cycle would lose money. Raise the take-profit above 0.81 bps.",
      },
    ]);
    expect(blockingIssues(result)).toHaveLength(1);
    // Rounded against the operator: the fees up, what is left of the take-profit down.
    expect(result.stats.round_trip_fee_bps).toBe("0.81");
    expect(result.stats.net_take_profit_bps).toBe("-0.01");
  });

  it("a take-profit just above the fees is allowed; what is left is shown rounded down", () => {
    // 0.4 + 0.4 x 1.000081 = 0.8000324 bps a cycle; 0.81 bps keeps 0.0099676, shown as 0.
    const result = premium("0.81");
    expect(codes(result)).not.toContain("take_profit_below_fees");
    expect(result.stats.round_trip_fee_bps).toBe("0.81");
    expect(result.stats.net_take_profit_bps).toBe("0");
  });

  it("no issue once the take-profit covers the fees; the stats show what is left", () => {
    const result = premium("10");
    expect(codes(result)).not.toContain("take_profit_below_fees");
    expect(result.stats.round_trip_fee_bps).toBe("0.81");
    expect(result.stats.net_take_profit_bps).toBe("9.19");
  });

  it("a maker rebate (a negative fee) adds to the take-profit", () => {
    const result = previewGrid(sol({ tp: "10" }), solMarket({ maker_fee: "-0.0001" }));
    expect(codes(result)).toEqual([]);
    expect(result.stats.round_trip_fee_bps).toBe("-2");
    expect(result.stats.net_take_profit_bps).toBe("12");
  });

  it("a fee of 0 (Lighter Standard) costs nothing and keeps the whole take-profit", () => {
    const result = previewGrid(solConfig(), solMarket());
    expect(result.stats.round_trip_fee_bps).toBe("0");
    expect(result.stats.net_take_profit_bps).toBe("10");
  });

  it("fees_unknown when the venue does not publish the account's fee: a warning, never zero", () => {
    const result = previewGrid(sol({ tp: "0.5" }), solMarket({ maker_fee: null }));
    expect(result.issues).toEqual([
      {
        code: "fees_unknown",
        severity: "warning",
        field: "take_profit_bps",
        rung: null,
        message:
          "Lighter does not publish your maker fee without API keys, so the preview cannot check that the 0.5 bps take-profit covers it on both the buy and the sell: keep the take-profit above twice your maker fee.",
      },
    ]);
    expect(blockingIssues(result)).toEqual([]);
    expect(result.stats.round_trip_fee_bps).toBeNull();
    expect(result.stats.net_take_profit_bps).toBeNull();
  });

  it("comes after venue_order_cap and before the preview warnings", () => {
    const result = previewGrid(
      sol({ tp: "0.5", risk: { max_open_orders: null } }),
      solMarket({ maker_fee: "0.00004", book: null }),
    );
    expect(codes(result)).toEqual([
      "venue_order_cap",
      "take_profit_below_fees",
      "no_price",
      "no_book",
    ]);
  });

  it("a stopped ladder has neither the fee issues nor the fee stats", () => {
    const result = previewGrid(
      sol({ range: ["0.0004", "0.001"], tp: "0.5" }),
      solMarket({ maker_fee: "0.00004" }),
    );
    expect(codes(result)).toEqual(["price_below_tick"]);
    expect(result.stats.round_trip_fee_bps).toBeNull();
    expect(result.stats.net_take_profit_bps).toBeNull();
  });

  it.each([["0.0051"], ["-0.0011"], ["2"], ["1e-5"], [" 0"], ["abc"], [""]])(
    "refuses a maker fee that is not a fraction from -0.001 to 0.005: %j",
    (fee) => {
      expect(() => buildLadder(solConfig(), SOL_META, 30, fee)).toThrow(/maker_fee/);
    },
  );
});

describe("§7.11 a stopped ladder", () => {
  it("has the stopped shape: every stat null except the four that never are", () => {
    const result = previewGrid(sol({ range: ["0.0004", "0.001"] }), solMarket());
    expect(result).toStrictEqual({
      ref_price: "110.2995",
      in_range: null,
      ladder: {
        rungs: 0,
        range_min: null,
        range_max: null,
        gap_bps: null,
        gap_min_bps: null,
        gap_max_bps: null,
        rest_cap: 8,
      },
      rungs: [],
      stats: {
        avg_cost_if_filled: null,
        avg_to_current_price: null,
        committed_now_usd: null,
        can_rest_now: 0,
        resting_now_usd: "0",
        waiting_usd: "500",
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
        engine_assumed_slippage_bps: "30",
        book_can_absorb_pct: null,
        book_fully_absorbs: null,
        book_levels: null,
        round_trip_fee_bps: null,
        net_take_profit_bps: null,
      },
      issues: [issueOf(result, "price_below_tick")],
      advanced_set_count: 1,
      debug: { positions: [], weights: [] },
    });
  });

  it("adds none of the preview warnings", () => {
    const result = previewGrid(sol({ range: ["0.0004", "0.001"] }), solMarket({ book: null }));
    expect(codes(result)).toEqual(["price_below_tick"]);
  });
});

describe("§7.1 referencePrice", () => {
  const book: BookSnapshot = { bids: [["110.299", "1"]], asks: [["110.300", "1"]] };
  const ticker = { mid: "1", last: "2", mark: "3" };

  it("is the book's mid when the book has a bid and an ask", () => {
    expect(referencePrice(book, ticker)).toBe("110.2995");
  });

  it("falls back to the ticker's mid, then last, then mark", () => {
    expect(referencePrice({ bids: book.bids, asks: [] }, ticker)).toBe("1");
    expect(referencePrice(null, { ...ticker, mid: null })).toBe("2");
    expect(referencePrice(null, { mid: null, last: null, mark: "3.50" })).toBe("3.5");
  });

  it("is null with neither", () => {
    expect(referencePrice(null, null)).toBeNull();
    expect(
      referencePrice({ bids: [], asks: [] }, { mid: null, last: null, mark: null }),
    ).toBeNull();
  });
});

describe("§7.7 and §7.8 in range, and the resting rule", () => {
  const statuses = (result: PreviewResult) =>
    result.rungs.flatMap((r) => (r.status === "resting" ? [r.index] : []));

  it("rests the rungs below the price, highest first, inside the activation band", () => {
    // §7.12: the band's floor 104.784525 leaves rung 0 waiting; rungs 1 to 5 rest.
    expect(statuses(previewGrid(solConfig(), solMarket()))).toEqual([1, 2, 3, 4, 5]);
  });

  it("without an activation band, every rung below the price can rest", () => {
    const result = previewGrid(sol({ risk: { activation_band_bps: null } }), solMarket());
    expect(statuses(result)).toEqual([0, 1, 2, 3, 4, 5]);
  });

  it("stops at the order cap: max_open_orders, or the venue's cap when lower", () => {
    expect(statuses(previewGrid(sol({ risk: { max_open_orders: 2 } }), solMarket()))).toEqual([
      4, 5,
    ]);
    const venueCapped = previewGrid(
      sol({ risk: { max_open_orders: 8 } }),
      solMarket({ venue_order_cap: 3 }),
    );
    expect(statuses(venueCapped)).toEqual([3, 4, 5]);
    expect(venueCapped.ladder.rest_cap).toBe(3);
    const uncapped = previewGrid(
      sol({ risk: { max_open_orders: null } }),
      solMarket({ venue_order_cap: null }),
    );
    expect(uncapped.ladder.rest_cap).toBeNull();
  });

  it("stops at max position", () => {
    // Each rung is about $41.6: $100 holds two.
    const result = previewGrid(sol({ risk: { max_position_usd: "100" } }), solMarket());
    expect(statuses(result)).toEqual([4, 5]);
    expect(result.stats.resting_now_usd).toBe("83.24");
    expect(result.stats.waiting_usd).toBe("416.76");
  });

  it("keeps a bid at least the post-only cushion under the best ask", () => {
    // A 50 bps cushion under an ask of 110.300 is 109.7485: rung 5 (110.136) waits.
    const result = previewGrid(sol({ risk: { post_only_cushion_bps: "50" } }), solMarket());
    expect(statuses(result)).toEqual([1, 2, 3, 4]);
  });

  it("uses the reference price as the ask when the book has no asks", () => {
    const market = solMarket({
      book: { bids: [["110.299", "5.2"]], asks: [] },
      ticker: { mid: "110.14", last: null, mark: null },
    });
    // ask cap = 110.14 × 0.9999 = 110.128986: rung 5 (110.136) is not below it.
    expect(statuses(previewGrid(solConfig(), market))).toEqual([1, 2, 3, 4]);
  });

  it("skips flagged rungs (below the minimum size or value)", () => {
    const meta: MarketMetaInput = { ...SOL_META, min_notional: "41.6" };
    const result = previewGrid(solConfig(), { ...solMarket(), meta });
    // Rungs 3 (41.572586) and 7 below $41.60 are flagged; 3 is below the price and skipped.
    expect(result.rungs[3]?.below_min_notional).toBe(true);
    expect(statuses(result)).toEqual([1, 2, 4, 5]);
  });

  it("rests nothing when the price is outside the range, with a warning", () => {
    const result = previewGrid(
      solConfig(),
      solMarket({ book: null, ticker: { mid: "120.1234", last: null, mark: null } }),
    );
    expect(result.in_range).toBe(false);
    expect(statuses(result)).toEqual([]);
    expect(result.stats.avg_to_current_price).toBeNull();
    expect(result.stats.committed_now_usd).toBeNull();
    expect(issueOf(result, "price_outside_range")).toEqual({
      code: "price_outside_range",
      severity: "warning",
      field: "range",
      rung: null,
      message:
        "Price (120.123) is outside your range, so the grid will rest nothing until it comes back inside.",
    });
  });

  it("a price equal to the minimum is in range, with no rung strictly below it", () => {
    const result = previewGrid(
      solConfig(),
      solMarket({ book: null, ticker: { mid: "104.15", last: null, mark: null } }),
    );
    expect(result.in_range).toBe(true);
    expect(statuses(result)).toEqual([]);
    expect(result.stats.committed_now_usd).toBeNull();
    expect(result.stats.can_rest_now).toBe(0);
    expect(result.stats.resting_now_usd).toBe("0");
    expect(result.stats.waiting_usd).toBe("500");
  });
});

describe("§7.9 the exit walk and §7.10 the warnings", () => {
  it("a book that absorbs everything (§7.12)", () => {
    const stats = previewGrid(solConfig(), solMarket()).stats;
    expect(stats.book_fully_absorbs).toBe(true);
    expect(stats.book_can_absorb_pct).toBe("100");
    expect(stats.book_levels).toBe(3);
  });

  it("a thin book absorbs part of the position: book_too_thin", () => {
    const market = solMarket({
      book: {
        bids: [
          ["110.299", "1"],
          ["110.2", "0.5"],
        ],
        asks: [["110.3", "1"]],
      },
    });
    const result = previewGrid(solConfig(), market);
    // 1.5 of 4.511 = 33.252..% -> 33.25 (DOWN); vwap = (110.299 + 55.1) / 1.5 = 110.266;
    // slippage (110.2995 - 110.266) / 110.2995 = 3.037 bps -> 3.04 (CEILING)
    expect(result.stats.book_fully_absorbs).toBe(false);
    expect(result.stats.book_can_absorb_pct).toBe("33.25");
    expect(result.stats.exit_price).toBe("110.266");
    expect(result.stats.exit_slippage_bps).toBe("3.04");
    // The exit price and slippage are bounds for a full exit, and the message says so.
    expect(issueOf(result, "book_too_thin")?.message).toBe(
      "The top 2 bids absorb only 33.25% of the full position: the exit price and slippage shown cover only that part, and the rest would sell below every visible bid, so a full exit costs more.",
    );
  });

  it("exit_slippage_high above 30 bps", () => {
    const market = solMarket({
      book: {
        bids: [
          ["110.299", "0.1"],
          ["109", "100"],
        ],
        asks: [["110.3", "1"]],
      },
    });
    const result = previewGrid(solConfig(), market);
    expect(new GD(result.stats.exit_slippage_bps as string).gt(30)).toBe(true);
    expect(issueOf(result, "exit_slippage_high")?.message).toBe(
      `Selling the full position into the current book would cost about ${result.stats.exit_slippage_bps} bps, more than the 30 bps the engine assumes.`,
    );
  });

  it("walks at most 50 bid levels", () => {
    const bids: [string, string][] = Array.from({ length: 60 }, (_, i) => [
      new GD("110.299").minus(new GD(i).times("0.001")).toFixed(),
      "0.01",
    ]);
    const result = previewGrid(solConfig(), solMarket({ book: { bids, asks: [["110.3", "1"]] } }));
    expect(result.stats.book_levels).toBe(50);
    expect(result.stats.book_can_absorb_pct).toBe("11.08"); // 0.5 of 4.511
  });

  it("no book: no_book, and every exit stat null", () => {
    const result = previewGrid(
      solConfig(),
      solMarket({ book: null, ticker: { mid: "110.2995", last: null, mark: null } }),
    );
    expect(codes(result)).toEqual(["no_book"]);
    expect(issueOf(result, "no_book")).toEqual({
      code: "no_book",
      severity: "warning",
      field: "market",
      rung: null,
      message:
        "There is no order book for SOL-PERP yet, so exit slippage and book depth are not shown.",
    });
    const s = result.stats;
    expect([
      s.exit_price,
      s.exit_slippage_bps,
      s.book_can_absorb_pct,
      s.book_fully_absorbs,
      s.book_levels,
    ]).toEqual([null, null, null, null, null]);
    // The resting rule still works from the ticker's price.
    expect(s.can_rest_now).toBe(5);
  });

  it("a book with asks only counts as no book", () => {
    const result = previewGrid(
      solConfig(),
      solMarket({
        book: { bids: [], asks: [["110.3", "1"]] },
        ticker: { mid: "110.2995", last: null, mark: null },
      }),
    );
    expect(codes(result)).toEqual(["no_book"]);
  });

  it("no price at all: no_price and no_book, nothing rests", () => {
    const result = previewGrid(solConfig(), solMarket({ book: null, ticker: null }));
    expect(result.ref_price).toBeNull();
    expect(result.in_range).toBeNull();
    expect(codes(result)).toEqual(["no_price", "no_book"]);
    expect(issueOf(result, "no_price")?.message).toBe(
      "There is no current price for SOL-PERP yet, so the preview cannot place anything against the market.",
    );
    expect(result.stats.can_rest_now).toBe(0);
  });

  it("bids but no reference price: the walk runs, but the slippage needs a price", () => {
    const result = previewGrid(
      solConfig(),
      solMarket({ book: { bids: [["110.299", "100"]], asks: [] }, ticker: null }),
    );
    expect(result.stats.exit_price).toBe("110.299");
    expect(result.stats.exit_slippage_bps).toBeNull();
    expect(codes(result)).toEqual(["no_price"]);
  });

  it("a position of 0 (every size 0) shows no exit stats", () => {
    const config: GridConfig = {
      ...solConfig({ venue: "binance", symbol: "BTC-PERP" }),
      range: { min_price: "60000", max_price: "61000" },
    };
    const market: MarketContext = {
      ...solMarket(),
      meta: BINANCE_BTC_META,
      book: { bids: [["60500", "1"]], asks: [["60501", "1"]] },
    };
    const result = previewGrid(config, market);
    expect(result.stats.position_if_filled).toBe("0");
    expect(result.stats.avg_cost_if_filled).toBeNull();
    expect(result.stats.exit_price).toBeNull();
    expect(result.stats.book_levels).toBeNull();
    expect(codes(result)).not.toContain("no_book");
  });
});

describe("timing (logged, not asserted)", () => {
  it("measures buildLadder for 12 and 500 rungs, and previewFromLadder for 500", () => {
    const config = (rungs: number) => sol({ rungs, range: ["100", "120"], total: "100000" });
    const time = (run: () => unknown): number => {
      const start = performance.now();
      run();
      return performance.now() - start;
    };
    time(() => buildLadder(config(12), SOL_META, 30, "0")); // warm up
    const small = time(() => buildLadder(config(12), SOL_META, 30, "0"));
    const large = time(() => buildLadder(config(500), SOL_META, 30, "0"));
    const ladder = buildLadder(config(500), SOL_META, 30, "0");
    const market = solMarket();
    const cheap = time(() => previewFromLadder(ladder, market.book, market.ticker));
    console.info(
      `buildLadder: 12 rungs ${small.toFixed(1)} ms, 500 rungs ${large.toFixed(1)} ms; ` +
        `previewFromLadder: 500 rungs ${cheap.toFixed(1)} ms`,
    );
    expect(large).toBeGreaterThan(0);
  });
});
