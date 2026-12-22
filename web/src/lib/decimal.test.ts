import { describe, expect, it } from "vitest";
import type { MarketListing } from "../api/types";
import {
  compareDecimal,
  decimalsOf,
  fractionToPercent,
  isPlainDecimal,
  padDecimals,
  pricePrecision,
} from "./decimal";

describe("decimalsOf", () => {
  it("counts the decimals of a step, ignoring trailing zeros", () => {
    expect(decimalsOf("0.0100")).toBe(2);
    expect(decimalsOf("0.01")).toBe(2);
    expect(decimalsOf("1")).toBe(0);
    expect(decimalsOf("10")).toBe(0);
    expect(decimalsOf("1.000")).toBe(0);
    expect(decimalsOf("0.00000001")).toBe(8);
  });

  it("refuses anything that is not a plain decimal (no exponent, no separators)", () => {
    expect(() => decimalsOf("1e-8")).toThrow(RangeError);
    expect(() => decimalsOf("1,000")).toThrow(RangeError);
    expect(() => decimalsOf("")).toThrow(RangeError);
  });
});

describe("fractionToPercent", () => {
  it("matches the contract examples", () => {
    expect(fractionToPercent("0.0000125", 4)).toBe("0.0013");
    expect(fractionToPercent("-0.0000041462", 4)).toBe("-0.0004");
    expect(fractionToPercent("0", 4)).toBe("0.0000");
  });

  it("rounds half away from zero, on both signs", () => {
    expect(fractionToPercent("0.00000125", 4)).toBe("0.0001"); // 0.000125% -> 0.0001
    expect(fractionToPercent("0.0000015", 4)).toBe("0.0002"); // 0.00015% exactly half -> up
    expect(fractionToPercent("-0.0000015", 4)).toBe("-0.0002"); // and away from zero when negative
    expect(fractionToPercent("0.00000149", 4)).toBe("0.0001");
  });

  it("never prints a negative zero", () => {
    expect(fractionToPercent("-0.0000001", 4)).toBe("0.0000");
    expect(fractionToPercent("-0", 2)).toBe("0.00");
  });

  it("handles whole percents, big values and zero decimals", () => {
    expect(fractionToPercent("0.05", 4)).toBe("5.0000");
    expect(fractionToPercent("1", 2)).toBe("100.00");
    expect(fractionToPercent("-0.0125", 0)).toBe("-1");
    expect(fractionToPercent("0.000096", 4)).toBe("0.0096");
    // Many digits, beyond what a float holds exactly: still exact.
    expect(fractionToPercent("0.123456789012345678901", 18)).toBe("12.345678901234567890");
  });

  it("refuses a bad decimals count", () => {
    expect(() => fractionToPercent("0.1", -1)).toThrow(RangeError);
    expect(() => fractionToPercent("0.1", 1.5)).toThrow(RangeError);
  });
});

describe("compareDecimal", () => {
  it("compares exactly, whatever the number of decimals", () => {
    expect(compareDecimal("109.66", "109.660")).toBe(0);
    expect(compareDecimal("109.66", "109.661")).toBe(-1);
    expect(compareDecimal("2", "10")).toBe(-1);
    expect(compareDecimal("10", "2")).toBe(1);
    expect(compareDecimal("-1", "0")).toBe(-1);
    expect(compareDecimal("-0.5", "-0.25")).toBe(-1);
    expect(compareDecimal("0", "-0")).toBe(0);
    // Floats would call these equal: 2^53 + 1 vs 2^53.
    expect(compareDecimal("9007199254740993", "9007199254740992")).toBe(1);
  });
});

describe("pricePrecision", () => {
  const market = (tick: string, sigFigs: number | null): MarketListing => ({
    venue: "hyperliquid",
    symbol: "BTC-PERP",
    venue_symbol: "BTC",
    market_type: "perp",
    base: "BTC",
    quote: "USDC",
    tick_size: tick,
    lot_size: "0.00001",
    min_size: "0.00001",
    min_notional: "10",
    max_leverage: "40",
    maker_fee: null,
    taker_fee: null,
    max_price_sig_figs: sigFigs,
    asset: "BTC",
    asset_note: null,
  });

  it("uses the tick's decimals when there is no significant-figure rule", () => {
    expect(pricePrecision(market("0.0100", null), "109.67")).toBe(2);
    expect(pricePrecision(market("0.1", null), null)).toBe(1);
  });

  it("reduces the decimals to fit the significant-figure limit", () => {
    expect(pricePrecision(market("0.1", 5), "82794")).toBe(0); // 5 digits before the point
    expect(pricePrecision(market("0.001", 5), "109.675")).toBe(2); // 3 digits -> 2 decimals
    expect(pricePrecision(market("0.01", 5), "3.67")).toBe(2); // capped by the tick
    expect(pricePrecision(market("0.1", 5), "123456")).toBe(0); // never negative
  });

  it("does not count the leading zero of a sub-1 price", () => {
    expect(pricePrecision(market("0.000001", 5), "0.012345")).toBe(5);
  });

  it("falls back to the tick when the reference price is unknown", () => {
    expect(pricePrecision(market("0.001", 5), null)).toBe(3);
  });
});

describe("isPlainDecimal", () => {
  it("accepts plain decimals only", () => {
    for (const ok of ["109.66", "-0.5", "3", "+1.0", " 2.5 "])
      expect(isPlainDecimal(ok)).toBe(true);
    for (const bad of ["1e-8", "1,000", "", ".5", "abc", "NaN"]) {
      expect(isPlainDecimal(bad)).toBe(false);
    }
  });
});

describe("padDecimals", () => {
  it.each([
    // Hyperliquid spot book (3 decimals at this price): ragged venue strings line up.
    ["86.2", 3, "86.200"],
    ["86.19", 3, "86.190"],
    ["86.208", 3, "86.208"],
    // Binance spot sends 8 decimals: trailing zeros past the tick's 2 decimals go.
    ["83034.33000000", 2, "83034.33"],
    // A mid half-way between two ticks keeps its extra digit: never rounded.
    ["83034.33500000", 2, "83034.335"],
    ["1.00082500", 4, "1.000825"],
    // Sizes padded to the lot's decimals.
    ["0.4", 2, "0.40"],
    ["19.35", 2, "19.35"],
    ["5", 2, "5.00"],
    ["0.40", 0, "0.4"],
    ["12.000", 0, "12"],
    ["-1.5", 2, "-1.50"],
  ] as const)("padDecimals(%s, %s) -> %s", (value, decimals, expected) => {
    expect(padDecimals(value, decimals)).toBe(expected);
  });

  it("never prints a negative zero", () => {
    expect(padDecimals("-0.000", 2)).toBe("0.00");
    expect(padDecimals("-0", 0)).toBe("0");
  });

  it("keeps every digit, beyond what a float could hold", () => {
    expect(padDecimals("0.123456789012345678900", 2)).toBe("0.1234567890123456789");
  });

  it("refuses a bad decimals count or a value that is not a plain decimal", () => {
    expect(() => padDecimals("1.5", -1)).toThrow(RangeError);
    expect(() => padDecimals("1.5", 1.5)).toThrow(RangeError);
    expect(() => padDecimals("1e-8", 2)).toThrow(RangeError);
  });
});
