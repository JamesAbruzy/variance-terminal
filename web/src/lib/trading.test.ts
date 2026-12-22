import { describe, expect, it } from "vitest";
import { makeOrder, makeReconciliation } from "../test/fixtures";
import {
  budgetText,
  gridLabel,
  gridsLabel,
  orderTags,
  plain,
  purposeWord,
  sortMismatches,
  stateWord,
  usd2,
} from "./trading";

describe("trading display helpers", () => {
  it("names purposes and states readably", () => {
    expect(purposeWord("bid")).toBe("bid");
    expect(purposeWord("take_profit")).toBe("take-profit");
    expect(purposeWord("stop_exit")).toBe("stop exit");
    expect(purposeWord(null)).toBe("—");
    expect(stateWord("partially_filled")).toBe("partially filled");
    expect(stateWord("resting")).toBe("resting");
  });

  it("tags orders whose outcome is unknown or whose cancel is under way", () => {
    expect(orderTags(makeOrder())).toEqual([]);
    expect(orderTags(makeOrder({ unknown_outcome: true }))).toEqual(["unknown outcome"]);
    expect(orderTags(makeOrder({ unknown_outcome: true, cancel_requested: true }))).toEqual([
      "unknown outcome",
      "cancelling",
    ]);
  });

  it("names grids", () => {
    expect(gridLabel(3)).toBe("Grid 3");
    expect(gridLabel(null)).toBe("—");
    expect(gridsLabel([3, 4])).toBe("Grid 3, Grid 4");
    expect(gridsLabel([])).toBe("—");
  });

  it("shows the engine's decimals exactly, money with cents", () => {
    expect(plain("10003.210")).toBe("10,003.210"); // never rounded or trimmed
    expect(plain("0.00000123")).toBe("0.00000123");
    expect(plain(null)).toBe("—");
    expect(plain("1e-8")).toBe("—"); // not a plain decimal: never guessed
    expect(usd2("3.21")).toBe("$3.21");
    expect(usd2("-0.0124")).toBe("-$0.01");
    expect(usd2(null)).toBe("—");
  });

  it("shows an order budget per window", () => {
    expect(budgetText({ limit: 60, remaining: 58, window_seconds: 60 })).toBe("58/60 per min");
    expect(budgetText({ limit: 100, remaining: 99, window_seconds: 10 })).toBe("99/100 per 10 s");
    expect(budgetText(null)).toBe("—");
  });

  it("sorts mismatches: open first (errors, warnings, info), newest first, then resolved", () => {
    const base = makeReconciliation().mismatches[0]!;
    const list = [
      {
        ...base,
        id: 1,
        severity: "info" as const,
        resolved_at: null,
        created_at: "2026-10-11T12:00:01Z",
      },
      {
        ...base,
        id: 2,
        severity: "error" as const,
        resolved_at: "2026-10-11T12:00:09Z",
        created_at: "2026-10-11T12:00:08Z",
      },
      {
        ...base,
        id: 3,
        severity: "warning" as const,
        resolved_at: null,
        created_at: "2026-10-11T12:00:02Z",
      },
      {
        ...base,
        id: 4,
        severity: "error" as const,
        resolved_at: null,
        created_at: "2026-10-11T12:00:03Z",
      },
      {
        ...base,
        id: 5,
        severity: "error" as const,
        resolved_at: null,
        created_at: "2026-10-11T12:00:05Z",
      },
      {
        ...base,
        id: 6,
        severity: "info" as const,
        resolved_at: "2026-10-11T12:00:07Z",
        created_at: "2026-10-11T12:00:06Z",
      },
    ];
    expect(sortMismatches(list).map((m) => m.id)).toEqual([5, 4, 3, 1, 2, 6]);
  });
});
