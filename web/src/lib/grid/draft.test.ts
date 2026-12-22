import { describe, expect, it } from "vitest";

import { advancedSetCount, configsEqual, validateDraft, withinDecimalLimits } from "./draft";
import { DEFAULT_DYNAMIC, defaultGridConfig, defaultIndicator } from "./defaults";
import { SOL_META, solConfig } from "./testFixtures";
import type { GridConfig, SignalIndicator } from "./types";

const fieldsOf = (config: GridConfig) => validateDraft(config).map((e) => e.field);
const messageFor = (config: GridConfig, field: string) =>
  validateDraft(config).find((e) => e.field === field)?.message;

const binGrid = (bins: Partial<NonNullable<GridConfig["bins"]>> = {}): GridConfig => ({
  ...solConfig(),
  grid_type: "bin",
  range: null,
  bins: { anchor_price: "100", bin_step_bps: 10, lo: -20, hi: 20, ...bins },
  ladder: { rungs: null, spacing: "auto", spacing_bps: null, placement: 0 },
});

const dynamicGrid = (dynamic: Partial<NonNullable<GridConfig["dynamic"]>> = {}): GridConfig => ({
  ...solConfig(),
  grid_type: "dynamic",
  dynamic: { ...DEFAULT_DYNAMIC, ...dynamic },
});

const manualGrid = (spacing: string | null, rungs: number | null = null): GridConfig => ({
  ...solConfig(),
  ladder: { rungs, spacing: "manual", spacing_bps: spacing, placement: 0 },
});

describe("validateDraft", () => {
  it("accepts §6.1's example and every default config", () => {
    expect(validateDraft(solConfig())).toEqual([]);
    expect(validateDraft(defaultGridConfig(SOL_META, "110.2995"))).toEqual([]);
    expect(validateDraft(binGrid())).toEqual([]);
    expect(validateDraft(dynamicGrid())).toEqual([]);
    expect(validateDraft(manualGrid("25.5"))).toEqual([]);
  });

  it("account", () => {
    expect(validateDraft(solConfig({ account: "sub1" }))).toEqual([
      { field: "account", message: "Only the main account exists until Phase 5." },
    ]);
  });

  it("leverage: a whole number from 1 to 100; spot: 1", () => {
    const msg = "Leverage must be a whole number from 1 to 100.";
    for (const leverage of [0, 101, 2.5, -1]) {
      expect(validateDraft(solConfig({ leverage }))).toEqual([{ field: "leverage", message: msg }]);
    }
    expect(validateDraft(solConfig({ leverage: 100 }))).toEqual([]);
    const spot = solConfig({ market_type: "spot", symbol: "LIT/USDC", leverage: 2 });
    expect(validateDraft(spot)).toEqual([
      { field: "leverage", message: "Spot grids use no leverage (1x)." },
    ]);
    expect(validateDraft({ ...spot, leverage: 1 })).toEqual([]);
  });

  it("range prices: above 0, from 1E-12 to 1E+12, at most 20 significant digits", () => {
    const msg = "Enter a price above 0 (at most 20 significant digits).";
    const withRange = (min_price: string, max_price: string) =>
      solConfig({ range: { min_price, max_price } });
    for (const bad of ["", "0", "-1", "abc", "1e3", "0.0000000000001", "1000000000001", " 1"]) {
      expect(messageFor(withRange(bad, "117"), "range.min_price")).toBe(msg);
    }
    expect(messageFor(withRange("100", "100.00000000000000000001"), "range.max_price")).toBe(msg);
    // 20 significant digits pass; trailing zeros are not counted.
    expect(validateDraft(withRange("100", "100.00000000000000001"))).toEqual([]);
    expect(validateDraft(withRange("100.000000000000000000000", "101"))).toEqual([]);
    expect(validateDraft(withRange("0.000000000001", "0.00000000001"))).toEqual([]);
    expect(fieldsOf(withRange("", ""))).toEqual(["range.min_price", "range.max_price"]);
  });

  it("range: min below max, max at most 20 times min", () => {
    const withRange = (min_price: string, max_price: string) =>
      solConfig({ range: { min_price, max_price } });
    expect(validateDraft(withRange("110", "110.0"))).toEqual([
      { field: "range", message: "The minimum price must be below the maximum price." },
    ]);
    expect(validateDraft(withRange("120", "110"))).toEqual([
      { field: "range", message: "The minimum price must be below the maximum price." },
    ]);
    expect(validateDraft(withRange("1", "20.01"))).toEqual([
      { field: "range", message: "The maximum price may be at most 20 times the minimum price." },
    ]);
    expect(validateDraft(withRange("1", "20"))).toEqual([]);
  });

  it("bins", () => {
    expect(messageFor(binGrid({ anchor_price: "0" }), "bins.anchor_price")).toBe(
      "Enter a price above 0 (at most 20 significant digits).",
    );
    const stepMsg = "The bin step must be a whole number of bps from 1 to 1000.";
    for (const bin_step_bps of [0, 1001, 1.5]) {
      expect(validateDraft(binGrid({ bin_step_bps }))).toEqual([
        { field: "bins.bin_step_bps", message: stepMsg },
      ]);
    }
    const binsMsg = "A bin ladder needs 2 to 500 bins, between -100000 and 100000.";
    for (const [lo, hi] of [
      [0, 0],
      [5, 4],
      [0, 500],
      [-100001, -100000],
      [100000, 100001],
      [0.5, 3],
    ] as const) {
      expect(validateDraft(binGrid({ lo, hi }))).toEqual([{ field: "bins", message: binsMsg }]);
    }
    expect(validateDraft(binGrid({ lo: 0, hi: 499 }))).toEqual([]);
    expect(validateDraft(binGrid({ lo: -100000, hi: -99999 }))).toEqual([]);
  });

  it("dynamic: every field's bounds", () => {
    const cases: [Partial<NonNullable<GridConfig["dynamic"]>>, string, string][] = [
      [
        { trailing_trigger_bps: "5000.01" },
        "trailing_trigger_bps",
        "Enter a value from 0 to 5000.",
      ],
      [{ trailing_trigger_bps: "1.234" }, "trailing_trigger_bps", "Enter a value from 0 to 5000."],
      [{ trailing_trigger_bps: "" }, "trailing_trigger_bps", "Enter a value from 0 to 5000."],
      [{ exit_grace_seconds: 86401 }, "exit_grace_seconds", "Enter a value from 0 to 86400."],
      [{ exit_grace_seconds: -1 }, "exit_grace_seconds", "Enter a value from 0 to 86400."],
      [{ schedule_minutes: 4 }, "schedule_minutes", "Enter a value from 5 to 10080."],
      [{ schedule_minutes: 10081 }, "schedule_minutes", "Enter a value from 5 to 10080."],
      [{ schedule_min_move_bps: "-1" }, "schedule_min_move_bps", "Enter a value from 0 to 5000."],
      [{ cooldown_seconds: 86401 }, "cooldown_seconds", "Enter a value from 0 to 86400."],
      [{ max_rebalances_per_day: 0 }, "max_rebalances_per_day", "Enter a value from 1 to 100."],
      [{ max_rebalances_per_day: 101 }, "max_rebalances_per_day", "Enter a value from 1 to 100."],
    ];
    for (const [change, field, message] of cases) {
      expect(validateDraft(dynamicGrid(change))).toEqual([{ field: `dynamic.${field}`, message }]);
    }
    expect(
      validateDraft(
        dynamicGrid({
          trailing_trigger_bps: "0",
          schedule_min_move_bps: "5000.00",
          schedule_minutes: 5,
        }),
      ),
    ).toEqual([]);
  });

  it("ladder.rungs, ladder.spacing_bps", () => {
    const rungsMsg = "Use between 2 and 500 rungs.";
    for (const rungs of [1, 501, 2.5, null]) {
      const config = solConfig();
      expect(validateDraft({ ...config, ladder: { ...config.ladder, rungs } })).toEqual([
        { field: "ladder.rungs", message: rungsMsg },
      ]);
    }
    const spacingMsg = "Spacing must be between 0.01 and 5000 bps, with at most 2 decimals.";
    for (const bad of ["0", "0.001", "5000.01", "1.555", "", null]) {
      expect(validateDraft(manualGrid(bad))).toEqual([
        { field: "ladder.spacing_bps", message: spacingMsg },
      ]);
    }
    expect(validateDraft(manualGrid("0.01"))).toEqual([]);
    expect(validateDraft(manualGrid("5000"))).toEqual([]);
    expect(validateDraft(manualGrid("1.500"))).toEqual([]);
  });

  it("structural mistakes: a setting that does not apply to this grid type", () => {
    const msg = "This setting does not apply to this grid type.";
    expect(validateDraft(manualGrid("10", 12))).toEqual([{ field: "ladder.rungs", message: msg }]);
    expect(validateDraft({ ...binGrid(), range: { min_price: "1", max_price: "2" } })).toEqual([
      { field: "range", message: msg },
    ]);
    expect(validateDraft({ ...solConfig(), range: null })).toEqual([
      { field: "range", message: msg },
    ]);
    expect(validateDraft({ ...binGrid(), bins: null })).toEqual([{ field: "bins", message: msg }]);
    expect(validateDraft({ ...solConfig(), bins: binGrid().bins })).toEqual([
      { field: "bins", message: msg },
    ]);
    expect(validateDraft({ ...solConfig(), dynamic: { ...DEFAULT_DYNAMIC } })).toEqual([
      { field: "dynamic", message: msg },
    ]);
    expect(validateDraft({ ...dynamicGrid(), dynamic: null })).toEqual([
      { field: "dynamic", message: msg },
    ]);
    const bin = binGrid();
    expect(validateDraft({ ...bin, ladder: { ...bin.ladder, rungs: 12 } })).toEqual([
      { field: "ladder.rungs", message: msg },
    ]);
    expect(
      validateDraft({
        ...bin,
        ladder: { rungs: null, spacing: "manual", spacing_bps: null, placement: 0 },
      }),
    ).toEqual([{ field: "ladder.spacing", message: msg }]);
    expect(validateDraft({ ...bin, ladder: { ...bin.ladder, placement: 10 } })).toEqual([
      { field: "ladder.placement", message: msg },
    ]);
    expect(
      validateDraft({ ...manualGrid("10"), ladder: { ...manualGrid("10").ladder, placement: 5 } }),
    ).toEqual([{ field: "ladder.placement", message: msg }]);
    const auto = solConfig();
    expect(validateDraft({ ...auto, ladder: { ...auto.ladder, spacing_bps: "10" } })).toEqual([
      { field: "ladder.spacing_bps", message: msg },
    ]);
  });

  it("placement, weighting and concentration bounds", () => {
    const base = solConfig();
    expect(validateDraft({ ...base, ladder: { ...base.ladder, placement: 101 } })).toEqual([
      { field: "ladder.placement", message: "Enter a value from -100 to 100." },
    ]);
    expect(validateDraft({ ...base, capital: { ...base.capital, weighting: -101 } })).toEqual([
      { field: "capital.weighting", message: "Enter a value from -100 to 100." },
    ]);
    expect(validateDraft({ ...base, capital: { ...base.capital, concentration: 101 } })).toEqual([
      { field: "capital.concentration", message: "Enter a value from 0 to 100." },
    ]);
  });

  it("take profit and total size", () => {
    const tpMsg = "Take profit must be between 0.01 and 5000 bps, with at most 2 decimals.";
    for (const take_profit_bps of ["0", "0.001", "5000.01", "", "1e1"]) {
      expect(validateDraft(solConfig({ take_profit_bps }))).toEqual([
        { field: "take_profit_bps", message: tpMsg },
      ]);
    }
    const totalMsg = "Total size must be between $1 and $10,000,000, with at most 2 decimals.";
    for (const total_usd of ["0.99", "10000000.01", "100.001", "", "-5"]) {
      expect(validateDraft(solConfig({ total_usd }))).toEqual([
        { field: "total_usd", message: totalMsg },
      ]);
    }
    expect(validateDraft(solConfig({ total_usd: "10000000.00", take_profit_bps: "0.01" }))).toEqual(
      [],
    );
  });

  it("signals.indicators", () => {
    const withIndicators = (indicators: SignalIndicator[]) => {
      const config = solConfig();
      return { ...config, signals: { ...config.signals, indicators } };
    };
    expect(validateDraft(withIndicators(Array(9).fill(defaultIndicator("atr"))))).toEqual([
      { field: "signals.indicators", message: "Use at most 8 indicators." },
    ]);
    expect(validateDraft(withIndicators(Array(8).fill(defaultIndicator("atr"))))).toEqual([]);
    expect(
      validateDraft(withIndicators([{ kind: "ema", timeframe: null, fast: 50, slow: 50 }])),
    ).toEqual([
      { field: "signals.indicators", message: "The fast EMA must be shorter than the slow EMA." },
    ]);
    const bounds: [SignalIndicator, string][] = [
      [{ kind: "ema", timeframe: null, fast: 1, slow: 50 }, "Enter a value from 2 to 400."],
      [{ kind: "ema", timeframe: "4h", fast: 21, slow: 501 }, "Enter a value from 3 to 500."],
      [
        { kind: "rsi", timeframe: null, period: 101, bullish_above: 50 },
        "Enter a value from 2 to 100.",
      ],
      [
        { kind: "rsi", timeframe: null, period: 14, bullish_above: 0 },
        "Enter a value from 1 to 99.",
      ],
      [{ kind: "atr", timeframe: null, period: 1 }, "Enter a value from 2 to 100."],
      [{ kind: "regime", timeframe: null, lookback: 9 }, "Enter a value from 10 to 1000."],
    ];
    for (const [indicator, message] of bounds) {
      expect(validateDraft(withIndicators([indicator]))).toEqual([
        { field: "signals.indicators", message },
      ]);
    }
  });

  it("adaptation sliders: 0 to 100", () => {
    const config = solConfig();
    expect(
      validateDraft({ ...config, adaptation: { ...config.adaptation, capital_from_regime: 101 } }),
    ).toEqual([
      { field: "adaptation.capital_from_regime", message: "Enter a value from 0 to 100." },
    ]);
  });

  it("risk: every optional field is null (empty) or within its bounds", () => {
    const withRisk = (risk: Partial<GridConfig["risk"]>) => {
      const config = solConfig();
      return { ...config, risk: { ...config.risk, ...risk } };
    };
    const cases: [Partial<GridConfig["risk"]>, string, string][] = [
      [
        { stop_loss_bps: "0" },
        "risk.stop_loss_bps",
        "Stop loss must be empty or between 0.01 and 5000 bps.",
      ],
      [
        { stop_loss_bps: "" },
        "risk.stop_loss_bps",
        "Stop loss must be empty or between 0.01 and 5000 bps.",
      ],
      [
        { max_position_usd: "0.5" },
        "risk.max_position_usd",
        "Max position must be empty or between $1 and $10,000,000.",
      ],
      [
        { max_open_orders: 0 },
        "risk.max_open_orders",
        "Max open orders must be empty or a whole number from 1 to 1000.",
      ],
      [
        { max_open_orders: 1001 },
        "risk.max_open_orders",
        "Max open orders must be empty or a whole number from 1 to 1000.",
      ],
      [
        { activation_band_bps: "10000.01" },
        "risk.activation_band_bps",
        "Activation band must be empty or between 0.01 and 10000 bps.",
      ],
      [
        { post_only_cushion_bps: "1000.01" },
        "risk.post_only_cushion_bps",
        "Post-only cushion must be between 0 and 1000 bps.",
      ],
      [
        { post_only_cushion_bps: "" },
        "risk.post_only_cushion_bps",
        "Post-only cushion must be between 0 and 1000 bps.",
      ],
      [
        { park_far_exits_bps: "0" },
        "risk.park_far_exits_bps",
        "Park far exits must be empty or between 0.01 and 10000 bps.",
      ],
    ];
    for (const [risk, field, message] of cases) {
      expect(validateDraft(withRisk(risk))).toEqual([{ field, message }]);
    }
    expect(
      validateDraft(
        withRisk({
          stop_loss_bps: "5000",
          max_position_usd: "1",
          max_open_orders: 1000,
          activation_band_bps: null,
          post_only_cushion_bps: "0",
          park_far_exits_bps: "10000",
        }),
      ),
    ).toEqual([]);
  });

  it("refuses decimals the engine refuses: over 50 digits or 60 decimals (trailing zeros count)", () => {
    const zeros = (n: number) => "0".repeat(n);
    const totalMsg = "Total size must be between $1 and $10,000,000, with at most 2 decimals.";
    // "500." + 60 zeros is 63 digits: once trailing zeros are dropped it has 0 decimals, but the
    // engine counts every digit typed (the reviewer's probe: Save failed with "Invalid request.").
    expect(validateDraft(solConfig({ total_usd: `500.${zeros(60)}` }))).toEqual([
      { field: "total_usd", message: totalMsg },
    ]);
    expect(validateDraft(solConfig({ total_usd: `500.${zeros(47)}` }))).toEqual([]); // 50 digits
    expect(fieldsOf(solConfig({ take_profit_bps: `10.${zeros(60)}` }))).toEqual([
      "take_profit_bps",
    ]);
    expect(validateDraft(solConfig({ take_profit_bps: `10.${zeros(48)}` }))).toEqual([]);
    const withMin = (min_price: string) =>
      solConfig({ range: { min_price, max_price: "117.776" } });
    expect(fieldsOf(withMin(`104.15${zeros(46)}`))).toEqual(["range.min_price"]); // 51 digits
    expect(validateDraft(withMin(`104.15${zeros(45)}`))).toEqual([]); // 50 digits
    // Leading zeros do not count.
    expect(validateDraft(withMin(`${zeros(60)}104.15`))).toEqual([]);
    // Zero itself: up to 60 decimals.
    const cushion = (post_only_cushion_bps: string) =>
      solConfig({ risk: { ...solConfig().risk, post_only_cushion_bps } });
    expect(validateDraft(cushion(`0.${zeros(60)}`))).toEqual([]);
    expect(fieldsOf(cushion(`0.${zeros(61)}`))).toEqual(["risk.post_only_cushion_bps"]);
  });

  it("accepts a typed exact binary fraction, as the engine's grid settings do", () => {
    // Grid decimals skip DecimalStr's float fingerprint (GridDecimal, engine/app/grid/config.py):
    // these are numbers someone can type, not a float's 49-digit expansion.
    const withRange = (min_price: string, max_price: string) =>
      solConfig({ range: { min_price, max_price } });
    expect(validateDraft(withRange("1.000003814697265625", "2"))).toEqual([]);
    expect(validateDraft(withRange("0.0000000298023223876953125", "0.00000003"))).toEqual([]);
    // Decimal(110.3) written out has 49 significant digits: the 20-digit price rule refuses it.
    expect(
      fieldsOf(withRange("110.2999999999999971578290569595992565155029296875", "117")),
    ).toEqual(["range.min_price"]);
  });

  it("matches the engine's size limits for a grid decimal case by case", () => {
    // Each answer is decimal_within_bounds's (engine/app/domain/types.py) for the same text:
    // what GridDecimal applies to every grid setting before the field's own rule.
    const cases: [string, boolean][] = [
      [`500.${"0".repeat(60)}`, false], // 63 digits
      [`500.${"0".repeat(47)}`, true], // 50 digits
      [`104.15${"0".repeat(45)}`, true],
      [`104.15${"0".repeat(46)}`, false],
      [`${"0".repeat(60)}104.15`, true], // leading zeros do not count
      [`0.${"0".repeat(60)}`, true], // 60 decimals
      [`0.${"0".repeat(61)}`, false],
      ["0.1000000000000000055511151231257827021181583404541015625", false], // 55 digits
      ["110.2999999999999971578290569595992565155029296875", true], // 50 digits
      ["0.0000000298023223876953125", true],
      ["1.00001525878906250", true],
      ["2251799813685247.75", true],
      ["1".repeat(31), true], // just under 1E+31
      ["1".repeat(32), false],
      ["1".repeat(50), false],
    ];
    for (const [text, ok] of cases) {
      expect([text, withinDecimalLimits(text)]).toEqual([text, ok]);
    }
  });

  it("lists errors in §6.2's field order", () => {
    const config = solConfig({
      account: "x",
      leverage: 0,
      range: { min_price: "", max_price: "1" },
      take_profit_bps: "0",
      total_usd: "0",
    });
    expect(fieldsOf({ ...config, risk: { ...config.risk, max_open_orders: 0 } })).toEqual([
      "account",
      "leverage",
      "range.min_price",
      "take_profit_bps",
      "total_usd",
      "risk.max_open_orders",
    ]);
  });
});

describe("advancedSetCount", () => {
  it("is 0 for the defaults and 1 for §6.1 (max open orders)", () => {
    expect(advancedSetCount(defaultGridConfig(SOL_META, "110.2995"))).toBe(0);
    expect(advancedSetCount(solConfig())).toBe(1);
  });

  it("counts every advanced field on its own", () => {
    const base = defaultGridConfig(SOL_META, "110.2995");
    const changes: ((c: GridConfig) => GridConfig)[] = [
      (c) => ({
        ...c,
        ladder: { rungs: null, spacing: "manual", spacing_bps: "10", placement: 0 },
      }),
      (c) => ({ ...c, ladder: { ...c.ladder, placement: 5 } }),
      (c) => ({ ...c, capital: { ...c.capital, shape: "curve" } }),
      (c) => ({ ...c, capital: { ...c.capital, weighting: -1 } }),
      (c) => ({ ...c, capital: { ...c.capital, concentration: 1 } }),
      (c) => ({ ...c, signals: { ...c.signals, when_not_bullish: "ignore" } }),
      (c) => ({ ...c, signals: { ...c.signals, timeframe: "4h" } }),
      (c) => ({ ...c, signals: { ...c.signals, agreement: "all" } }),
      (c) => ({ ...c, signals: { ...c.signals, follow_regime: true } }),
      (c) => ({
        ...c,
        signals: { ...c.signals, indicators: [defaultIndicator("rsi"), defaultIndicator("ema")] },
      }),
      (c) => ({ ...c, adaptation: { ...c.adaptation, enabled: true } }),
      (c) => ({ ...c, adaptation: { ...c.adaptation, spacing_from_volatility: 10 } }),
      (c) => ({ ...c, adaptation: { ...c.adaptation, spacing_from_regime: 10 } }),
      (c) => ({ ...c, adaptation: { ...c.adaptation, capital_from_regime: 10 } }),
      (c) => ({ ...c, adaptation: { ...c.adaptation, weighting_from_momentum: 10 } }),
      (c) => ({ ...c, adaptation: { ...c.adaptation, take_profit_from_regime: 10 } }),
      (c) => ({ ...c, risk: { ...c.risk, stop_loss_bps: "100" } }),
      (c) => ({ ...c, risk: { ...c.risk, max_position_usd: "100" } }),
      (c) => ({ ...c, risk: { ...c.risk, max_open_orders: 8 } }),
      (c) => ({ ...c, risk: { ...c.risk, activation_band_bps: "400" } }),
      (c) => ({ ...c, risk: { ...c.risk, post_only_cushion_bps: "2" } }),
      (c) => ({ ...c, risk: { ...c.risk, park_far_exits_bps: "100" } }),
    ];
    expect(changes).toHaveLength(22);
    for (const change of changes) expect(advancedSetCount(change(base))).toBe(1);
    expect(advancedSetCount(changes.reduce((c, change) => change(c), base))).toBe(22);
  });

  it("compares decimals numerically; null differs from any value", () => {
    const base = defaultGridConfig(SOL_META, "110.2995");
    expect(
      advancedSetCount({
        ...base,
        risk: { ...base.risk, activation_band_bps: "500.00", post_only_cushion_bps: "1.0" },
      }),
    ).toBe(0);
    expect(advancedSetCount({ ...base, risk: { ...base.risk, activation_band_bps: null } })).toBe(
      1,
    );
  });
});

describe("configsEqual", () => {
  it("is deep equality", () => {
    expect(configsEqual(solConfig(), solConfig())).toBe(true);
    expect(configsEqual(solConfig(), solConfig({ leverage: 2 }))).toBe(false);
    const a = solConfig();
    expect(
      configsEqual(a, { ...a, signals: { ...a.signals, indicators: [defaultIndicator("atr")] } }),
    ).toBe(false);
    expect(configsEqual(a, { ...a, risk: { ...a.risk, stop_loss_bps: "10" } })).toBe(false);
  });

  it("compares decimal strings numerically, and '' only with ''", () => {
    expect(configsEqual(solConfig({ total_usd: "500" }), solConfig({ total_usd: "500.00" }))).toBe(
      true,
    );
    expect(
      configsEqual(solConfig({ take_profit_bps: "10" }), solConfig({ take_profit_bps: "10.0" })),
    ).toBe(true);
    expect(configsEqual(solConfig({ total_usd: "" }), solConfig({ total_usd: "" }))).toBe(true);
    expect(configsEqual(solConfig({ total_usd: "" }), solConfig({ total_usd: "0" }))).toBe(false);
    expect(configsEqual(solConfig({ total_usd: "500" }), solConfig({ total_usd: "500.01" }))).toBe(
      false,
    );
  });

  it("never treats a decimal and a number, or a string and null, as equal", () => {
    const a = solConfig();
    expect(configsEqual(a, { ...a, risk: { ...a.risk, stop_loss_bps: null } })).toBe(true);
    expect(configsEqual({ ...a, risk: { ...a.risk, stop_loss_bps: "" } }, a)).toBe(false);
  });
});
