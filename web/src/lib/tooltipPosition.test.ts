import { describe, expect, it } from "vitest";
import { TIP_EDGE_PX, tooltipPosition } from "./tooltipPosition";

const VIEWPORT = { width: 1024, height: 768 };
const TIP = { width: 200, height: 60 };
/** A 14px ⓘ whose top edge is at `top`, 100px from the left. */
const anchorAt = (top: number, left = 100) => ({ top, bottom: top + 14, left });

describe("tooltipPosition", () => {
  it("sits directly below the ⓘ (top = its bottom edge, no gap) when there is room", () => {
    expect(tooltipPosition(anchorAt(100), TIP, VIEWPORT)).toEqual({
      top: 114,
      left: 92,
      above: false,
    });
  });

  it("stays below when it fits exactly, keeping the edge margin", () => {
    const top = VIEWPORT.height - TIP_EDGE_PX - TIP.height - 14; // bottom lands on the margin
    expect(tooltipPosition(anchorAt(top), TIP, VIEWPORT).above).toBe(false);
  });

  it("flips above the ⓘ when it would run past the bottom of the window", () => {
    const top = VIEWPORT.height - TIP_EDGE_PX - TIP.height - 14 + 1;
    expect(tooltipPosition(anchorAt(top), TIP, VIEWPORT)).toEqual({
      top: top - TIP.height,
      left: 92,
      above: true,
    });
  });

  it("never goes above the top margin when it fits on neither side", () => {
    const tall = { width: 200, height: 700 };
    expect(tooltipPosition(anchorAt(300), tall, VIEWPORT)).toEqual({
      top: TIP_EDGE_PX,
      left: 92,
      above: true,
    });
  });

  it("is kept inside the left and right window edges", () => {
    expect(tooltipPosition(anchorAt(100, 2), TIP, VIEWPORT).left).toBe(TIP_EDGE_PX);
    expect(tooltipPosition(anchorAt(100, 1000), TIP, VIEWPORT).left).toBe(
      VIEWPORT.width - TIP.width - TIP_EDGE_PX,
    );
    // A window narrower than the tooltip: pinned to the left margin rather than off-screen.
    expect(tooltipPosition(anchorAt(100, 50), TIP, { width: 150, height: 768 }).left).toBe(
      TIP_EDGE_PX,
    );
  });
});
