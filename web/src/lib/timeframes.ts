// The chart timeframes, in the order of the timeframe bar (the same 8 as the reference screenshots
// and the engine's Timeframe type).

import type { Timeframe } from "../api/types";

export const TIMEFRAMES: readonly Timeframe[] = ["1m", "15m", "1h", "4h", "12h", "1d", "3d", "1w"];

/** Long names, for tooltips and screen readers ("1m" alone is ambiguous: minute or month?). */
export const TIMEFRAME_LABELS: Readonly<Record<Timeframe, string>> = {
  "1m": "1 minute",
  "15m": "15 minutes",
  "1h": "1 hour",
  "4h": "4 hours",
  "12h": "12 hours",
  "1d": "1 day",
  "3d": "3 days",
  "1w": "1 week",
};

export function isTimeframe(value: unknown): value is Timeframe {
  return typeof value === "string" && (TIMEFRAMES as readonly string[]).includes(value);
}
