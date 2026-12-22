import { describe, expect, it } from "vitest";
import {
  formatAgo,
  formatBps,
  formatClockUtc,
  formatDateTimeUtc,
  formatDecimal,
  formatLatency,
  formatPrice,
  formatUsd,
  fullTimeUtc,
} from "./format";

describe("formatUsd", () => {
  it.each([
    [1619, undefined, "$1,619"],
    [42.5, { decimals: 2 }, "$42.50"],
    [-81, undefined, "-$81"],
    [1.1e9, { compact: true }, "$1.1B"],
    [24.8e6, { compact: true }, "$24.8M"],
    [6e6, { compact: true }, "$6M"],
    [950, { compact: true }, "$950"],
    [null, undefined, "—"],
  ] as const)("formatUsd(%s, %o) -> %s", (value, opts, expected) => {
    expect(formatUsd(value, opts)).toBe(expected);
  });

  it("handles strings, empty values and edge cases", () => {
    expect(formatUsd("1619.4")).toBe("$1,619");
    expect(formatUsd(undefined)).toBe("—");
    expect(formatUsd("")).toBe("—");
    expect(formatUsd("not a number")).toBe("—");
    expect(formatUsd(-0.2)).toBe("$0"); // rounds to zero: no "-$0"
    expect(formatUsd(-24.8e6, { compact: true })).toBe("-$24.8M");
    expect(formatUsd(1500, { compact: true })).toBe("$1.5K");
    expect(formatUsd(999_960, { compact: true })).toBe("$1M"); // not "$1,000K"
  });
});

describe("formatBps", () => {
  it.each([
    [10, 0, "10 bps"],
    [0.2, 1, "0.2 bps"],
    [-5, 0, "-5 bps"],
    [null, 0, "—"],
  ] as const)("formatBps(%s, %s) -> %s", (value, decimals, expected) => {
    expect(formatBps(value, decimals)).toBe(expected);
  });

  it("defaults to 0 decimals and accepts strings", () => {
    expect(formatBps(10)).toBe("10 bps");
    expect(formatBps("12.6")).toBe("13 bps");
    expect(formatBps("")).toBe("—");
  });
});

describe("formatPrice", () => {
  it.each([
    ["82626.35", undefined, "82,626.35"],
    ["0.00000123", undefined, "0.00000123"],
    ["110.30", undefined, "110.30"],
    ["-1234.5", undefined, "-1,234.5"],
    [110.299, 2, "110.30"],
    [null, undefined, "—"],
  ] as const)("formatPrice(%s, %s) -> %s", (value, decimals, expected) => {
    expect(formatPrice(value, decimals)).toBe(expected);
  });

  it("keeps every digit of a Decimal string (no float round trip)", () => {
    // As a float this would print as 0.12345678901234568.
    expect(formatPrice("0.123456789012345678")).toBe("0.123456789012345678");
    expect(formatPrice("1234567")).toBe("1,234,567");
  });

  it("formats numbers with up to 8 trimmed decimals", () => {
    expect(formatPrice(82626.35)).toBe("82,626.35");
    expect(formatPrice(0.000000123)).toBe("0.00000012");
    expect(formatPrice(5)).toBe("5");
  });

  it("returns a dash for empty or invalid values", () => {
    expect(formatPrice(undefined)).toBe("—");
    expect(formatPrice("")).toBe("—");
    expect(formatPrice("abc")).toBe("—");
  });
});

describe("formatDecimal", () => {
  it.each([
    ["86.2", 3, "86.200"],
    ["83034.33500000", 2, "83,034.335"],
    ["83034.33000000", 2, "83,034.33"],
    ["1234567.5", 0, "1,234,567.5"],
    ["0.4", 2, "0.40"],
    ["-1234.5", 2, "-1,234.50"],
  ] as const)("formatDecimal(%s, %s) -> %s", (value, decimals, expected) => {
    expect(formatDecimal(value, decimals)).toBe(expected);
  });

  it("shows the value as given when the precision is unknown or the value is not plain", () => {
    expect(formatDecimal("110.30", null)).toBe("110.30");
    expect(formatDecimal("110.30", undefined)).toBe("110.30");
    expect(formatDecimal("1e-8", 2)).toBe(formatPrice("1e-8")); // not padded: formatPrice's answer
  });

  it("returns a dash for a missing value", () => {
    expect(formatDecimal(null, 2)).toBe("—");
    expect(formatDecimal(undefined, 2)).toBe("—");
    expect(formatDecimal("", 2)).toBe("—");
  });
});

describe("formatAgo", () => {
  it.each([
    [0, "<1s ago"],
    [999, "<1s ago"],
    [2500, "2s ago"],
    [61000, "1m ago"],
    [7200000, "2h ago"],
    [-50, "<1s ago"],
    [null, "—"],
  ] as const)("formatAgo(%s) -> %s", (age, expected) => {
    expect(formatAgo(age)).toBe(expected);
  });

  it("switches to days after 24 hours", () => {
    expect(formatAgo(3 * 24 * 3600 * 1000 + 5)).toBe("3d ago");
    expect(formatAgo(59_999)).toBe("59s ago");
  });
});

describe("formatLatency", () => {
  it.each([
    [0, "0.0s"],
    [40, "0.0s"],
    [120, "0.1s"],
    [1234, "1.2s"],
    [null, "n/c"],
  ] as const)("formatLatency(%s) -> %s", (ms, expected) => {
    expect(formatLatency(ms)).toBe(expected);
  });
});

describe("formatClockUtc", () => {
  it("prints the UTC time of day, whatever the browser's time zone", () => {
    expect(formatClockUtc("2026-10-10T12:00:01.119Z")).toBe("12:00:01");
    expect(formatClockUtc("2026-10-10T23:59:59Z")).toBe("23:59:59");
    expect(formatClockUtc("2026-10-10T14:00:01.000+02:00")).toBe("12:00:01");
  });

  it("returns — for a missing or unreadable time", () => {
    expect(formatClockUtc(null)).toBe("—");
    expect(formatClockUtc("")).toBe("—");
    expect(formatClockUtc("yesterday")).toBe("—");
  });
});

// Phase 4 review: open orders and fills showed only a clock time, so an order placed yesterday at
// 14:02 looked like one placed today at 14:02.
describe("formatDateTimeUtc", () => {
  const NOW = "2026-10-17T09:30:00.000Z";

  it("prints only the clock for a time on the same UTC day as now", () => {
    expect(formatDateTimeUtc("2026-10-17T14:02:05.123Z", NOW)).toBe("14:02:05");
    expect(formatDateTimeUtc("2026-10-17T00:00:00.000Z", NOW)).toBe("00:00:00");
    // Another offset, the same UTC day.
    expect(formatDateTimeUtc("2026-10-17T01:00:00.000+01:00", NOW)).toBe("00:00:00");
  });

  it("adds the month and day for another day of the same year", () => {
    expect(formatDateTimeUtc("2026-10-16T14:02:05.000Z", NOW)).toBe("10-16 14:02:05");
    // One second before the UTC midnight of today is yesterday.
    expect(formatDateTimeUtc("2026-10-16T23:59:59.999Z", NOW)).toBe("10-16 23:59:59");
    expect(formatDateTimeUtc("2026-01-01T00:00:00.000Z", NOW)).toBe("01-01 00:00:00");
    // A time after now (a browser clock behind the engine's) still gets its date.
    expect(formatDateTimeUtc("2026-10-18T00:00:01.000Z", NOW)).toBe("10-18 00:00:01");
  });

  it("prints the full date for another year", () => {
    expect(formatDateTimeUtc("2025-12-31T23:59:59.000Z", NOW)).toBe("2025-12-31 23:59:59");
    expect(formatDateTimeUtc("2027-10-17T14:02:05.000Z", NOW)).toBe("2027-10-17 14:02:05");
  });

  it("takes now as ms too, and prints the full date when now is missing or unreadable", () => {
    expect(formatDateTimeUtc("2026-10-17T14:02:05.000Z", Date.parse(NOW))).toBe("14:02:05");
    for (const now of [null, undefined, "", "soon", Number.NaN, 1e20]) {
      expect(formatDateTimeUtc("2026-10-17T14:02:05.000Z", now)).toBe("2026-10-17 14:02:05");
    }
  });

  it("returns — for a missing or unreadable time", () => {
    expect(formatDateTimeUtc(null, NOW)).toBe("—");
    expect(formatDateTimeUtc(undefined, NOW)).toBe("—");
    expect(formatDateTimeUtc("", NOW)).toBe("—");
    expect(formatDateTimeUtc("yesterday", NOW)).toBe("—");
  });
});

describe("fullTimeUtc", () => {
  it("gives the full UTC time for a title, or nothing", () => {
    expect(fullTimeUtc("2026-10-16T14:02:05.123Z")).toBe("2026-10-16T14:02:05.123Z");
    expect(fullTimeUtc("2026-10-16T16:02:05.123+02:00")).toBe("2026-10-16T14:02:05.123Z");
    expect(fullTimeUtc(null)).toBeUndefined();
    expect(fullTimeUtc("yesterday")).toBeUndefined();
  });
});
