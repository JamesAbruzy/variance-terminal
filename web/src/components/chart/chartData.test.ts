import { describe, expect, it } from "vitest";
import type { CandleData, MarketListing } from "../../api/types";
import {
  chartDataChange,
  chartPriceFormat,
  indexOfTime,
  mergeCandles,
  toChartCandles,
  withAlpha,
} from "./chartData";

const bar = (open_time: string, close: string, closed = true): CandleData => ({
  open_time,
  open: "100",
  high: "101",
  low: "99",
  close,
  volume: "5",
  closed,
});

describe("toChartCandles", () => {
  it("converts open times to UTC seconds and values to numbers", () => {
    expect(
      toChartCandles([
        {
          open_time: "2026-10-10T12:37:00.000Z",
          open: "109.633",
          high: "109.663",
          low: "109.631",
          close: "109.662",
          volume: "88.128",
          closed: false,
        },
      ]),
    ).toEqual([
      {
        time: Date.UTC(2026, 9, 10, 12, 37) / 1000,
        open: 109.633,
        high: 109.663,
        low: 109.631,
        close: 109.662,
        volume: 88.128,
        closed: false,
      },
    ]);
  });
});

describe("mergeCandles", () => {
  it("lets a live bar replace the history bar with the same open time", () => {
    const merged = mergeCandles(
      [bar("2026-10-10T12:00:00.000Z", "1"), bar("2026-10-10T12:01:00.000Z", "2", false)],
      [bar("2026-10-10T12:01:00.000Z", "3", true)],
    );
    expect(merged.map((c) => [c.open_time, c.close, c.closed])).toEqual([
      ["2026-10-10T12:00:00.000Z", "1", true],
      ["2026-10-10T12:01:00.000Z", "3", true],
    ]);
  });

  it("appends newer live bars and sorts everything ascending, one bar per time", () => {
    const merged = mergeCandles(
      [bar("2026-10-10T12:01:00.000Z", "2"), bar("2026-10-10T12:00:00.000Z", "1")],
      [bar("2026-10-10T12:03:00.000Z", "4", false), bar("2026-10-10T12:02:00.000Z", "3")],
    );
    expect(merged.map((c) => c.close)).toEqual(["1", "2", "3", "4"]);
  });

  it("matches the same instant written two ways", () => {
    const merged = mergeCandles(
      [bar("2026-10-10T12:00:00Z", "1")],
      [bar("2026-10-10T12:00:00.000Z", "2")],
    );
    expect(merged).toHaveLength(1);
    expect(merged[0]!.close).toBe("2");
  });

  it("works with either side empty", () => {
    expect(mergeCandles([], [])).toEqual([]);
    expect(mergeCandles([bar("2026-10-10T12:00:00.000Z", "1")], [])).toHaveLength(1);
    expect(mergeCandles([], [bar("2026-10-10T12:00:00.000Z", "1")])).toHaveLength(1);
  });
});

describe("chartDataChange", () => {
  const c = (time: number, close = 1, closed = true) => ({
    time,
    open: 1,
    high: 2,
    low: 0.5,
    close,
    volume: 3,
    closed,
  });

  it("is 'none' when nothing changed", () => {
    expect(chartDataChange([], [])).toBe("none");
    expect(chartDataChange([c(1), c(2)], [c(1), c(2)])).toBe("none");
  });

  it("is 'update' when only the last bar changed or one bar was appended", () => {
    expect(chartDataChange([c(1), c(2, 1, false)], [c(1), c(2, 5, false)])).toBe("update");
    expect(chartDataChange([c(1), c(2)], [c(1), c(2), c(3, 1, false)])).toBe("update");
    expect(chartDataChange([], [c(1)])).toBe("update");
  });

  it("is 'set' when an earlier bar changed (a bar closed while the next one started)", () => {
    expect(chartDataChange([c(1), c(2, 1, false)], [c(1), c(2, 1, true), c(3, 1, false)])).toBe(
      "set",
    );
    expect(chartDataChange([c(1), c(2)], [c(1, 9), c(2)])).toBe("set");
  });

  it("is 'set' for anything else: a new series, bars removed, several appended", () => {
    expect(chartDataChange([c(1), c(2)], [c(5), c(6)])).toBe("set");
    expect(chartDataChange([c(1), c(2)], [c(1)])).toBe("set");
    expect(chartDataChange([c(1)], [c(1), c(2), c(3)])).toBe("set");
    expect(chartDataChange([c(1)], [])).toBe("set");
  });
});

describe("indexOfTime", () => {
  const bars = [10, 20, 30, 40].map((time) => ({
    time,
    open: 1,
    high: 1,
    low: 1,
    close: 1,
    volume: 1,
    closed: true,
  }));

  it("finds a bar by its open time, or returns -1", () => {
    expect(indexOfTime(bars, 10)).toBe(0);
    expect(indexOfTime(bars, 30)).toBe(2);
    expect(indexOfTime(bars, 40)).toBe(3);
    expect(indexOfTime(bars, 25)).toBe(-1);
    expect(indexOfTime([], 10)).toBe(-1);
  });
});

describe("chartPriceFormat", () => {
  const market = (tick: string, sigFigs: number | null) =>
    ({ tick_size: tick, max_price_sig_figs: sigFigs }) as MarketListing;

  it("uses the tick as the step when all its decimals are shown", () => {
    expect(chartPriceFormat(market("0.01", null), "109.67")).toEqual({
      pricePrecision: 2,
      minMove: 0.01,
    });
  });

  it("widens the step when the significant-figure limit hides decimals", () => {
    expect(chartPriceFormat(market("0.1", 5), "82794")).toEqual({ pricePrecision: 0, minMove: 1 });
  });
});

describe("withAlpha", () => {
  it("turns a hex colour into a translucent rgba()", () => {
    expect(withAlpha("#15803d", 0.45)).toBe("rgba(21, 128, 61, 0.45)");
    expect(withAlpha("#fff", 0.5)).toBe("rgba(255, 255, 255, 0.5)");
  });

  it("leaves any other colour format alone", () => {
    expect(withAlpha("rgb(59 130 246 / 0.16)", 0.5)).toBe("rgb(59 130 246 / 0.16)");
    expect(withAlpha("red", 0.5)).toBe("red");
  });
});
