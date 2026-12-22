// Turning the engine's candle strings into what the chart draws.
//
// This is the one place where market values become JavaScript numbers: lightweight-charts plots
// numbers, and a chart is a picture, never an input to a decision (DECISIONS D-063).

import type { CandleData, DecimalString, MarketListing } from "../../api/types";
import { pricePrecision } from "../../lib/decimal";

/** One bar as the chart draws it. JavaScript numbers: display only (D-063). */
export interface ChartCandle {
  /** UTC seconds since 1970 (lightweight-charts' UTCTimestamp). */
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  closed: boolean;
}

/** Open time in whole UTC seconds. */
function toSeconds(iso: string): number {
  return Math.floor(Date.parse(iso) / 1000);
}

export function toChartCandles(data: readonly CandleData[]): ChartCandle[] {
  return data.map((c) => ({
    time: toSeconds(c.open_time),
    open: Number(c.open),
    high: Number(c.high),
    low: Number(c.low),
    close: Number(c.close),
    volume: Number(c.volume),
    closed: c.closed,
  }));
}

/**
 * Merge REST history with live bars from the stream: one bar per open time, ascending. A live bar
 * replaces the history bar with the same open time (it is newer: the forming bar moved on, or it
 * has since closed). Times are compared as instants, not as text.
 */
export function mergeCandles(
  history: readonly CandleData[],
  live: readonly CandleData[],
): CandleData[] {
  const byTime = new Map<number, CandleData>();
  for (const bar of history) byTime.set(Date.parse(bar.open_time), bar);
  for (const bar of live) byTime.set(Date.parse(bar.open_time), bar);
  return [...byTime.entries()].sort((a, b) => a[0] - b[0]).map(([, bar]) => bar);
}

function sameBar(a: ChartCandle, b: ChartCandle): boolean {
  return (
    a.time === b.time &&
    a.open === b.open &&
    a.high === b.high &&
    a.low === b.low &&
    a.close === b.close &&
    a.volume === b.volume &&
    a.closed === b.closed
  );
}

/**
 * How the chart must redraw when its candles change (contract §12.5):
 * - "none":   nothing changed;
 * - "update": everything is the same except the last bar, which changed or was appended, so
 *             `series.update(last)` is enough (cheap, keeps the user's zoom and scroll);
 * - "set":    anything else, e.g. a bar closing while the next one starts changes two bars, and
 *             lightweight-charts can only update the newest bar, so the whole series is set again.
 */
export function chartDataChange(
  prev: readonly ChartCandle[],
  next: readonly ChartCandle[],
): "none" | "update" | "set" {
  if (next.length === prev.length) {
    if (next.length === 0) return "none";
    for (let i = 0; i < next.length - 1; i++) if (!sameBar(prev[i]!, next[i]!)) return "set";
    return sameBar(prev[next.length - 1]!, next[next.length - 1]!) ? "none" : "update";
  }
  if (next.length === prev.length + 1) {
    for (let i = 0; i < prev.length; i++) if (!sameBar(prev[i]!, next[i]!)) return "set";
    return "update";
  }
  return "set";
}

/** Index of the bar with this open time (UTC seconds) in an ascending list, or -1. */
export function indexOfTime(candles: readonly ChartCandle[], time: number): number {
  let lo = 0;
  let hi = candles.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const t = candles[mid]!.time;
    if (t === time) return mid;
    if (t < time) lo = mid + 1;
    else hi = mid - 1;
  }
  return -1;
}

/**
 * The chart's price format for a market: decimals from the tick size (and Hyperliquid's
 * significant-figure limit), and the smallest step the price scale moves by. When the
 * significant-figure rule shows fewer decimals than the tick has, the step grows to match, so the
 * scale never labels digits it does not show.
 */
export function chartPriceFormat(
  market: MarketListing,
  refPrice: DecimalString | null,
): { pricePrecision: number; minMove: number } {
  const precision = pricePrecision(market, refPrice);
  const tick = Number(market.tick_size);
  const step = 10 ** -precision;
  return { pricePrecision: precision, minMove: Math.max(tick, step) };
}

/** "#15803d" -> "rgba(21, 128, 61, 0.5)": translucent volume bars that do not hide the candles. */
export function withAlpha(color: string, alpha: number): string {
  const long = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(color);
  const short = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(color);
  const parts = long ? long.slice(1) : short ? short.slice(1).map((d) => d + d) : null;
  if (!parts) return color;
  const [r, g, b] = parts.map((h) => parseInt(h, 16));
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}
