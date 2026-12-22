import { describe, expect, it } from "vitest";

import { canon, GD } from "./decimal";
import { pctFrom, priceFromChart, priceStep, rangePreset, roundPrice } from "./prices";
import { HL_BTC_META, SOL_META } from "./testFixtures";
import type { MarketMetaInput } from "./types";

const round = (
  price: string,
  tick: string,
  mode: "down" | "up" | "nearest",
  sig: number | null = null,
) => canon(roundPrice(new GD(price), new GD(tick), sig, mode));

describe("roundPrice: Part 2 §8.12's acceptance table", () => {
  // price, tick, down (passive buy), up (passive sell), nearest
  it.each([
    ["110.299", "0.01", "110.29", "110.3", "110.3"],
    ["3.67825", "0.0001", "3.6782", "3.6783", "3.6783"],
    ["110.25", "0.5", "110", "110.5", "110.5"],
    ["82626.35", "1", "82626", "82627", "82626"],
    ["0.123456785", "0.00000001", "0.12345678", "0.12345679", "0.12345679"],
    ["110.30", "0.01", "110.3", "110.3", "110.3"],
  ])("%s on tick %s", (price, tick, down, up, nearest) => {
    expect(round(price, tick, "down")).toBe(down);
    expect(round(price, tick, "up")).toBe(up);
    expect(round(price, tick, "nearest")).toBe(nearest);
  });

  it("the exact-division regression row: fifty 9s on a 0.5 tick never round the wrong way", () => {
    const p = new GD(100).div(3).times(3); // 99.999...9 with fifty 9s
    expect(p.toFixed()).toBe("99." + "9".repeat(48));
    const tick = new GD("0.5");
    expect(canon(roundPrice(p, tick, null, "down"))).toBe("99.5");
    expect(canon(roundPrice(p, tick, null, "up"))).toBe("100");
    expect(canon(roundPrice(p, tick, null, "nearest"))).toBe("100");
  });

  it("nearest rounds an exact half step up, and just under half down", () => {
    expect(round("110.005", "0.01", "nearest")).toBe("110.01");
    expect(round("110.00499999999999999999999999999999999999999999", "0.01", "nearest")).toBe(
      "110",
    );
    expect(round("0.75", "0.5", "nearest")).toBe("1");
  });

  it("a price below one step rounds down to 0 (the caller stops the ladder)", () => {
    expect(round("0.0004", "0.001", "down")).toBe("0");
    expect(round("0.0004", "0.001", "up")).toBe("0.001");
  });

  it("refuses a price of 0 or below", () => {
    expect(() => roundPrice(new GD(0), new GD("0.01"), null, "down")).toThrow(RangeError);
    expect(() => roundPrice(new GD(-1), new GD("0.01"), null, "down")).toThrow(RangeError);
  });
});

describe("roundPrice: significant figures (Hyperliquid)", () => {
  it.each([
    ["1234.5", "0.1"],
    ["0.001234", "0.000001"],
    ["123456", "1"],
    ["9999.9", "0.1"],
    ["10000", "1"],
    ["0.0123", "0.000001"],
    ["1.2345", "0.0001"],
  ])("the step at %s with tick 0.000001 and 5 figures is %s", (price, step) => {
    expect(canon(priceStep(new GD(price), new GD("0.000001"), 5))).toBe(step);
  });

  it("the step is the tick when the venue has no significant-figure limit", () => {
    expect(canon(priceStep(new GD("123456.7"), new GD("0.001"), null))).toBe("0.001");
  });

  it("is never finer than the tick", () => {
    expect(canon(priceStep(new GD("1.2345"), new GD("0.1"), 5))).toBe("0.1");
  });

  it("rounds across a power of ten", () => {
    expect(round("99999.7", "0.000001", "up", 5)).toBe("100000");
    expect(round("82626.37", "0.000001", "down", 5)).toBe("82626");
    expect(round("9999.95", "0.1", "down", 5)).toBe("9999.9");
    expect(round("9999.95", "0.1", "up", 5)).toBe("10000");
    expect(round("10000.5", "0.1", "down", 5)).toBe("10000");
    expect(round("10000.5", "0.1", "up", 5)).toBe("10001");
    expect(round("0.0123456", "0.000001", "down", 5)).toBe("0.012345");
    expect(round("0.0123456", "0.000001", "nearest", 5)).toBe("0.012346");
  });
});

describe("rangePreset", () => {
  it("is ±pct around the price: the bottom rounds down, the top up", () => {
    // 110.2995 × 0.95 = 104.784525 -> 104.784; 110.2995 × 1.05 = 115.814475 -> 115.815
    expect(rangePreset("110.2995", 5, SOL_META)).toEqual({
      min_price: "104.784",
      max_price: "115.815",
    });
    expect(rangePreset("110.2995", 2, SOL_META)).toEqual({
      min_price: "108.093",
      max_price: "112.506",
    });
    expect(rangePreset("110.2995", 10, SOL_META)).toEqual({
      min_price: "99.269",
      max_price: "121.33",
    });
    expect(rangePreset("110.2995", 20, SOL_META)).toEqual({
      min_price: "88.239",
      max_price: "132.36",
    });
  });

  it("uses the significant-figure step on Hyperliquid", () => {
    // 10000 × 0.95 = 9500 and 10000 × 1.05 = 10500 are on their steps already.
    expect(rangePreset("10000", 5, HL_BTC_META)).toEqual({ min_price: "9500", max_price: "10500" });
    // 9999.95 × 1.05 = 10499.9475 -> up on a step of 1: 10500
    expect(rangePreset("9999.95", 5, HL_BTC_META).max_price).toBe("10500");
  });
});

describe("pctFrom", () => {
  it.each([
    ["117.776", "110.2995", "+6.8"],
    ["104.15", "110.2995", "-5.6"],
    ["110.2995", "110.2995", "0"],
    ["110.3", "110.2995", "0"],
    ["110.25", "110.2995", "0"],
    ["220.599", "110.2995", "+100"],
  ])("%s from %s is %s", (price, ref, expected) => {
    expect(pctFrom(price, ref)).toBe(expected);
  });
});

describe("priceFromChart", () => {
  it("rounds a chart price to the nearest step", () => {
    expect(priceFromChart(110.29951, SOL_META)).toBe("110.3");
    expect(priceFromChart(110.2994, SOL_META)).toBe("110.299");
    expect(priceFromChart(104.15, SOL_META)).toBe("104.15");
    expect(priceFromChart(10000.4, HL_BTC_META)).toBe("10000");
    expect(priceFromChart(9999.94, HL_BTC_META)).toBe("9999.9");
  });

  it("drops float noise beyond 15 significant digits", () => {
    // 0.1 + 0.2 is 0.30000000000000004 as a double.
    const meta: MarketMetaInput = { ...SOL_META, tick_size: "0.00000000000000001" };
    expect(priceFromChart(0.1 + 0.2, meta)).toBe("0.3");
  });

  it("works for tiny prices that a double prints with an exponent", () => {
    const meta: MarketMetaInput = { ...SOL_META, tick_size: "0.0000000001" };
    expect(priceFromChart(1.23e-7, meta)).toBe("0.000000123");
  });

  it.each([0, -1, Number.NaN, Number.POSITIVE_INFINITY, 0.0004])(
    "returns null for %s (no price)",
    (n) => {
      expect(priceFromChart(n, SOL_META)).toBeNull();
    },
  );
});
