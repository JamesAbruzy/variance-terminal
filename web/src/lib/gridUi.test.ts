import { describe, expect, it } from "vitest";
import type { GridConfig, Issue, PreviewResult } from "../api/types";
import { BTC_DYNAMIC_CONFIG, LIT_BIN_CONFIG, SOL_GRID_CONFIG } from "../test/fixtures";
import {
  GRID_STATUSES,
  adaptationReadout,
  capitalSplitLegend,
  decimalFromText,
  displayPrice,
  displayUsd,
  engineFieldErrors,
  firstDifference,
  gridTypeText,
  groupIssues,
  indicatorChips,
  intFromText,
  placementReadout,
  statusTone,
  summaryHeadline,
  summaryTags,
  weightingReadout,
  withUnit,
} from "./gridUi";

const issue = (code: string, severity: Issue["severity"], rung: number | null, message = code) =>
  ({ code, severity, field: "capital", rung, message }) as Issue;

/** Just enough of a preview for the summary tags: the ladder's rung count and order cap. */
const previewWith = (rungs: number, restCap: number | null) =>
  ({ ladder: { rungs, rest_cap: restCap } }) as unknown as PreviewResult;

describe("statuses", () => {
  it("lists the 13 statuses most serious first, each with its sentence", () => {
    expect(GRID_STATUSES.map((s) => s.status)).toEqual([
      "error",
      "stop_loss_hit",
      "reconcile_mismatch",
      "venue_down",
      "rate_limited",
      "stopping",
      "max_position",
      "out_of_range",
      "paused_by_signal",
      "rebalancing",
      "running",
      "disarmed",
      "stopped",
    ]);
    expect(GRID_STATUSES.every((s) => s.meaning.endsWith("."))).toBe(true);
  });

  // Phase 4 review: the legend said a stop_loss_hit grid "closed its position". A stop that
  // fires while DISARMED cancels the orders but holds everything until the next arm sells it.
  it("stop_loss_hit says the sale waits for the arm while DISARMED, and how to cancel it", () => {
    const meaning = GRID_STATUSES.find((s) => s.status === "stop_loss_hit")!.meaning;
    expect(meaning).toBe(
      "The stop loss fired: the grid cancels its orders and sells what it holds (while DISARMED the sale waits for the arm; switch the grid off to cancel it); it then stays off until you switch it on again.",
    );
    expect(meaning).not.toMatch(/closed its position/);
  });

  // Phase 4 review: an ERROR grid stays ON, keeps its take-profits and keeps checking its stop;
  // "Stopped by an error" read as no orders and no fills.
  it("error says the take-profits keep resting and the stop loss is still checked", () => {
    const meaning = GRID_STATUSES.find((s) => s.status === "error")!.meaning;
    expect(meaning).toBe(
      "An error it could not recover from: its bids are cancelled and nothing new is placed, but its take-profits keep resting and its stop loss is still checked; open the grid to see why, and switch it off and on to retry.",
    );
    expect(meaning).not.toMatch(/^Stopped/);
  });

  it("colours them danger, warning, ok or muted", () => {
    const tones = GRID_STATUSES.map((s) => statusTone(s.status));
    expect(tones).toEqual([
      "danger",
      "danger",
      "danger",
      "warn",
      "warn",
      "warn",
      "warn",
      "warn",
      "warn",
      "ok",
      "ok",
      "neutral",
      "neutral",
    ]);
  });
});

describe("display rules", () => {
  it("shows USD as whole dollars, half-even, with separators; never through a float", () => {
    expect(displayUsd("208.05")).toBe("$208");
    expect(displayUsd("291.95")).toBe("$292");
    expect(displayUsd("2900")).toBe("$2,900");
    expect(displayUsd("0.5")).toBe("$0"); // half-even
    expect(displayUsd("1.5")).toBe("$2");
    expect(displayUsd("10000000")).toBe("$10,000,000");
    // 2^53 + 1 survives (a float would print ...992).
    expect(displayUsd("9007199254740993")).toBe("$9,007,199,254,740,993");
    expect(displayUsd(null)).toBe("—");
    expect(displayUsd("abc")).toBe("—");
  });

  it("pads prices to the tick's decimals, never rounding", () => {
    expect(displayPrice("110.3", "0.001")).toBe("110.300");
    expect(displayPrice("110.2995", "0.001")).toBe("110.2995");
    expect(displayPrice("60581", "0.1")).toBe("60,581.0");
    expect(displayPrice(null, "0.1")).toBe("—");
    expect(displayPrice("1.5", null)).toBe("1.5");
  });

  it("adds a unit to a value, or shows —", () => {
    expect(withUnit("112.4", " bps")).toBe("112.4 bps");
    expect(withUnit("100", "%")).toBe("100%");
    expect(withUnit(null, " bps")).toBe("—");
  });

  it("shows the split bar's legend in whole dollars that add up", () => {
    // The worked example: rounding each on its own happens to add up already.
    expect(capitalSplitLegend("208.05", "291.95", "500")).toEqual({
      resting: "$208",
      waiting: "$292",
      total: "$500",
    });
    // Rounded one by one these read $7,132 + $49,627 next to a $56,758 total.
    expect(capitalSplitLegend("7131.6", "49626.53", "56758.13")).toEqual({
      resting: "$7,132",
      waiting: "$49,626",
      total: "$56,758",
    });
    expect(capitalSplitLegend("212730.7", "3932442.73", "4145173.43")).toEqual({
      resting: "$212,731",
      waiting: "$3,932,442",
      total: "$4,145,173",
    });
    // Nothing resting, everything resting, and a total beyond what a float holds exactly.
    expect(capitalSplitLegend("0", "500", "500")).toEqual({
      resting: "$0",
      waiting: "$500",
      total: "$500",
    });
    expect(capitalSplitLegend("499.5", "0.5", "500")).toEqual({
      resting: "$500",
      waiting: "$0",
      total: "$500",
    });
    expect(capitalSplitLegend("1", "9007199254740992", "9007199254740993")).toEqual({
      resting: "$1",
      waiting: "$9,007,199,254,740,992",
      total: "$9,007,199,254,740,993",
    });
  });

  it("falls back to — for a missing or unreadable split amount", () => {
    expect(capitalSplitLegend(null, null, "500")).toEqual({
      resting: "—",
      waiting: "—",
      total: "$500",
    });
    expect(capitalSplitLegend(null, null, null)).toEqual({
      resting: "—",
      waiting: "—",
      total: "—",
    });
    expect(capitalSplitLegend("208.05", "291.95", "abc")).toEqual({
      resting: "$208",
      waiting: "$292",
      total: "—",
    });
  });
});

describe("the engine's field errors", () => {
  it("turns each location into the editor's dotted path, with the engine's words", () => {
    expect(
      engineFieldErrors([
        { loc: ["body", "config", "total_usd"], msg: "Value error, decimal out of range" },
        { loc: ["body", "config", "range", "min_price"], msg: "too many digits" },
        { loc: ["body", "config", "signals", "indicators", 0, "ema", "fast"], msg: "too small" },
        { loc: ["body", "config"], msg: "a range is required" },
        { loc: ["body", "revision"], msg: "must be at least 1" },
      ]),
    ).toEqual([
      {
        field: "total_usd",
        message: "The engine refused this value: Value error, decimal out of range",
      },
      { field: "range.min_price", message: "The engine refused this value: too many digits" },
      { field: "signals.indicators", message: "The engine refused this value: too small" },
      { field: "config", message: "The engine refused this value: a range is required" },
      { field: "revision", message: "The engine refused this value: must be at least 1" },
    ]);
    expect(engineFieldErrors([])).toEqual([]);
  });
});

describe("the GRID column and the readouts", () => {
  it("names the grid type, a dynamic grid's mode and rebalances, a bin grid's step", () => {
    expect(gridTypeText(SOL_GRID_CONFIG)).toBe("static");
    expect(gridTypeText(BTC_DYNAMIC_CONFIG)).toBe("dynamic · trailing ↻0");
    expect(
      gridTypeText(
        { ...BTC_DYNAMIC_CONFIG, dynamic: { ...BTC_DYNAMIC_CONFIG.dynamic!, mode: "schedule" } },
        3,
      ),
    ).toBe("dynamic · schedule ↻3");
    expect(gridTypeText(LIT_BIN_CONFIG)).toBe("bin · 50 bps");
  });

  it("reads out the sliders", () => {
    expect(placementReadout(0)).toBe("even");
    expect(placementReadout(-40)).toBe("packed low 40%");
    expect(placementReadout(25)).toBe("packed high 25%");
    expect(weightingReadout(0)).toBe("even");
    expect(weightingReadout(-30)).toBe("bottom 30%");
    expect(weightingReadout(30)).toBe("top 30%");
    expect(adaptationReadout(0)).toBe("off");
    expect(adaptationReadout(40)).toBe("40%");
  });

  it("summarises the indicators by what they watch", () => {
    expect(indicatorChips([])).toEqual({ trend: "none", momentum: "none", volatility: "none" });
    expect(
      indicatorChips([
        { kind: "regime", timeframe: null, lookback: 100 },
        { kind: "ema", timeframe: "4h", fast: 21, slow: 50 },
        { kind: "atr", timeframe: null, period: 14 },
      ]),
    ).toEqual({ trend: "EMA + regime", momentum: "none", volatility: "ATR" });
  });
});

describe("the summary chip line", () => {
  it("says rungs, size, take profit and type", () => {
    expect(summaryHeadline(SOL_GRID_CONFIG, 12)).toBe("12 rungs $500 · 10 bps · Static");
    expect(summaryHeadline(LIT_BIN_CONFIG, null)).toBe("— rungs $290 · 35 bps · Bin");
  });

  it("the worked example's tags: signals off and the order cap", () => {
    expect(summaryTags(SOL_GRID_CONFIG, previewWith(12, 8))).toEqual([
      "SIGNALS OFF",
      "8 OF 12 ORDERS",
    ]);
    // No preview yet: no order tag.
    expect(summaryTags(SOL_GRID_CONFIG, null)).toEqual(["SIGNALS OFF"]);
  });

  it("shows the order cap only when it is below the rung count", () => {
    // Lighter Standard's cap of 30 cannot limit a 12-rung grid: "30 OF 12 ORDERS" says nothing.
    expect(summaryTags(SOL_GRID_CONFIG, previewWith(12, 30))).toEqual(["SIGNALS OFF"]);
    expect(summaryTags(SOL_GRID_CONFIG, previewWith(12, 12))).toEqual(["SIGNALS OFF"]);
    expect(summaryTags(SOL_GRID_CONFIG, previewWith(12, 11))).toEqual([
      "SIGNALS OFF",
      "11 OF 12 ORDERS",
    ]);
  });

  it("every tag, in the contract's order", () => {
    const config: GridConfig = {
      ...BTC_DYNAMIC_CONFIG,
      ladder: { rungs: null, spacing: "manual", spacing_bps: "25", placement: 0 },
      capital: { shape: "curve", weighting: -30, concentration: 50 },
      adaptation: { ...BTC_DYNAMIC_CONFIG.adaptation, enabled: true },
      risk: { ...BTC_DYNAMIC_CONFIG.risk, max_position_usd: "2900", stop_loss_bps: "150" },
    };
    expect(summaryTags(config, previewWith(114, 30))).toEqual([
      "SIGNALS 1",
      "MAX POS $2,900",
      "30 OF 114 ORDERS",
      "CURVE",
      "CONCENTRATED 50%",
      "TILT BOTTOM 30%",
      "MANUAL SPACING",
      "STOP 150 BPS",
      "ADAPTIVE",
      "TRAILING",
    ]);
    const packed: GridConfig = {
      ...LIT_BIN_CONFIG,
      ladder: { ...LIT_BIN_CONFIG.ladder, placement: 0 },
      capital: { shape: "bid_ask", weighting: 20, concentration: 0 },
    };
    expect(summaryTags(packed, null)).toEqual([
      "SIGNALS OFF",
      "BID ASK",
      "TILT TOP 20%",
      "BIN 50 BPS",
    ]);
    expect(
      summaryTags(
        { ...SOL_GRID_CONFIG, ladder: { ...SOL_GRID_CONFIG.ladder, placement: -100 } },
        null,
      ),
    ).toContain("PACKED LOW 100%");
    expect(
      summaryTags(
        { ...SOL_GRID_CONFIG, ladder: { ...SOL_GRID_CONFIG.ladder, placement: 35 } },
        null,
      ),
    ).toContain("PACKED HIGH 35%");
    expect(
      summaryTags(
        {
          ...BTC_DYNAMIC_CONFIG,
          dynamic: { ...BTC_DYNAMIC_CONFIG.dynamic!, mode: "rebalance_on_exit" },
        },
        null,
      ),
    ).toContain("REBALANCE ON EXIT");
  });

  it("CONCENTRATED needs a curve or bid-ask shape and a concentration above 0", () => {
    const spot = {
      ...SOL_GRID_CONFIG,
      capital: { shape: "spot" as const, weighting: 0, concentration: 60 },
    };
    expect(summaryTags(spot, null)).toEqual(["SIGNALS OFF"]);
  });
});

describe("groupIssues", () => {
  it("puts errors first and groups several rungs with the same problem", () => {
    const items = groupIssues([
      issue("leverage_unchecked", "warning", null),
      issue("rung_below_min_size", "error", 0),
      issue("rung_below_min_notional", "error", 1),
      issue("rung_below_min_size", "error", 2),
      issue("no_book", "warning", null),
    ]);
    expect(items.map((i) => (i.kind === "single" ? i.issue.code : `group:${i.summary}`))).toEqual([
      "group:2 rungs are below the minimum order size",
      "rung_below_min_notional", // one rung: a single line
      "leverage_unchecked",
      "no_book",
    ]);
    const group = items[0]!;
    expect(group.kind === "group" && group.issues.map((i) => i.rung)).toEqual([0, 2]);
  });

  it("words each grouped kind", () => {
    const of = (code: string) =>
      groupIssues([issue(code, "error", 0), issue(code, "error", 1), issue(code, "error", 2)])[0]!;
    expect(of("rung_below_min_notional")).toMatchObject({
      summary: "3 rungs are below the minimum order value",
    });
    expect(of("rung_prices_collide")).toMatchObject({
      summary: "3 rungs round to the same price as the rung below them",
    });
    expect(groupIssues([])).toEqual([]);
  });
});

describe("firstDifference", () => {
  it("is null for exactly equal results", () => {
    expect(firstDifference({ a: [1, { b: "2" }] }, { a: [1, { b: "2" }] })).toBeNull();
  });

  it("names the first differing path, depth first", () => {
    expect(
      firstDifference(
        { stats: { avg: "110.669", x: 1 }, rungs: [{ price: "1" }] },
        { stats: { avg: "110.670", x: 2 }, rungs: [{ price: "2" }] },
      ),
    ).toEqual({ path: "stats.avg", browser: "110.669", engine: "110.670" });
    expect(
      firstDifference({ rungs: [{ p: "1" }, { p: "2" }] }, { rungs: [{ p: "1" }, { p: "3" }] }),
    ).toMatchObject({ path: "rungs[1].p" });
  });

  it("treats '110.67' and '110.670' as different text (both sides print canonical strings)", () => {
    expect(firstDifference({ v: "110.67" }, { v: "110.670" })?.path).toBe("v");
  });

  it("reports lengths, missing keys and a whole-value mismatch", () => {
    expect(firstDifference({ l: [1, 2] }, { l: [1] })).toEqual({
      path: "l.length",
      browser: 2,
      engine: 1,
    });
    expect(firstDifference({ a: 1 }, { a: 1, extra: true })).toEqual({
      path: "extra",
      browser: undefined,
      engine: true,
    });
    expect(firstDifference(1, "1")?.path).toBe("(whole result)");
    expect(firstDifference(null, null)).toBeNull();
  });
});

describe("input text", () => {
  it("turns integer text into a number, empty into null when allowed, and keeps anything else", () => {
    expect(intFromText("12", false)).toBe(12);
    expect(intFromText(" -40 ", false)).toBe(-40);
    expect(intFromText("", true)).toBeNull();
    expect(intFromText("", false)).toBe("");
    expect(intFromText("1.5", false)).toBe("1.5");
    expect(intFromText("12a", true)).toBe("12a");
    expect(intFromText("1234567890", false)).toBe("1234567890"); // too long to be a setting
  });

  it("keeps decimal text as typed; empty is null only for optional fields", () => {
    expect(decimalFromText("10.50", false)).toBe("10.50");
    expect(decimalFromText(" ", true)).toBeNull();
    expect(decimalFromText("", false)).toBe("");
  });
});
