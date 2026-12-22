import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AutoscaleInfo } from "lightweight-charts";
import type { RangeEdit } from "../../lib/grid";
import {
  createChart,
  lastFakeChart,
  resetFakeCharts,
  CandlestickSeries,
} from "../../test/lightweightChartsMock";
import type { CandleChartApi } from "./CandleChart";
import { RangeOverlay, type RangeOverlayProps } from "./RangeOverlay";

/** A fake chart and its candle series, as CandleChart's onReady would hand them over. */
function fakeApi(): CandleChartApi {
  const chart = createChart(document.createElement("div"));
  const candleSeries = chart.addSeries(CandlestickSeries, {}, 0);
  return { chart, candleSeries } as unknown as CandleChartApi;
}

function renderOverlay(props: Partial<RangeOverlayProps> = {}) {
  const onEdit = vi.fn<(edit: RangeEdit) => void>();
  const api = fakeApi();
  const all: RangeOverlayProps = {
    api,
    // The fake scale shows 100 (bottom) to 120 (top) over 400 px: 20 px per 1.00.
    rangeMin: "104",
    rangeMax: "116",
    refPrice: "110",
    rungs: [
      { price: "104", notionalUsd: "40", status: "waiting", flagged: false },
      { price: "108", notionalUsd: "40", status: "resting", flagged: true },
    ],
    minLabel: "104.000 -5.5%",
    maxLabel: "116.000 +5.5%",
    editable: true,
    onEdit,
    ...props,
  };
  const view = render(<RangeOverlay {...all} />);
  return { onEdit, api, view, props: all };
}

/**
 * The overlay inside a stand-in editor that applies every edit to its range at once (no tick
 * snapping), so the range, and with it the chart's autoscale, changes during a drag as it does in
 * the real editor.
 */
function EditingHarness({
  api,
  onEdit,
}: {
  api: CandleChartApi;
  onEdit: (edit: RangeEdit) => void;
}) {
  const [range, setRange] = useState({ min: "104", max: "116" });
  return (
    <RangeOverlay
      api={api}
      rangeMin={range.min}
      rangeMax={range.max}
      refPrice="110"
      rungs={[]}
      minLabel="bottom"
      maxLabel="top"
      editable
      onEdit={(edit) => {
        onEdit(edit);
        if (edit.kind === "min") setRange((r) => ({ ...r, min: String(edit.chartPrice) }));
        if (edit.kind === "max") setRange((r) => ({ ...r, max: String(edit.chartPrice) }));
        if (edit.kind === "move") {
          setRange({ min: String(edit.minChartPrice), max: String(edit.maxChartPrice) });
        }
      }}
    />
  );
}

function renderHarness(setup: (chart: ReturnType<typeof lastFakeChart>) => void = () => {}) {
  const onEdit = vi.fn<(edit: RangeEdit) => void>();
  const api = fakeApi();
  setup(lastFakeChart());
  render(<EditingHarness api={api} onEdit={onEdit} />);
  return { onEdit, chart: lastFakeChart() };
}

describe("RangeOverlay", () => {
  beforeEach(() => resetFakeCharts());

  it("draws the band, the lines, the mid line and one bar per rung, over the pane", async () => {
    renderOverlay();
    // The geometry is computed on the next animation frame.
    await waitFor(() => expect(screen.getAllByTestId("rung-bar")).toHaveLength(2));
    const overlay = screen.getByTestId("range-overlay");
    expect(overlay.style.width).toBe("800px");
    expect(overlay.style.height).toBe("400px");
    expect(overlay).toHaveClass("pointer-events-none");
    const band = screen.getByTestId("range-band");
    expect(band.getAttribute("y")).toBe("80"); // 116
    expect(band.getAttribute("height")).toBe("240"); // down to 104 at y = 320
    expect(screen.getByTestId("mid-line").getAttribute("y1")).toBe("200");
    const [waiting, resting] = screen.getAllByTestId("rung-bar");
    expect(waiting!.getAttribute("fill")).toBe("var(--color-waiting)");
    expect(resting!.getAttribute("fill")).toBe("var(--color-resting)");
    expect(resting!.getAttribute("stroke")).toBe("var(--color-danger)"); // flagged
    expect(waiting!.getAttribute("width")).toBe("360"); // 0.45 of 800
    expect(screen.getByTestId("range-overlay")).not.toHaveClass("opacity-50");
    expect(screen.getByRole("slider", { name: "Range top" })).toHaveAttribute(
      "aria-valuetext",
      "116.000 +5.5%",
    );
    expect(screen.getByText("104.000 -5.5%")).toBeVisible();
  });

  it("arrow keys step an edge: up / down, and Shift for a big step", async () => {
    const user = userEvent.setup();
    const { onEdit } = renderOverlay();
    const bottom = await screen.findByRole("slider", { name: "Range bottom" });
    bottom.focus();
    await user.keyboard("{ArrowUp}");
    await user.keyboard("{Shift>}{ArrowDown}{/Shift}");
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(2));
    expect(onEdit.mock.calls.map(([edit]) => edit)).toEqual([
      { kind: "step", edge: "min", direction: 1, big: false },
      { kind: "step", edge: "min", direction: -1, big: true },
    ]);
  });

  it("dragging a line reports the chart price under the pointer", async () => {
    const { onEdit } = renderOverlay();
    const top = await screen.findByRole("slider", { name: "Range top" });
    fireEvent.pointerDown(top, { clientY: 80, pointerId: 1 });
    fireEvent.pointerMove(top, { clientY: 60, pointerId: 1 }); // y 60 = price 117
    fireEvent.pointerUp(top, { clientY: 60, pointerId: 1 });
    await waitFor(() => expect(onEdit).toHaveBeenCalledWith({ kind: "max", chartPrice: 117 }));

    const bottom = screen.getByRole("slider", { name: "Range bottom" });
    fireEvent.pointerDown(bottom, { clientY: 320, pointerId: 2 });
    fireEvent.pointerMove(bottom, { clientY: 340, pointerId: 2 }); // price 103
    fireEvent.pointerUp(bottom, { clientY: 340, pointerId: 2 });
    await waitFor(() => expect(onEdit).toHaveBeenCalledWith({ kind: "min", chartPrice: 103 }));
    // Moving the pointer after letting go does nothing.
    const calls = onEdit.mock.calls.length;
    fireEvent.pointerMove(bottom, { clientY: 100, pointerId: 2 });
    await new Promise((r) => setTimeout(r, 50));
    expect(onEdit).toHaveBeenCalledTimes(calls);
  });

  it("dragging the band's handle moves both edges by the same pixels", async () => {
    const { onEdit } = renderOverlay();
    const handle = await screen.findByTestId("range-move-handle");
    fireEvent.pointerDown(handle, { clientY: 200, pointerId: 1 });
    fireEvent.pointerMove(handle, { clientY: 180, pointerId: 1 }); // 20 px up = +1.00
    fireEvent.pointerUp(handle, { clientY: 180, pointerId: 1 });
    await waitFor(() =>
      expect(onEdit).toHaveBeenCalledWith({ kind: "move", minChartPrice: 105, maxChartPrice: 117 }),
    );
  });

  it("several drag positions in one frame collapse into the newest", async () => {
    const { onEdit } = renderOverlay();
    const top = await screen.findByRole("slider", { name: "Range top" });
    fireEvent.pointerDown(top, { clientY: 80, pointerId: 1 });
    fireEvent.pointerMove(top, { clientY: 70, pointerId: 1 });
    fireEvent.pointerMove(top, { clientY: 60, pointerId: 1 });
    fireEvent.pointerUp(top, { clientY: 60, pointerId: 1 });
    await waitFor(() => expect(onEdit).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 50));
    expect(onEdit.mock.calls.map(([e]) => e)).toEqual([{ kind: "max", chartPrice: 117 }]);
  });

  it("a read-only overlay has no handles", async () => {
    renderOverlay({ editable: false });
    await waitFor(() => expect(screen.getAllByTestId("rung-bar")).toHaveLength(2));
    expect(screen.queryByRole("slider")).not.toBeInTheDocument();
    expect(screen.queryByTestId("range-move-handle")).not.toBeInTheDocument();
  });

  it("keeps the range in view through the series' autoscale, and removes that on unmount", () => {
    const { view } = renderOverlay();
    const series = lastFakeChart().seriesOfType("Candlestick")[0]!;
    const provider = series.options.autoscaleInfoProvider as (
      base: () => AutoscaleInfo | null,
    ) => AutoscaleInfo | null;
    expect(provider).toBeTypeOf("function");
    // Candles from 108 to 112: widened to the range plus 2 % (104 × 0.98, 116 × 1.02).
    const widened = provider(() => ({ priceRange: { minValue: 108, maxValue: 112 } }));
    expect(widened?.priceRange?.minValue).toBeCloseTo(101.92);
    expect(widened?.priceRange?.maxValue).toBeCloseTo(118.32);
    // Candles already wider than the range are kept as they are.
    const wide = provider(() => ({ priceRange: { minValue: 90, maxValue: 130 } }));
    expect(wide?.priceRange).toEqual({ minValue: 90, maxValue: 130 });
    // No candles yet: the range alone.
    expect(provider(() => null)?.priceRange?.minValue).toBeCloseTo(101.92);

    view.unmount();
    expect(series.appliedOptions[series.appliedOptions.length - 1]).toEqual({
      autoscaleInfoProvider: undefined,
    });
    expect(series.options.autoscaleInfoProvider).toBeUndefined();
  });

  it("follows the chart's price scale as it moves, without a change event", async () => {
    renderOverlay();
    await waitFor(() => expect(screen.getByTestId("range-band").getAttribute("y")).toBe("80"));
    // The user zooms out: 90 to 130 now fill the pane.
    act(() => {
      lastFakeChart().scale = { top: 130, bottom: 90, width: 800, height: 400 };
    });
    await waitFor(() => expect(screen.getByTestId("range-band").getAttribute("y")).toBe("140"));
  });

  // ---- a drag holds the price scale still -----------------------------------------------------

  it("a dragged line stays under the pointer although each applied edit would rescale the chart", async () => {
    // Candles from 100 to 120: the range 104-116 plus 2 % fits, so the scale is 100-120 (20 px
    // per 1.00). Pushing the top past 117.6 makes the autoscale widen the chart.
    const { onEdit, chart } = renderHarness((c) => {
      c.autoscaleBase = { minValue: 100, maxValue: 120 };
    });
    const top = await screen.findByRole("slider", { name: "Range top" });
    expect(chart.scale.top).toBe(120);

    fireEvent.pointerDown(top, { clientY: 80, pointerId: 1 });
    fireEvent.pointerMove(top, { clientY: 20, pointerId: 1 }); // y 20 = 119 on the start scale
    await waitFor(() => expect(onEdit).toHaveBeenCalledWith({ kind: "max", chartPrice: 119 }));
    // The pointer stays where it is; another move event arrives. Before the fix the chart had
    // already rescaled to 121.38 and this row read as 120.31, the next one higher still.
    fireEvent.pointerMove(top, { clientY: 20, pointerId: 1 });
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(2));
    expect(onEdit.mock.calls.map(([edit]) => edit)).toEqual([
      { kind: "max", chartPrice: 119 },
      { kind: "max", chartPrice: 119 },
    ]);
    // The scale did not move during the drag, so the line is drawn under the pointer.
    expect(chart.scale.top).toBe(120);
    await waitFor(() => expect(screen.getByTestId("range-line-max").getAttribute("y1")).toBe("20"));

    // Letting go: the chart catches up and shows the new range with its padding.
    fireEvent.pointerUp(top, { clientY: 20, pointerId: 1 });
    await waitFor(() => expect(chart.scale.top).toBeCloseTo(119 * 1.02));
  });

  it("moving the band keeps its width even if the chart rescales during the drag", async () => {
    const { onEdit, chart } = renderHarness();
    const handle = await screen.findByTestId("range-move-handle");
    fireEvent.pointerDown(handle, { clientY: 200, pointerId: 1 });
    fireEvent.pointerMove(handle, { clientY: 180, pointerId: 1 }); // 20 px up = +1.00
    await waitFor(() =>
      expect(onEdit).toHaveBeenCalledWith({ kind: "move", minChartPrice: 105, maxChartPrice: 117 }),
    );
    // Something else rescales the chart mid-drag (new candles, say): 90 to 130 now.
    act(() => {
      chart.scale = { top: 130, bottom: 90, width: 800, height: 400 };
    });
    fireEvent.pointerMove(handle, { clientY: 160, pointerId: 1 }); // 40 px up on the START scale
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(2));
    // On the live scale this would have been 102 to 126: the range twice as wide.
    expect(onEdit.mock.calls[1]![0]).toEqual({
      kind: "move",
      minChartPrice: 106,
      maxChartPrice: 118,
    });
    fireEvent.pointerUp(handle, { clientY: 160, pointerId: 1 });
  });

  it("the dragged line keeps its handle outside the pane until the drag ends", async () => {
    renderHarness();
    const top = await screen.findByRole("slider", { name: "Range top" });
    fireEvent.pointerDown(top, { clientY: 80, pointerId: 1 });
    fireEvent.pointerMove(top, { clientY: -40, pointerId: 1 }); // above the pane: 122
    await waitFor(() =>
      expect(screen.getByTestId("range-line-max").getAttribute("y1")).toBe("-40"),
    );
    expect(screen.getByRole("slider", { name: "Range top" })).toBe(top);
    // A release anywhere ends the drag; the line is off-screen, so its handle goes.
    fireEvent.pointerUp(window, { clientY: -40, pointerId: 1 });
    await waitFor(() =>
      expect(screen.queryByRole("slider", { name: "Range top" })).not.toBeInTheDocument(),
    );
  });

  it("after a release anywhere, moving the pointer edits nothing", async () => {
    const { onEdit } = renderOverlay();
    const top = await screen.findByRole("slider", { name: "Range top" });
    fireEvent.pointerDown(top, { clientY: 80, pointerId: 1 });
    fireEvent.pointerUp(document.body, { clientY: 80, pointerId: 1 });
    fireEvent.pointerMove(top, { clientY: 60, pointerId: 1 });
    await new Promise((r) => setTimeout(r, 50));
    expect(onEdit).not.toHaveBeenCalled();
  });

  it("a chart that cannot convert pixels yet ignores a drag", async () => {
    const { onEdit } = renderOverlay();
    const top = await screen.findByRole("slider", { name: "Range top" });
    lastFakeChart().noCoordinates = true;
    fireEvent.pointerDown(top, { clientY: 80, pointerId: 1 });
    fireEvent.pointerMove(top, { clientY: 60, pointerId: 1 });
    await new Promise((r) => setTimeout(r, 50));
    expect(onEdit).not.toHaveBeenCalled();
  });

  it("dims while the editor shows its last valid preview", async () => {
    renderOverlay({ dimmed: true });
    await waitFor(() => expect(screen.getAllByTestId("rung-bar")).toHaveLength(2));
    expect(screen.getByTestId("range-overlay")).toHaveClass("opacity-50");
  });
});
