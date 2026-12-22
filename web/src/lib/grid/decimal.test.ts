import Decimal from "decimal.js";
import { describe, expect, it } from "vitest";

import {
  canon,
  fixed2,
  fixed2Down,
  GD,
  isPlainPositiveDecimal,
  roundForDisplay,
  snap,
  stepDecimals,
} from "./decimal";

describe("GD", () => {
  it("is decimal.js 10.6 configured like the engine's grid context", () => {
    expect(GD.precision).toBe(50);
    expect(GD.rounding).toBe(Decimal.ROUND_HALF_EVEN);
    expect(GD.toExpNeg).toBe(-9e15);
    expect(GD.toExpPos).toBe(9e15);
    expect(GD.minE).toBe(-9e15);
    expect(GD.maxE).toBe(9e15);
    expect(GD.modulo).toBe(Decimal.ROUND_DOWN);
    expect(GD.crypto).toBe(false);
  });

  it("is a clone: the global Decimal keeps its own settings", () => {
    expect(GD).not.toBe(Decimal);
    expect(Decimal.precision).toBe(20);
  });

  it("rounds every operation to 50 significant digits, half-even", () => {
    expect(new GD(1).div(3).toFixed()).toBe("0." + "3".repeat(50));
    expect(new GD(2).div(3).toFixed()).toBe("0." + "6".repeat(49) + "7");
    // 51 digits ending in 5 after an even digit: the tie goes to the even neighbour.
    const tie = new GD("1" + "0".repeat(48) + "25").plus(0);
    expect(tie.toFixed()).toBe("1" + "0".repeat(48) + "20");
  });

  it("builds exactly from strings and integers (never rounded)", () => {
    const long = "1." + "1".repeat(70);
    expect(new GD(long).toFixed()).toBe(long);
    expect(new GD(123456789).toFixed()).toBe("123456789");
  });

  it("never prints an exponent", () => {
    expect(new GD("1e-20").toString()).toBe("0.00000000000000000001");
    expect(new GD("1e+25").toString()).toBe("10000000000000000000000000");
  });
});

describe("canon", () => {
  it.each([
    ["110.670", "110.67"],
    ["500.00", "500"],
    ["0.00000001", "0.00000001"],
    ["1E-8", "0.00000001"],
    ["1e+21", "1000000000000000000000"],
    ["-1.50", "-1.5"],
    ["-0", "0"],
    ["-0.000", "0"],
    ["0", "0"],
  ])("%s -> %s", (input, expected) => {
    expect(canon(new GD(input))).toBe(expected);
  });

  it("prints a negative zero from arithmetic as 0", () => {
    expect(canon(new GD(0).times(-5))).toBe("0");
  });
});

describe("fixed2", () => {
  it.each([
    ["41.6", "41.60"],
    ["200", "200.00"],
    ["41.574928", "41.57"],
    ["0.125", "0.12"],
    ["0.135", "0.14"],
    ["-0.001", "0.00"],
  ])("%s -> %s", (input, expected) => {
    expect(fixed2(new GD(input))).toBe(expected);
  });
});

describe("fixed2Down", () => {
  // Like the engine's fixed2_down: an amount compared with a minimum never rounds up to it.
  it.each([
    ["9.9984", "9.99"],
    ["9.999", "9.99"],
    ["80", "80.00"],
    ["41.574928", "41.57"],
    ["0.005", "0.00"],
    ["-0.001", "0.00"],
  ])("%s -> %s", (input, expected) => {
    expect(fixed2Down(new GD(input))).toBe(expected);
  });
});

describe("stepDecimals", () => {
  it.each([
    ["0.001", 3],
    ["0.0100", 2],
    ["0.5", 1],
    ["1", 0],
    ["10", 0],
    ["0.00000001", 8],
  ])("dp(%s) = %i", (step, expected) => {
    expect(stepDecimals(new GD(step))).toBe(expected);
  });
});

describe("snap (SNAP: 30 significant digits)", () => {
  it("keeps 30 digits, half-even", () => {
    expect(snap(new GD("1." + "2".repeat(29) + "25")).toFixed()).toBe("1." + "2".repeat(29));
    expect(snap(new GD("1." + "2".repeat(28) + "35")).toFixed()).toBe("1." + "2".repeat(28) + "4");
  });

  it("turns exp/ln noise just under a tick back into the exact tick (§7.12)", () => {
    // 1 × exp(ln(15.625) × 2/3) is exactly 6.25, but 50-digit exp and ln give 6.2499...98.
    const noisy = new GD(1).times(new GD("15.625").ln().times(new GD(2).div(3)).exp());
    expect(noisy.lt("6.25")).toBe(true);
    expect(canon(snap(noisy))).toBe("6.25");
  });
});

describe("roundForDisplay", () => {
  it.each([
    ["208.05", 0, "208"],
    ["291.95", 0, "292"],
    ["112.4", 0, "112"],
    ["0.5", 0, "0"],
    ["1.5", 0, "2"],
    ["2.5", 0, "2"],
    ["5", 2, "5.00"],
    ["0.125", 2, "0.12"],
    ["-0.4", 0, "0"],
    ["-1.6", 0, "-2"],
    ["1234567.891", 1, "1234567.9"],
  ])("(%s, %i) -> %s", (value, decimals, expected) => {
    expect(roundForDisplay(value, decimals)).toBe(expected);
  });

  it("refuses a negative or fractional number of decimals", () => {
    expect(() => roundForDisplay("1", -1)).toThrow(RangeError);
    expect(() => roundForDisplay("1", 1.5)).toThrow(RangeError);
  });
});

describe("isPlainPositiveDecimal", () => {
  it.each(["1", "110.30", "0.00000001", "007", "10000000"])("accepts %s", (text) => {
    expect(isPlainPositiveDecimal(text)).toBe(true);
  });

  it.each(["", "0", "0.000", "-1", "+1", "1e3", " 5", "5 ", ".5", "5.", "1,000", "abc", "NaN"])(
    "refuses %j",
    (text) => {
      expect(isPlainPositiveDecimal(text)).toBe(false);
    },
  );
});
