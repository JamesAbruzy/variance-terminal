// A stand-in for lightweight-charts in tests (jsdom has no canvas). It records what the app asks
// of the chart, so tests can check series, options, data and panes, and fire crosshair moves.
//
// Use in a test file:
//   vi.mock("lightweight-charts", () => import("../../test/lightweightChartsMock"));
//   import { fakeCharts, resetFakeCharts } from "../../test/lightweightChartsMock";
//
// Plain functions and classes, not vi.fn(): the test config restores mocks before every test,
// which would wipe a vi.fn() implementation.

export const ColorType = { Solid: "solid", VerticalGradient: "gradient" } as const;
export const CrosshairMode = { Normal: 0, Magnet: 1, Hidden: 2, MagnetOHLC: 3 } as const;
export const LineStyle = {
  Solid: 0,
  Dotted: 1,
  Dashed: 2,
  LargeDashed: 3,
  SparseDotted: 4,
} as const;
export const PriceScaleMode = {
  Normal: 0,
  Logarithmic: 1,
  Percentage: 2,
  IndexedTo100: 3,
} as const;

export const CandlestickSeries = { type: "Candlestick" } as const;
export const HistogramSeries = { type: "Histogram" } as const;
export const LineSeries = { type: "Line" } as const;

type Options = Record<string, unknown>;

export class FakePriceLine {
  options: Options;
  constructor(options: Options) {
    this.options = { ...options };
  }
  applyOptions(options: Options): void {
    this.options = { ...this.options, ...options };
  }
}

/**
 * The fake price scale: a straight line from `top` (price at y = 0) down to `bottom` (price at
 * y = height). Phase 3's range overlay converts prices to pixels and back through it.
 */
export interface FakeScale {
  top: number;
  bottom: number;
  width: number;
  height: number;
}

export const DEFAULT_FAKE_SCALE: Readonly<FakeScale> = {
  top: 120,
  bottom: 100,
  width: 800,
  height: 400,
};

export class FakeSeries {
  readonly type: string;
  options: Options;
  readonly paneIndex: number;
  data: unknown[] = [];
  setDataCalls = 0;
  readonly updates: unknown[] = [];
  readonly priceLines: FakePriceLine[] = [];
  readonly priceScaleOptions: Options[] = [];
  /** Every applyOptions call, in order (the overlay sets and removes autoscaleInfoProvider). */
  readonly appliedOptions: Options[] = [];
  private readonly chart: FakeChart | null;

  constructor(type: string, options: Options, paneIndex: number, chart: FakeChart | null = null) {
    this.type = type;
    this.options = { ...options };
    this.paneIndex = paneIndex;
    this.chart = chart;
  }
  applyOptions(options: Options): void {
    this.appliedOptions.push(options);
    this.options = { ...this.options, ...options };
    if ("autoscaleInfoProvider" in options) this.chart?.autoscale(options.autoscaleInfoProvider);
  }
  /** Linear mapping on the chart's FakeScale; null before any data, like the real library. */
  priceToCoordinate(price: number): number | null {
    const s = this.chart?.scale ?? DEFAULT_FAKE_SCALE;
    if (this.chart?.noCoordinates) return null;
    return ((s.top - price) / (s.top - s.bottom)) * s.height;
  }
  coordinateToPrice(y: number): number | null {
    const s = this.chart?.scale ?? DEFAULT_FAKE_SCALE;
    if (this.chart?.noCoordinates) return null;
    return s.top - (y / s.height) * (s.top - s.bottom);
  }
  setData(data: unknown[]): void {
    this.data = data;
    this.setDataCalls += 1;
  }
  update(bar: unknown): void {
    this.updates.push(bar);
  }
  priceScale() {
    return {
      applyOptions: (options: Options) => {
        this.priceScaleOptions.push(options);
      },
    };
  }
  createPriceLine(options: Options): FakePriceLine {
    const line = new FakePriceLine(options);
    this.priceLines.push(line);
    return line;
  }
}

interface FakeCrosshairParams {
  time?: number;
  point?: { x: number; y: number };
  seriesData: Map<unknown, unknown>;
}

export class FakeChart {
  readonly container: HTMLElement;
  readonly createOptions: Options;
  readonly appliedOptions: Options[] = [];
  readonly series: FakeSeries[] = [];
  readonly removedSeries: FakeSeries[] = [];
  readonly removedPanes: number[] = [];
  paneCount = 1;
  removed = false;
  /** The price scale the series' coordinate conversions use; tests may change it. */
  scale: FakeScale = { ...DEFAULT_FAKE_SCALE };
  /** Simulate a chart that cannot place prices yet (priceToCoordinate returns null). */
  noCoordinates = false;
  /**
   * Opt-in: the candles' own price range. When set, setting a series' autoscaleInfoProvider
   * rescales `scale` to what the provider returns for these candles, as the real chart does at
   * once (removing the provider goes back to the candles' range). Unset, the scale only changes
   * when a test sets it.
   */
  autoscaleBase: { minValue: number; maxValue: number } | null = null;
  private readonly crosshairHandlers = new Set<(p: FakeCrosshairParams) => void>();

  constructor(container: HTMLElement, options: Options) {
    this.container = container;
    this.createOptions = options;
  }
  addSeries(definition: { type: string }, options: Options = {}, paneIndex = 0): FakeSeries {
    const s = new FakeSeries(definition.type, options, paneIndex, this);
    this.series.push(s);
    this.paneCount = Math.max(this.paneCount, paneIndex + 1);
    return s;
  }
  removeSeries(series: FakeSeries): void {
    const i = this.series.indexOf(series);
    if (i < 0) throw new Error("Series not found");
    this.series.splice(i, 1);
    this.removedSeries.push(series);
  }
  panes() {
    return Array.from({ length: this.paneCount }, () => ({ setStretchFactor: () => {} }));
  }
  removePane(index: number): void {
    this.removedPanes.push(index);
    this.paneCount -= 1;
  }
  applyOptions(options: Options): void {
    this.appliedOptions.push(options);
  }
  paneSize(): { width: number; height: number } {
    return { width: this.scale.width, height: this.scale.height };
  }
  subscribeCrosshairMove(handler: (p: FakeCrosshairParams) => void): void {
    this.crosshairHandlers.add(handler);
  }
  unsubscribeCrosshairMove(handler: (p: FakeCrosshairParams) => void): void {
    this.crosshairHandlers.delete(handler);
  }
  remove(): void {
    this.removed = true;
  }
  /** Rescale like the real chart when a series' autoscaleInfoProvider changes (see autoscaleBase). */
  autoscale(provider: unknown): void {
    const base = this.autoscaleBase;
    if (!base) return;
    type Range = { minValue: number; maxValue: number };
    const info =
      typeof provider === "function"
        ? (provider as (original: () => { priceRange: Range }) => { priceRange?: Range } | null)(
            () => ({ priceRange: { ...base } }),
          )
        : null;
    const range = info?.priceRange ?? base;
    this.scale = { ...this.scale, top: range.maxValue, bottom: range.minValue };
  }

  // ---- test helpers -------------------------------------------------------------------------

  /** Move the crosshair over the bar with this open time (UTC seconds). */
  hover(time: number): void {
    for (const h of this.crosshairHandlers)
      h({ time, point: { x: 10, y: 10 }, seriesData: new Map() });
  }
  /** The cursor leaves the chart. */
  leave(): void {
    for (const h of this.crosshairHandlers) h({ seriesData: new Map() });
  }
  seriesOfType(type: string): FakeSeries[] {
    return this.series.filter((s) => s.type === type);
  }
  get crosshairSubscribers(): number {
    return this.crosshairHandlers.size;
  }
}

/** Every chart created since the last reset, oldest first. */
export const fakeCharts: FakeChart[] = [];

export function resetFakeCharts(): void {
  fakeCharts.length = 0;
}

export function lastFakeChart(): FakeChart {
  const chart = fakeCharts[fakeCharts.length - 1];
  if (!chart) throw new Error("no chart was created");
  return chart;
}

export function createChart(container: HTMLElement, options: Options = {}): FakeChart {
  const chart = new FakeChart(container, options);
  fakeCharts.push(chart);
  return chart;
}
