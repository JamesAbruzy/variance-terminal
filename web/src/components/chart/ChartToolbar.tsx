// The chart's toolbar: the timeframe buttons, the EMA / Volume / RSI / Log toggles and the OHLC
// readout, in the reference screenshots' style (small square buttons, the active one shaded).

import type { CandleData, Timeframe } from "../../api/types";
import { formatDecimal } from "../../lib/format";
import { TIMEFRAMES, TIMEFRAME_LABELS } from "../../lib/timeframes";

const BUTTON =
  "num h-5 rounded border px-1.5 text-[11px] whitespace-nowrap aria-pressed:border-primary aria-pressed:bg-primary-soft aria-pressed:font-semibold aria-pressed:text-text";
const BUTTON_OFF = "border-transparent text-muted hover:text-text";

export function TimeframeBar({
  value,
  onChange,
}: {
  value: Timeframe;
  onChange: (timeframe: Timeframe) => void;
}) {
  return (
    <div role="group" aria-label="Timeframe" className="flex items-center gap-0.5">
      {TIMEFRAMES.map((tf) => (
        <button
          key={tf}
          type="button"
          aria-pressed={tf === value}
          title={TIMEFRAME_LABELS[tf]}
          onClick={() => onChange(tf)}
          className={`${BUTTON} ${tf === value ? "" : BUTTON_OFF}`}
        >
          {tf}
        </button>
      ))}
    </div>
  );
}

export interface ChartToggleState {
  ema: boolean;
  volume: boolean;
  rsi: boolean;
  log: boolean;
}

const TOGGLES: { key: keyof ChartToggleState; label: string; title: string }[] = [
  { key: "ema", label: "EMA", title: "EMA 20 and EMA 50 lines on the price" },
  { key: "volume", label: "Volume", title: "Volume bars at the bottom of the chart" },
  { key: "rsi", label: "RSI", title: "RSI 14 in its own pane under the chart" },
  { key: "log", label: "Log", title: "Logarithmic price scale" },
];

export function ChartToggles({
  value,
  onChange,
}: {
  value: ChartToggleState;
  onChange: (key: keyof ChartToggleState, on: boolean) => void;
}) {
  return (
    <div role="group" aria-label="Chart overlays" className="flex items-center gap-0.5">
      {TOGGLES.map((t) => (
        <button
          key={t.key}
          type="button"
          aria-pressed={value[t.key]}
          title={t.title}
          onClick={() => onChange(t.key, !value[t.key])}
          // Upper-case on screen like the reference ("VOLUME"); the accessible name stays "Volume".
          className={`${BUTTON} tracking-[.04em] uppercase ${value[t.key] ? "" : BUTTON_OFF}`}
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}

/**
 * "O 110.527 H 110.590 L 110.210 C 110.322 V 88.128" for the bar under the crosshair, or the
 * newest bar. The values are the bar's own strings, only formatted (no arithmetic, D-063): prices
 * padded to `priceDecimals`, the volume to `volumeDecimals` (never rounded; null = as given).
 */
export function OhlcReadout({
  candle,
  priceDecimals = null,
  volumeDecimals = null,
}: {
  candle: CandleData | undefined;
  priceDecimals?: number | null;
  volumeDecimals?: number | null;
}) {
  const fields: [string, string | null, number | null][] = [
    ["O", candle?.open ?? null, priceDecimals],
    ["H", candle?.high ?? null, priceDecimals],
    ["L", candle?.low ?? null, priceDecimals],
    ["C", candle?.close ?? null, priceDecimals],
    ["V", candle?.volume ?? null, volumeDecimals],
  ];
  return (
    <div
      data-testid="ohlc-readout"
      className="num flex flex-wrap items-center gap-x-2 text-[11px] text-muted"
    >
      {fields.map(([label, value, decimals], i) => (
        // The space between items is for screen readers and copy-paste; flex spacing is visual.
        <span key={label}>
          {i > 0 ? " " : null}
          {label} <span className="text-text">{formatDecimal(value, decimals)}</span>
        </span>
      ))}
      {candle && !candle.closed ? (
        <span title="This bar is still forming: its values change until it closes."> forming</span>
      ) : null}
    </div>
  );
}
