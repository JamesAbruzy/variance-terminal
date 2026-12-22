// The chart page's remembered settings: timeframe and the four toggles, kept in localStorage so
// the chart opens the way it was left. Storage may be unavailable (safeGet / safeSet), and an old
// or hand-edited value must never break the page, so every field is checked on the way in.

import type { Timeframe } from "../api/types";
import { safeGet, safeSet } from "./storage";
import { isTimeframe } from "./timeframes";

/** Versioned key: a future incompatible shape gets a new key instead of misreading this one. */
export const CHART_PREFS_KEY = "tt.chart.v1";

export interface ChartPrefs {
  timeframe: Timeframe;
  ema: boolean;
  volume: boolean;
  rsi: boolean;
  log: boolean;
}

export const DEFAULT_CHART_PREFS: Readonly<ChartPrefs> = {
  timeframe: "15m",
  ema: true,
  volume: true,
  rsi: false,
  log: false,
};

export function readChartPrefs(): ChartPrefs {
  const prefs: ChartPrefs = { ...DEFAULT_CHART_PREFS };
  const raw = safeGet(CHART_PREFS_KEY);
  if (raw === null) return prefs;
  let stored: unknown;
  try {
    stored = JSON.parse(raw);
  } catch {
    return prefs;
  }
  if (typeof stored !== "object" || stored === null) return prefs;
  const s = stored as Record<string, unknown>;
  if (isTimeframe(s.timeframe)) prefs.timeframe = s.timeframe;
  for (const key of ["ema", "volume", "rsi", "log"] as const) {
    if (typeof s[key] === "boolean") prefs[key] = s[key];
  }
  return prefs;
}

export function writeChartPrefs(prefs: ChartPrefs): void {
  safeSet(CHART_PREFS_KEY, JSON.stringify(prefs));
}
