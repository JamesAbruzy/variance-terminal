// The grid editor's chart: the Phase 2 candle chart (same timeframes, toggles and stored
// preferences as the chart page) with the range overlay on top (Phase 3 §11.4, §11.5).
//
// Phase 4 (§12.5): for a running grid whose draft is unchanged, the overlay and the split bar show
// the grid's live state (`runtime`) instead of the draft's preview: blue bids resting now, amber
// rungs holding inventory, green rungs waiting. Once the draft differs, the preview is back.

import { useMemo, useState } from "react";
import type { MarketListing, PreviewResult } from "../../api/types";
import { useChartCandles } from "../../hooks/useChartCandles";
import { readChartPrefs, writeChartPrefs, type ChartPrefs } from "../../lib/chartPrefs";
import { pctFrom, type RangeEdit } from "../../lib/grid";
import { GRID_TIPS } from "../../lib/gridTips";
import { displayPrice } from "../../lib/gridUi";
import { sizeDecimals } from "../../lib/markets";
import { CandleChart, type CandleChartApi } from "../chart/CandleChart";
import { ChartToggles, OhlcReadout, TimeframeBar } from "../chart/ChartToolbar";
import { chartPriceFormat, toChartCandles } from "../chart/chartData";
import { RangeOverlay, type OverlayRung } from "../chart/RangeOverlay";
import type { RuntimeSplit } from "../../lib/gridRuntime";
import { SectionLabel } from "../ui/SectionLabel";
import { CapitalSplitBar } from "./PreviewPanels";

/** "104.150 -5.6%": a range edge padded to the tick, then how far it is from the price. */
function edgeLabel(price: string | undefined, ref: string | null, tick: string): string | null {
  if (price === undefined) return null;
  const shown = displayPrice(price, tick);
  if (ref === null) return shown;
  try {
    return `${shown} ${pctFrom(price, ref)}%`;
  } catch {
    return shown;
  }
}

/** A running grid's live state, as the chart shows it (built by the editor from the runtime). */
export interface RuntimeChartView {
  /** Every rung of the current ladder and the carry-over ones, lowest price first. */
  rungs: OverlayRung[];
  rangeMin: string | null;
  rangeMax: string | null;
  /** The engine's reference price (null: use the preview's). */
  refPrice: string | null;
  split: RuntimeSplit;
  /** "Running: 4 resting · 1 holding · 0 parked · 14 cycles". */
  line: string;
}

export function GridChart({
  meta,
  preview,
  totalUsd,
  dimmed,
  onEdit,
  runtime = null,
}: {
  meta: MarketListing;
  /** The preview on screen (the last valid one while the draft has errors); null = none yet. */
  preview: PreviewResult | null;
  /** The total size of the settings `preview` was built from (not the half-typed field). */
  totalUsd: string | null;
  /** `preview` is the last valid one, not the draft's: the split bar and overlay fade. */
  dimmed: boolean;
  onEdit: (edit: RangeEdit) => void;
  /** A running grid's live state; when set, it is drawn instead of the preview. */
  runtime?: RuntimeChartView | null;
}) {
  const [prefs, setPrefs] = useState<ChartPrefs>(readChartPrefs);
  const [api, setApi] = useState<CandleChartApi | null>(null);
  const [hover, setHover] = useState<number | null>(null);
  const { candles, historyPending, historyError, streamError } = useChartCandles(
    meta.venue,
    meta.symbol,
    prefs.timeframe,
  );
  const chartCandles = useMemo(() => toChartCandles(candles), [candles]);
  const ref = runtime?.refPrice ?? preview?.ref_price ?? null;
  const format = chartPriceFormat(meta, ref ?? candles[candles.length - 1]?.close ?? null);
  const shownBar = (hover !== null ? candles[hover] : undefined) ?? candles[candles.length - 1];

  const updatePrefs = (next: ChartPrefs) => {
    setPrefs(next);
    writeChartPrefs(next);
  };

  // A rung is outlined in red when the maths found a problem with it (too small, colliding).
  const previewRungs: OverlayRung[] = useMemo(() => {
    const flagged = new Set(
      (preview?.issues ?? []).flatMap((i) => (i.rung === null ? [] : [i.rung])),
    );
    return (preview?.rungs ?? []).map((r) => ({
      price: r.price,
      notionalUsd: r.notional_usd,
      status: r.status,
      flagged: flagged.has(r.index),
    }));
  }, [preview]);
  const rungs = runtime?.rungs ?? previewRungs;
  const rangeMin = runtime ? runtime.rangeMin : (preview?.ladder.range_min ?? null);
  const rangeMax = runtime ? runtime.rangeMax : (preview?.ladder.range_max ?? null);
  // The edge labels name the lowest and highest rung's price (the range a grid really trades).
  const first = runtime ? (runtime.rangeMin ?? undefined) : preview?.rungs[0]?.price;
  const last = runtime
    ? (runtime.rangeMax ?? undefined)
    : preview?.rungs[preview.rungs.length - 1]?.price;

  return (
    <section aria-label="Range chart" className="flex min-w-0 flex-col gap-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <SectionLabel tip={GRID_TIPS.range}>Range</SectionLabel>
        <TimeframeBar
          value={prefs.timeframe}
          onChange={(timeframe) => {
            setHover(null);
            updatePrefs({ ...prefs, timeframe });
          }}
        />
      </div>
      {runtime ? (
        <CapitalSplitBar
          restingUsd={runtime.split.resting}
          holdingUsd={runtime.split.holding}
          waitingUsd={runtime.split.waiting}
          totalUsd={runtime.split.total}
        />
      ) : (
        <CapitalSplitBar
          restingUsd={preview?.stats.resting_now_usd ?? null}
          waitingUsd={preview?.stats.waiting_usd ?? null}
          totalUsd={totalUsd}
          dimmed={dimmed}
        />
      )}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <OhlcReadout
          candle={shownBar}
          priceDecimals={format.pricePrecision}
          volumeDecimals={sizeDecimals(meta)}
        />
        <ChartToggles value={prefs} onChange={(key, on) => updatePrefs({ ...prefs, [key]: on })} />
      </div>
      <div className="relative">
        <CandleChart
          className="h-[420px] w-full"
          candles={chartCandles}
          pricePrecision={format.pricePrecision}
          minMove={format.minMove}
          showEma={prefs.ema}
          showVolume={prefs.volume}
          showRsi={prefs.rsi}
          logScale={prefs.log}
          onCrosshair={setHover}
          onReady={setApi}
        />
        <RangeOverlay
          api={api}
          rangeMin={rangeMin}
          rangeMax={rangeMax}
          refPrice={ref}
          rungs={rungs}
          minLabel={edgeLabel(first, ref, meta.tick_size)}
          maxLabel={edgeLabel(last, ref, meta.tick_size)}
          editable={preview !== null}
          onEdit={onEdit}
          dimmed={runtime ? false : dimmed}
        />
        {historyPending && candles.length === 0 ? (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center text-[12px] text-muted">
            Loading…
          </div>
        ) : null}
      </div>
      {runtime ? (
        <p data-testid="running-line" className="num m-0 text-[12px] font-medium">
          {runtime.line}
        </p>
      ) : null}
      {historyError ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          {historyError}
        </p>
      ) : null}
      {streamError ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          Live candles: {streamError}
        </p>
      ) : null}
    </section>
  );
}
