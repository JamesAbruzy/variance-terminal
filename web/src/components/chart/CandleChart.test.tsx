import { act, render } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useUiStore } from "../../store/ui";
import {
  PriceScaleMode,
  fakeCharts,
  lastFakeChart,
  resetFakeCharts,
} from "../../test/lightweightChartsMock";
import { CandleChart, type CandleChartProps } from "./CandleChart";
import type { ChartCandle } from "./chartData";

vi.mock("lightweight-charts", () => import("../../test/lightweightChartsMock"));

const bar = (i: number, close = 100 + i, closed = true): ChartCandle => ({
  time: 1_760_000_000 + i * 60,
  open: 100 + i,
  high: 102 + i,
  low: 99 + i,
  close,
  volume: 10 + i,
  closed,
});

const BARS = Array.from({ length: 60 }, (_, i) => bar(i, 100 + i, i < 59));

function props(overrides: Partial<CandleChartProps> = {}): CandleChartProps {
  return {
    candles: BARS,
    pricePrecision: 2,
    minMove: 0.01,
    showEma: false,
    showVolume: false,
    showRsi: false,
    logScale: false,
    ...overrides,
  };
}

describe("CandleChart", () => {
  beforeEach(() => {
    resetFakeCharts();
    useUiStore.setState({ theme: "light" });
  });

  it("creates one auto-sized chart with a candlestick series, keeps the attribution, removes it on unmount", () => {
    const onReady = vi.fn();
    const { unmount } = render(<CandleChart {...props({ onReady })} />);

    expect(fakeCharts).toHaveLength(1);
    const chart = lastFakeChart();
    expect(chart.createOptions).toMatchObject({ autoSize: true });
    // The library's licence asks for the TradingView attribution: never switched off.
    expect(JSON.stringify(chart.createOptions)).not.toContain("attributionLogo");
    const [candles] = chart.seriesOfType("Candlestick");
    expect(candles).toBeDefined();
    expect(candles!.data).toHaveLength(60);
    expect(candles!.data[0]).toEqual({
      time: BARS[0]!.time,
      open: 100,
      high: 102,
      low: 99,
      close: 100,
    });
    expect(onReady).toHaveBeenCalledWith({ chart, candleSeries: candles });

    unmount();
    expect(chart.removed).toBe(true);
    expect(chart.crosshairSubscribers).toBe(0);
  });

  it("draws EMA 20 and EMA 50 lines and a volume histogram on its own scale when switched on", () => {
    const { rerender } = render(<CandleChart {...props()} />);
    const chart = lastFakeChart();
    expect(chart.seriesOfType("Line")).toHaveLength(0);
    expect(chart.seriesOfType("Histogram")).toHaveLength(0);

    rerender(<CandleChart {...props({ showEma: true, showVolume: true })} />);
    const lines = chart.seriesOfType("Line");
    expect(lines.map((s) => s.options.title)).toEqual(["EMA 20", "EMA 50"]);
    expect(lines.every((s) => s.paneIndex === 0)).toBe(true);
    // No value before the indicator has enough bars: 60 - 19 and 60 - 49 points.
    expect(lines[0]!.data).toHaveLength(41);
    expect(lines[1]!.data).toHaveLength(11);

    const [volume] = chart.seriesOfType("Histogram");
    expect(volume!.options.priceScaleId).toBe("volume");
    expect(volume!.priceScaleOptions).toContainEqual({ scaleMargins: { top: 0.8, bottom: 0 } });
    expect(volume!.data).toHaveLength(60);

    rerender(<CandleChart {...props({ showEma: false, showVolume: false })} />);
    expect(chart.seriesOfType("Line")).toHaveLength(0);
    expect(chart.seriesOfType("Histogram")).toHaveLength(0);
  });

  it("applies and removes the logarithmic price scale", () => {
    const { rerender } = render(<CandleChart {...props()} />);
    const [candles] = lastFakeChart().seriesOfType("Candlestick");
    const lastMode = () => candles!.priceScaleOptions[candles!.priceScaleOptions.length - 1]!.mode;
    expect(lastMode()).toBe(PriceScaleMode.Normal);

    rerender(<CandleChart {...props({ logScale: true })} />);
    expect(lastMode()).toBe(PriceScaleMode.Logarithmic);
    rerender(<CandleChart {...props({ logScale: false })} />);
    expect(lastMode()).toBe(PriceScaleMode.Normal);
  });

  it("adds RSI 14 in pane 1 with 30 and 70 lines, and removes the pane when RSI is off", () => {
    const { rerender } = render(<CandleChart {...props()} />);
    const chart = lastFakeChart();
    expect(chart.paneCount).toBe(1);

    rerender(<CandleChart {...props({ showRsi: true })} />);
    const [rsi] = chart.seriesOfType("Line");
    expect(rsi!.options.title).toBe("RSI 14");
    expect(rsi!.paneIndex).toBe(1);
    expect(chart.paneCount).toBe(2);
    expect(rsi!.priceLines.map((l) => l.options.price)).toEqual([30, 70]);
    // A fixed 0-100 scale, so both lines always show.
    const autoscale = rsi!.options.autoscaleInfoProvider as () => unknown;
    expect(autoscale()).toEqual({ priceRange: { minValue: 0, maxValue: 100 } });
    expect(rsi!.data).toHaveLength(60 - 14);

    rerender(<CandleChart {...props({ showRsi: false })} />);
    expect(chart.removedSeries).toContain(rsi);
    expect(chart.removedPanes).toEqual([1]);
    expect(chart.paneCount).toBe(1);
  });

  it("sets the price format from the market's precision", () => {
    render(<CandleChart {...props({ pricePrecision: 3, minMove: 0.001 })} />);
    const [candles] = lastFakeChart().seriesOfType("Candlestick");
    expect(candles!.options.priceFormat).toEqual({ type: "price", precision: 3, minMove: 0.001 });
  });

  it("updates only the last bar when that is all that changed; sets everything otherwise", () => {
    const start = [bar(0), bar(1), bar(2, 102, false)];
    const { rerender } = render(<CandleChart {...props({ candles: start, showVolume: true })} />);
    const chart = lastFakeChart();
    const [candles] = chart.seriesOfType("Candlestick");
    const [volume] = chart.seriesOfType("Histogram");
    const sets = candles!.setDataCalls;

    // The forming bar moved: update(last), no new setData.
    rerender(
      <CandleChart
        {...props({ candles: [bar(0), bar(1), bar(2, 103, false)], showVolume: true })}
      />,
    );
    expect(candles!.setDataCalls).toBe(sets);
    expect(candles!.updates).toEqual([
      { time: bar(2).time, open: 102, high: 104, low: 101, close: 103 },
    ]);
    expect(volume!.updates).toHaveLength(1);

    // One bar appended: still update(last).
    rerender(
      <CandleChart
        {...props({
          candles: [bar(0), bar(1), bar(2, 103, false), bar(3, 104, false)],
          showVolume: true,
        })}
      />,
    );
    expect(candles!.setDataCalls).toBe(sets);
    expect(candles!.updates).toHaveLength(2);

    // Bar 3 closes while bar 4 starts: two bars changed, so the whole series is set again.
    rerender(
      <CandleChart
        {...props({
          candles: [bar(0), bar(1), bar(2, 103, false), bar(3, 104, true), bar(4, 105, false)],
          showVolume: true,
        })}
      />,
    );
    expect(candles!.setDataCalls).toBe(sets + 1);
    expect(candles!.data).toHaveLength(5);
  });

  it("reports the bar under the crosshair, and null when the cursor leaves", () => {
    const onCrosshair = vi.fn();
    render(<CandleChart {...props({ onCrosshair })} />);
    const chart = lastFakeChart();

    act(() => chart.hover(BARS[7]!.time));
    expect(onCrosshair).toHaveBeenLastCalledWith(7);
    act(() => chart.hover(BARS[7]!.time + 1)); // between bars: no bar there
    expect(onCrosshair).toHaveBeenLastCalledWith(null);
    act(() => chart.leave());
    expect(onCrosshair).toHaveBeenLastCalledWith(null);
  });

  it("re-applies the theme colours when the theme changes", () => {
    render(<CandleChart {...props({ showVolume: true })} />);
    const chart = lastFakeChart();
    const [volume] = chart.seriesOfType("Histogram");
    const applied = chart.appliedOptions.length;
    const sets = volume!.setDataCalls;

    act(() => useUiStore.setState({ theme: "dark" }));
    expect(chart.appliedOptions.length).toBe(applied + 1);
    // Volume colours are stored per bar, so the bars are drawn again in the new colours.
    expect(volume!.setDataCalls).toBe(sets + 1);
    // Still one chart: a theme change never recreates it.
    expect(fakeCharts).toHaveLength(1);
  });
});
