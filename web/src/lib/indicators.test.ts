import { describe, expect, it } from "vitest";
import { ema, rsi } from "./indicators";

describe("ema", () => {
  it("is null until it has `period` values, then seeds with the simple average", () => {
    const out = ema([1, 2, 3, 4, 5], 3);
    expect(out.slice(0, 2)).toEqual([null, null]);
    expect(out[2]).toBe(2); // (1 + 2 + 3) / 3
    // k = 2 / (3 + 1) = 0.5: 2 + 0.5 * (4 - 2) = 3, then 3 + 0.5 * (5 - 3) = 4
    expect(out[3]).toBe(3);
    expect(out[4]).toBe(4);
  });

  it("matches a hand-computed series with k = 2 / 11 (period 10)", () => {
    const values = [22.27, 22.19, 22.08, 22.17, 22.18, 22.13, 22.23, 22.43, 22.24, 22.29, 22.15];
    const out = ema(values, 10);
    const seed = values.slice(0, 10).reduce((a, b) => a + b, 0) / 10;
    expect(out[9]).toBeCloseTo(seed, 12);
    expect(out[9]).toBeCloseTo(22.221, 3);
    expect(out[10]).toBeCloseTo(seed + (2 / 11) * (22.15 - seed), 12);
  });

  it("returns all nulls when there are fewer values than the period", () => {
    expect(ema([1, 2], 3)).toEqual([null, null]);
    expect(ema([], 20)).toEqual([]);
  });

  it("period 1 is the values themselves", () => {
    expect(ema([5, 7, 9], 1)).toEqual([5, 7, 9]);
  });

  it("refuses a bad period", () => {
    expect(() => ema([1], 0)).toThrow(RangeError);
    expect(() => ema([1], 2.5)).toThrow(RangeError);
  });
});

describe("rsi", () => {
  it("is null for the first `period` points", () => {
    const out = rsi([1, 2, 3, 4, 5, 6], 3);
    expect(out.slice(0, 3)).toEqual([null, null, null]);
    expect(out[3]).not.toBeNull();
  });

  it("is 100 on a series that only rises, and on a flat series (average loss 0)", () => {
    expect(rsi([1, 2, 3, 4, 5], 3).slice(3)).toEqual([100, 100]);
    expect(rsi([7, 7, 7, 7, 7, 7], 3).slice(3)).toEqual([100, 100, 100]);
  });

  it("is 0 on a series that only falls", () => {
    expect(rsi([5, 4, 3, 2, 1], 3).slice(3)).toEqual([0, 0]);
  });

  it("uses Wilder's smoothing after the first average", () => {
    // changes: +1, -1, +2, -2 with period 2
    const out = rsi([10, 11, 10, 12, 10], 2);
    // first averages (changes +1, -1): gain 0.5, loss 0.5 -> RSI 50
    expect(out[2]).toBe(50);
    // next change +2: gain (0.5 * 1 + 2) / 2 = 1.25, loss (0.5 * 1 + 0) / 2 = 0.25 -> RS 5
    expect(out[3]).toBeCloseTo(100 - 100 / 6, 12);
    // next change -2: gain 1.25 / 2 = 0.625, loss (0.25 + 2) / 2 = 1.125
    expect(out[4]).toBeCloseTo(100 - 100 / (1 + 0.625 / 1.125), 12);
  });

  it("returns all nulls for an input no longer than the period", () => {
    expect(rsi([1, 2, 3])).toEqual([null, null, null]);
    expect(rsi([1, 2, 3], 3)).toEqual([null, null, null]);
    expect(rsi([])).toEqual([]);
  });

  it("defaults to period 14", () => {
    const values = Array.from({ length: 16 }, (_, i) => i);
    const out = rsi(values);
    expect(out.slice(0, 14).every((v) => v === null)).toBe(true);
    expect(out[14]).toBe(100);
  });

  it("refuses a bad period", () => {
    expect(() => rsi([1, 2], 0)).toThrow(RangeError);
  });
});
