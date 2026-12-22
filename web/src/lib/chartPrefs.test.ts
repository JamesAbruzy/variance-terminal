import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  CHART_PREFS_KEY,
  DEFAULT_CHART_PREFS,
  readChartPrefs,
  writeChartPrefs,
} from "./chartPrefs";

describe("chart prefs", () => {
  beforeEach(() => window.localStorage.clear());

  it("defaults to 15m with EMA and Volume on, RSI and Log off", () => {
    expect(readChartPrefs()).toEqual({
      timeframe: "15m",
      ema: true,
      volume: true,
      rsi: false,
      log: false,
    });
    expect(readChartPrefs()).toEqual(DEFAULT_CHART_PREFS);
  });

  it("round-trips through localStorage['tt.chart.v1']", () => {
    writeChartPrefs({ timeframe: "4h", ema: false, volume: true, rsi: true, log: true });
    expect(JSON.parse(window.localStorage.getItem(CHART_PREFS_KEY)!)).toEqual({
      timeframe: "4h",
      ema: false,
      volume: true,
      rsi: true,
      log: true,
    });
    expect(readChartPrefs()).toEqual({
      timeframe: "4h",
      ema: false,
      volume: true,
      rsi: true,
      log: true,
    });
  });

  it("ignores broken or unexpected values field by field", () => {
    window.localStorage.setItem(CHART_PREFS_KEY, "{not json");
    expect(readChartPrefs()).toEqual(DEFAULT_CHART_PREFS);

    window.localStorage.setItem(
      CHART_PREFS_KEY,
      JSON.stringify({ timeframe: "2h", rsi: "yes", log: true }),
    );
    expect(readChartPrefs()).toEqual({ ...DEFAULT_CHART_PREFS, log: true });

    window.localStorage.setItem(CHART_PREFS_KEY, "null");
    expect(readChartPrefs()).toEqual(DEFAULT_CHART_PREFS);
  });

  it("works when localStorage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    expect(readChartPrefs()).toEqual(DEFAULT_CHART_PREFS);
    expect(() => writeChartPrefs({ ...DEFAULT_CHART_PREFS, rsi: true })).not.toThrow();
  });
});
