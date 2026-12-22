// Candlestick chart on TradingView lightweight-charts (v5 API). Reusable: the Phase 3 grid editor
// draws its range overlay on top through `onReady`.
//
// Everything here is display only. The candles arrive as JavaScript numbers converted from the
// engine's strings (chartData.ts), and the EMA / RSI lines are computed from those numbers; none
// of it is ever sent back to the engine or used for a decision (DECISIONS D-063).
//
// The library owns the canvas and resizing (autoSize uses its own ResizeObserver). This file only
// creates the chart once, then keeps it in step with the props.

import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  PriceScaleMode,
  createChart,
  type CandlestickData,
  type HistogramData,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type LineData,
  type MouseEventParams,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useRef } from "react";
import { ema, rsi } from "../../lib/indicators";
import { useUiStore, type Theme } from "../../store/ui";
import { chartDataChange, indexOfTime, withAlpha, type ChartCandle } from "./chartData";

export type { ChartCandle } from "./chartData";

export interface CandleChartApi {
  chart: IChartApi;
  candleSeries: ISeriesApi<"Candlestick">;
}

export interface CandleChartProps {
  /** Ascending by time, unique times. */
  candles: readonly ChartCandle[];
  /** Decimals on the price scale (pricePrecision() in src/lib/decimal.ts). */
  pricePrecision: number;
  /** Smallest price step the scale moves by. */
  minMove: number;
  showEma: boolean;
  showVolume: boolean;
  showRsi: boolean;
  logScale: boolean;
  /** Index into `candles` of the bar under the crosshair; null when the cursor left the bars. */
  onCrosshair?: (index: number | null) => void;
  /** Called once the chart exists; Phase 3 attaches its range overlay through this. */
  onReady?: (api: CandleChartApi) => void;
  className?: string;
}

const EMA_PERIODS = [20, 50] as const;
export const RSI_PERIOD = 14;
const RSI_LEVELS = [30, 70] as const;

interface ChartColors {
  up: string;
  down: string;
  text: string;
  muted: string;
  border: string;
  bg: string;
  ema20: string;
  ema50: string;
  rsi: string;
  font: string;
}

/**
 * The theme's colour tokens (src/index.css), read from the page so the chart always matches the
 * light or dark theme. The fallbacks are the light values, for environments without the CSS.
 */
function readChartColors(): ChartColors {
  const style = getComputedStyle(document.documentElement);
  const token = (name: string, fallback: string) => style.getPropertyValue(name).trim() || fallback;
  return {
    up: token("--color-ok", "#15803d"),
    down: token("--color-danger", "#b91c1c"),
    text: token("--color-text", "#111418"),
    muted: token("--color-muted", "#6b7280"),
    border: token("--color-border", "#e3e6ea"),
    bg: token("--color-bg", "#ffffff"),
    ema20: token("--color-primary", "#1f6feb"),
    ema50: token("--color-warn", "#b45309"),
    rsi: token("--color-resting", "#3b6fd8"),
    font: token("--font-mono", "ui-monospace, Menlo, Consolas, monospace"),
  };
}

/** Everything the chart owns, kept between renders. */
interface ChartContext {
  chart: IChartApi;
  candle: ISeriesApi<"Candlestick">;
  volume: ISeriesApi<"Histogram"> | null;
  emas: ISeriesApi<"Line">[];
  rsi: ISeriesApi<"Line"> | null;
  rsiLines: IPriceLine[];
  /** What was last drawn, to choose between update(last) and setData (chartDataChange). */
  drawn: readonly ChartCandle[] | null;
  theme: Theme | null;
  format: string | null;
  logScale: boolean | null;
  showVolume: boolean | null;
}

const time = (c: ChartCandle) => c.time as UTCTimestamp;

const toBar = (c: ChartCandle): CandlestickData<Time> => ({
  time: time(c),
  open: c.open,
  high: c.high,
  low: c.low,
  close: c.close,
});

function toVolume(c: ChartCandle, colors: ChartColors): HistogramData<Time> {
  return {
    time: time(c),
    value: c.volume,
    color: withAlpha(c.close >= c.open ? colors.up : colors.down, 0.45),
  };
}

/** An indicator as line points, leaving out the start where it has no value yet. */
function toLine(candles: readonly ChartCandle[], values: (number | null)[]): LineData<Time>[] {
  const out: LineData<Time>[] = [];
  values.forEach((value, i) => {
    if (value !== null) out.push({ time: time(candles[i]!), value });
  });
  return out;
}

function chartOptions(colors: ChartColors) {
  return {
    layout: {
      background: { type: ColorType.Solid, color: colors.bg },
      textColor: colors.text,
      fontSize: 11,
      fontFamily: colors.font,
      panes: { separatorColor: colors.border, separatorHoverColor: colors.border },
      // attributionLogo stays at its default (true): the library's licence asks for the
      // TradingView attribution, and the logo link meets it.
    },
    grid: { vertLines: { color: colors.border }, horzLines: { color: colors.border } },
    rightPriceScale: { borderColor: colors.border },
    timeScale: { borderColor: colors.border, timeVisible: true, secondsVisible: false },
    crosshair: { mode: CrosshairMode.Normal },
  };
}

function candleOptions(colors: ChartColors) {
  return {
    upColor: colors.up,
    downColor: colors.down,
    borderUpColor: colors.up,
    borderDownColor: colors.down,
    wickUpColor: colors.up,
    wickDownColor: colors.down,
  };
}

/** Add or remove the EMA, volume and RSI series. Returns true if any series was added. */
function syncIndicatorSeries(
  ctx: ChartContext,
  want: { ema: boolean; volume: boolean; rsi: boolean },
  colors: ChartColors,
  priceFormat: { type: "price"; precision: number; minMove: number },
): boolean {
  let added = false;

  if (want.ema && ctx.emas.length === 0) {
    ctx.emas = EMA_PERIODS.map((period, i) =>
      ctx.chart.addSeries(
        LineSeries,
        {
          color: i === 0 ? colors.ema20 : colors.ema50,
          lineWidth: 1,
          priceLineVisible: false,
          lastValueVisible: false,
          crosshairMarkerVisible: false,
          title: `EMA ${period}`,
          priceFormat,
        },
        0,
      ),
    );
    added = true;
  } else if (!want.ema && ctx.emas.length > 0) {
    ctx.emas.forEach((s) => ctx.chart.removeSeries(s));
    ctx.emas = [];
  }

  if (want.volume && ctx.volume === null) {
    // Its own overlay price scale ("volume"), squeezed into the bottom 20% of the main pane.
    ctx.volume = ctx.chart.addSeries(
      HistogramSeries,
      {
        priceScaleId: "volume",
        priceFormat: { type: "volume" },
        priceLineVisible: false,
        lastValueVisible: false,
      },
      0,
    );
    ctx.volume.priceScale().applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
    added = true;
  } else if (!want.volume && ctx.volume !== null) {
    ctx.chart.removeSeries(ctx.volume);
    ctx.volume = null;
  }

  if (want.rsi && ctx.rsi === null) {
    // Pane 1, below the candles; created by adding the first series to it.
    ctx.rsi = ctx.chart.addSeries(
      LineSeries,
      {
        color: colors.rsi,
        lineWidth: 1,
        priceLineVisible: false,
        title: `RSI ${RSI_PERIOD}`,
        priceFormat: { type: "price", precision: 1, minMove: 0.1 },
        // RSI lives between 0 and 100: a fixed scale keeps the 30 and 70 lines always in view.
        autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }),
      },
      1,
    );
    ctx.rsiLines = RSI_LEVELS.map((price) =>
      ctx.rsi!.createPriceLine({
        price,
        color: colors.muted,
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: false,
        title: "",
      }),
    );
    const panes = ctx.chart.panes();
    panes[0]?.setStretchFactor(3);
    panes[1]?.setStretchFactor(1);
    added = true;
  } else if (!want.rsi && ctx.rsi !== null) {
    ctx.chart.removeSeries(ctx.rsi);
    ctx.rsi = null;
    ctx.rsiLines = [];
    // The library drops an empty pane by itself; remove it explicitly in case it does not.
    if (ctx.chart.panes().length > 1) ctx.chart.removePane(1);
  }

  return added;
}

function applyColors(ctx: ChartContext, colors: ChartColors): void {
  ctx.chart.applyOptions(chartOptions(colors));
  ctx.candle.applyOptions(candleOptions(colors));
  ctx.emas.forEach((s, i) => s.applyOptions({ color: i === 0 ? colors.ema20 : colors.ema50 }));
  ctx.rsi?.applyOptions({ color: colors.rsi });
  ctx.rsiLines.forEach((line) => line.applyOptions({ color: colors.muted }));
}

/** Draw `candles`: update the last bar when that is enough, otherwise set everything. */
function syncData(
  ctx: ChartContext,
  candles: readonly ChartCandle[],
  colors: ChartColors,
  forceSet: boolean,
): void {
  const change = forceSet || ctx.drawn === null ? "set" : chartDataChange(ctx.drawn, candles);
  if (change === "none") return;
  ctx.drawn = candles;

  const closes = candles.map((c) => c.close);
  const emaValues = ctx.emas.length > 0 ? EMA_PERIODS.map((p) => ema(closes, p)) : [];
  const rsiValues = ctx.rsi ? rsi(closes, RSI_PERIOD) : [];

  if (change === "set") {
    ctx.candle.setData(candles.map(toBar));
    ctx.volume?.setData(candles.map((c) => toVolume(c, colors)));
    ctx.emas.forEach((s, i) => s.setData(toLine(candles, emaValues[i]!)));
    ctx.rsi?.setData(toLine(candles, rsiValues));
    return;
  }

  const i = candles.length - 1;
  const last = candles[i]!;
  ctx.candle.update(toBar(last));
  ctx.volume?.update(toVolume(last, colors));
  ctx.emas.forEach((s, k) => {
    const value = emaValues[k]![i];
    if (value !== null && value !== undefined) s.update({ time: time(last), value });
  });
  const rsiValue = rsiValues[i];
  if (ctx.rsi && rsiValue !== null && rsiValue !== undefined) {
    ctx.rsi.update({ time: time(last), value: rsiValue });
  }
}

export function CandleChart({
  candles,
  pricePrecision,
  minMove,
  showEma,
  showVolume,
  showRsi,
  logScale,
  onCrosshair,
  onReady,
  className = "",
}: CandleChartProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const ctxRef = useRef<ChartContext | null>(null);
  const theme = useUiStore((s) => s.theme);
  // The newest props for the chart's own event handlers (they are attached once).
  const latest = useRef({ candles, onCrosshair, onReady });
  useEffect(() => {
    latest.current = { candles, onCrosshair, onReady };
  });

  // Create the chart once; remove it (and its canvas) when the component goes away.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const colors = readChartColors();
    const chart = createChart(container, { autoSize: true, ...chartOptions(colors) });
    const candle = chart.addSeries(CandlestickSeries, candleOptions(colors), 0);
    ctxRef.current = {
      chart,
      candle,
      volume: null,
      emas: [],
      rsi: null,
      rsiLines: [],
      drawn: null,
      theme: null,
      format: null,
      logScale: null,
      showVolume: null,
    };

    const onMove = (param: MouseEventParams<Time>) => {
      const handler = latest.current.onCrosshair;
      if (!handler) return;
      if (param.time === undefined || param.point === undefined) {
        handler(null);
        return;
      }
      const index = indexOfTime(latest.current.candles, param.time as number);
      handler(index < 0 ? null : index);
    };
    chart.subscribeCrosshairMove(onMove);
    latest.current.onReady?.({ chart, candleSeries: candle });

    return () => {
      chart.unsubscribeCrosshairMove(onMove);
      chart.remove();
      ctxRef.current = null;
    };
  }, []);

  // Keep the chart in step with the props. Each part only acts when its input changed.
  useEffect(() => {
    const ctx = ctxRef.current;
    if (!ctx) return;
    const colors = readChartColors();
    const priceFormat = { type: "price" as const, precision: pricePrecision, minMove };

    const themeChanged = ctx.theme !== theme;
    if (themeChanged && ctx.theme !== null) applyColors(ctx, colors);
    ctx.theme = theme;

    const added = syncIndicatorSeries(
      ctx,
      { ema: showEma, volume: showVolume, rsi: showRsi },
      colors,
      priceFormat,
    );

    const format = `${pricePrecision}|${minMove}`;
    if (ctx.format !== format) {
      ctx.candle.applyOptions({ priceFormat });
      ctx.emas.forEach((s) => s.applyOptions({ priceFormat }));
      ctx.format = format;
    }

    if (ctx.logScale !== logScale || ctx.showVolume !== showVolume) {
      ctx.candle.priceScale().applyOptions({
        mode: logScale ? PriceScaleMode.Logarithmic : PriceScaleMode.Normal,
        // Leave the bottom fifth to the volume bars when they are shown.
        scaleMargins: { top: 0.08, bottom: showVolume ? 0.22 : 0.08 },
      });
      ctx.logScale = logScale;
      ctx.showVolume = showVolume;
    }

    // New series start empty, and volume colours are baked into each bar: set everything again.
    syncData(ctx, candles, colors, added || themeChanged);
  }, [candles, pricePrecision, minMove, showEma, showVolume, showRsi, logScale, theme]);

  return <div ref={containerRef} data-testid="candle-chart" className={className} />;
}
