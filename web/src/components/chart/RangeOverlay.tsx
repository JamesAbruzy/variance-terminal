// The grid editor's range overlay: an SVG drawn on top of the candle chart's main pane (never on
// the chart's canvas), showing the grid's price range as a shaded band between two lines, one bar
// per rung (its length is the rung's capital; blue = resting now, green/grey = waiting, amber =
// holding for a running grid) and the current-price line. When `editable`, the two lines and the
// band's middle handle can be dragged, and the lines can be moved with the arrow keys.
//
// The overlay never turns a pixel into a price itself: every gesture is reported as a RangeEdit
// carrying the chart's own price under the pointer, and the editor applies it with the grid
// maths' applyRangeEdit, which snaps it to the market's price step (contract §7.13, §11.5).
//
// A drag holds the chart's price scale still: the pixel-to-price conversion is frozen when the
// drag starts (freezePriceScale), and the autoscale that keeps the range in view is only updated
// once the drag ends. Without that, every applied edit rescaled the chart, the same pointer row
// then meant a further-out price, and the line ran away from the pointer.

import { useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from "react";
import type { AutoscaleInfo } from "lightweight-charts";
import type { RangeEdit } from "../../lib/grid";
import type { CandleChartApi } from "./CandleChart";
import {
  freezePriceScale,
  overlayGeometry,
  sameGeometry,
  type OverlayGeometry,
  type OverlayRung,
} from "./overlayGeometry";

export type { OverlayRung } from "./overlayGeometry";

export interface RangeOverlayProps {
  api: CandleChartApi | null;
  /** Canonical decimal strings (from the preview's ladder). */
  rangeMin: string | null;
  rangeMax: string | null;
  /** The mid line. */
  refPrice: string | null;
  rungs: readonly OverlayRung[];
  /** e.g. "104.150 -5.6%": the price padded to the tick, then its distance from the price. */
  minLabel: string | null;
  maxLabel: string | null;
  editable: boolean;
  /** The editor applies it with applyRangeEdit. */
  onEdit: (edit: RangeEdit) => void;
  /** Drawn faded: the editor shows its last valid preview while a field has an error. */
  dimmed?: boolean;
  className?: string;
}

/** Each bar's colour: blue resting, green/grey waiting, amber holding (a running grid only). */
const BAR_FILL: Record<OverlayRung["status"], string> = {
  resting: "var(--color-resting)",
  waiting: "var(--color-waiting)",
  holding: "var(--color-holding)",
};

/** A rung's bar is at most this share of the pane's width. */
export const MAX_BAR_FRACTION = 0.45;
/** The autoscale keeps this much room above and below the range (2 % of the price). */
const AUTOSCALE_PADDING = 0.02;
/** Half the height of a line's grab area, in pixels: easier to catch than the 2 px line. */
const GRAB_HALF_PX = 5;

// requestAnimationFrame, with a ~60 fps timer where it does not exist (some test environments).
const raf = (cb: () => void): number =>
  typeof window.requestAnimationFrame === "function"
    ? window.requestAnimationFrame(cb)
    : window.setTimeout(cb, 16);
const cancelRaf = (id: number): void => {
  if (typeof window.cancelAnimationFrame === "function") window.cancelAnimationFrame(id);
  else window.clearTimeout(id);
};

/** A pointer row (pixels from the pane's top) as a chart price, on the scale a drag started with. */
type FrozenScale = (y: number) => number | null;

/** How a drag starts: a line, or the band's handle with both lines' pixel rows at that moment. */
type DragStart = { kind: "min" | "max" } | { kind: "move"; minY: number; maxY: number };

type Drag =
  | { kind: "min" | "max"; toPrice: FrozenScale }
  | { kind: "move"; toPrice: FrozenScale; startY: number; minY: number; maxY: number };

/** What the component re-renders for while a drag is on: the range the chart's scale keeps. */
interface ActiveDrag {
  kind: Drag["kind"];
  scaleMin: string | null;
  scaleMax: string | null;
}

const EMPTY: OverlayGeometry = {
  band: null,
  minLine: null,
  maxLine: null,
  midLine: null,
  bars: [],
};

/** Chart number of a decimal string, for the autoscale range only (pixels, not money). */
function chartNumber(value: string | null): number | null {
  if (value === null || value.trim() === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

export function RangeOverlay({
  api,
  rangeMin,
  rangeMax,
  refPrice,
  rungs,
  minLabel,
  maxLabel,
  editable,
  onEdit,
  dimmed = false,
  className = "",
}: RangeOverlayProps) {
  const [geometry, setGeometry] = useState<OverlayGeometry>(EMPTY);
  const [pane, setPane] = useState({ width: 0, height: 0 });
  const rootRef = useRef<HTMLDivElement>(null);
  // The drag itself (read by the pointer handlers) and, as state, what rendering needs of it.
  const drag = useRef<Drag | null>(null);
  const [activeDrag, setActiveDrag] = useState<ActiveDrag | null>(null);
  // Gestures waiting for the next animation frame: at most one edit is applied per frame.
  const queue = useRef<RangeEdit[]>([]);

  // The newest props, for the animation-frame loop (started once per chart).
  const latest = useRef({ rangeMin, rangeMax, refPrice, rungs, onEdit });
  useEffect(() => {
    latest.current = { rangeMin, rangeMax, refPrice, rungs, onEdit };
  });

  // Once per animation frame: recompute where everything sits (the chart's price scale moves when
  // the user pans or zooms, and it has no change event), re-render only when a number changed,
  // and apply the oldest queued gesture.
  useEffect(() => {
    if (!api) return;
    let frame = 0;
    const tick = () => {
      const p = latest.current;
      const size = api.chart.paneSize(0);
      const next = overlayGeometry(
        {
          rangeMin: p.rangeMin,
          rangeMax: p.rangeMax,
          refPrice: p.refPrice,
          rungs: p.rungs,
          paneWidth: size.width,
          maxBarFraction: MAX_BAR_FRACTION,
        },
        (price) => api.candleSeries.priceToCoordinate(price),
      );
      setGeometry((prev) => (sameGeometry(prev, next) ? prev : next));
      setPane((prev) => (prev.width === size.width && prev.height === size.height ? prev : size));
      const edit = queue.current.shift();
      if (edit) p.onEdit(edit);
      frame = raf(tick);
    };
    frame = raf(tick);
    return () => cancelRaf(frame);
  }, [api]);

  // Keep the whole range in view: the candle series' autoscale is widened to include the range
  // (plus 2 % padding), and set back to the library's default when the overlay goes away.
  // Re-applied when the range changes, which also makes the chart rescale at once; during a drag
  // it keeps the range the drag started with, and catches up when the drag ends.
  const scaleMin = activeDrag ? activeDrag.scaleMin : rangeMin;
  const scaleMax = activeDrag ? activeDrag.scaleMax : rangeMax;
  useEffect(() => {
    if (!api) return;
    const series = api.candleSeries;
    const lo = chartNumber(scaleMin);
    const hi = chartNumber(scaleMax);
    series.applyOptions({
      autoscaleInfoProvider: (original: () => AutoscaleInfo | null): AutoscaleInfo | null => {
        const base = original();
        if (lo === null || hi === null) return base;
        const min = lo * (1 - AUTOSCALE_PADDING);
        const max = hi * (1 + AUTOSCALE_PADDING);
        const range = base?.priceRange;
        return {
          ...base,
          priceRange: range
            ? { minValue: Math.min(range.minValue, min), maxValue: Math.max(range.maxValue, max) }
            : { minValue: min, maxValue: max },
        };
      },
    });
    return () => {
      try {
        series.applyOptions({ autoscaleInfoProvider: undefined });
      } catch {
        // The chart was already removed (it unmounts together with the overlay): nothing to undo.
      }
    };
  }, [api, scaleMin, scaleMax]);

  // A drag ends on any pointer release or cancel, wherever it happens: the handle that started
  // it may have been re-rendered or scrolled away, and a drag left "on" would hold the scale.
  useEffect(() => {
    if (!activeDrag) return;
    const end = () => {
      drag.current = null;
      setActiveDrag(null);
    };
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
    return () => {
      window.removeEventListener("pointerup", end);
      window.removeEventListener("pointercancel", end);
    };
  }, [activeDrag]);

  /** Queue a gesture; consecutive drag positions collapse into the newest one. */
  const queueEdit = (edit: RangeEdit) => {
    const q = queue.current;
    const last = q[q.length - 1];
    if (last && last.kind === edit.kind && edit.kind !== "step") q[q.length - 1] = edit;
    else q.push(edit);
  };

  /** The pointer's row inside the pane. */
  const pointerY = (e: PointerEvent<HTMLElement>): number => {
    const top = rootRef.current?.getBoundingClientRect().top ?? 0;
    return e.clientY - top;
  };

  /**
   * Start a line drag ("min" / "max") or a band drag ("move", with the lines' rows now). The
   * chart's scale is frozen first; a chart that cannot convert pixels yet ignores the gesture.
   */
  const startDrag = (e: PointerEvent<HTMLElement>, start: DragStart) => {
    e.preventDefault();
    if (!api) return;
    const series = api.candleSeries;
    const toPrice = freezePriceScale((y) => series.coordinateToPrice(y), pane.height);
    if (!toPrice) return;
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // Not supported here (tests): moves still arrive on the handle itself.
    }
    drag.current =
      start.kind === "move"
        ? { ...start, toPrice, startY: e.clientY }
        : { kind: start.kind, toPrice };
    setActiveDrag({ kind: start.kind, scaleMin: rangeMin, scaleMax: rangeMax });
  };

  const onPointerMove = (e: PointerEvent<HTMLElement>) => {
    const d = drag.current;
    if (!d) return;
    if (d.kind === "move") {
      // Both lines move by the same number of pixels on the frozen scale, so the band keeps its
      // width (its price width on a normal scale, its ratio on a log scale).
      const dy = e.clientY - d.startY;
      const minChartPrice = d.toPrice(d.minY + dy);
      const maxChartPrice = d.toPrice(d.maxY + dy);
      if (minChartPrice === null || maxChartPrice === null) return;
      queueEdit({ kind: "move", minChartPrice, maxChartPrice });
      return;
    }
    const chartPrice = d.toPrice(pointerY(e));
    if (chartPrice !== null) queueEdit({ kind: d.kind, chartPrice });
  };

  const endDrag = (e: PointerEvent<HTMLElement>) => {
    drag.current = null;
    setActiveDrag(null);
    try {
      e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      // Nothing was captured.
    }
  };

  const onLineKey = (edge: "min" | "max") => (e: KeyboardEvent<HTMLElement>) => {
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    e.preventDefault();
    queueEdit({ kind: "step", edge, direction: e.key === "ArrowUp" ? 1 : -1, big: e.shiftKey });
  };

  const { band, minLine, maxLine, midLine, bars } = geometry;
  // A line scrolled out of the pane keeps its band (clipped by the SVG) but hides its handle,
  // which would otherwise float over the time axis. The line being dragged keeps its handle (the
  // root clips it): the handle holds the pointer capture until the drag ends.
  const shown = (edge: "min" | "max", line: { y: number } | null): line is { y: number } =>
    line !== null && ((line.y >= 0 && line.y <= pane.height) || activeDrag?.kind === edge);
  const lines: { edge: "min" | "max"; line: { y: number } | null; label: string | null }[] = [
    { edge: "max", line: maxLine, label: maxLabel },
    { edge: "min", line: minLine, label: minLabel },
  ];

  return (
    <div
      ref={rootRef}
      data-testid="range-overlay"
      data-dimmed={dimmed || undefined}
      // z-10: the chart library gives its canvases a z-index, which would paint over us.
      className={`pointer-events-none absolute top-0 left-0 z-10 overflow-hidden ${
        dimmed ? "opacity-50" : ""
      } ${className}`}
      style={{ width: pane.width, height: pane.height }}
    >
      <svg width={pane.width} height={pane.height} className="absolute inset-0" aria-hidden="true">
        {band ? (
          <rect
            data-testid="range-band"
            x={0}
            y={band.top}
            width={pane.width}
            height={Math.max(0, band.bottom - band.top)}
            fill="var(--color-resting)"
            fillOpacity={0.08}
          />
        ) : null}
        {bars.map((bar, i) => (
          <rect
            key={i}
            data-testid="rung-bar"
            data-status={bar.status}
            x={0}
            y={bar.y}
            width={bar.width}
            height={bar.height}
            fill={BAR_FILL[bar.status]}
            stroke={bar.flagged ? "var(--color-danger)" : undefined}
            strokeWidth={bar.flagged ? 1 : undefined}
          />
        ))}
        {midLine ? (
          <line
            data-testid="mid-line"
            x1={0}
            x2={pane.width}
            y1={midLine.y}
            y2={midLine.y}
            stroke="var(--color-muted)"
            strokeWidth={1}
            strokeDasharray="2 3"
          />
        ) : null}
        {lines.map(({ edge, line }) =>
          line ? (
            <line
              key={edge}
              data-testid={`range-line-${edge}`}
              x1={0}
              x2={pane.width}
              y1={line.y}
              y2={line.y}
              stroke="var(--color-primary)"
              strokeWidth={2}
            />
          ) : null,
        )}
      </svg>

      {midLine && midLine.y >= 0 && midLine.y <= pane.height ? (
        <span
          className="num absolute right-1 -translate-y-1/2 rounded bg-panel px-1 text-[10px] text-muted"
          style={{ top: midLine.y }}
        >
          mid
        </span>
      ) : null}

      {lines.map(({ edge, line, label }) =>
        shown(edge, line) ? (
          <div
            key={edge}
            role={editable ? "slider" : undefined}
            tabIndex={editable ? 0 : undefined}
            aria-label={edge === "min" ? "Range bottom" : "Range top"}
            aria-valuetext={label ?? undefined}
            aria-orientation={editable ? "vertical" : undefined}
            data-testid={`range-handle-${edge}`}
            onPointerDown={editable ? (e) => startDrag(e, { kind: edge }) : undefined}
            onPointerMove={editable ? onPointerMove : undefined}
            onPointerUp={editable ? endDrag : undefined}
            onPointerCancel={editable ? endDrag : undefined}
            onKeyDown={editable ? onLineKey(edge) : undefined}
            className={`absolute left-0 w-full touch-none ${
              editable ? "pointer-events-auto cursor-ns-resize" : ""
            } focus-visible:outline-2 focus-visible:outline-primary`}
            style={{ top: line.y - GRAB_HALF_PX, height: GRAB_HALF_PX * 2 }}
          >
            {label ? (
              <span className="num absolute top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2 rounded-full border border-primary bg-bg px-1.5 text-[11px] font-semibold whitespace-nowrap text-text">
                {label}
              </span>
            ) : null}
          </div>
        ) : null,
      )}

      {editable && band && minLine && maxLine ? (
        <div
          data-testid="range-move-handle"
          title="Drag to move the whole range"
          onPointerDown={(e) => startDrag(e, { kind: "move", minY: minLine.y, maxY: maxLine.y })}
          onPointerMove={onPointerMove}
          onPointerUp={endDrag}
          onPointerCancel={endDrag}
          className="num pointer-events-auto absolute left-1/2 -translate-x-1/2 -translate-y-1/2 cursor-move touch-none rounded border border-border bg-bg px-1 text-[11px] leading-none text-muted select-none"
          style={{ top: (band.top + band.bottom) / 2 }}
        >
          ⋯
        </div>
      ) : null}
    </div>
  );
}
