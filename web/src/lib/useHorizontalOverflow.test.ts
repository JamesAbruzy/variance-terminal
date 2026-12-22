// Only the pure measurement is tested here: jsdom has no layout engine, so real overflow is
// checked in a browser (and the Header test fakes the geometry to check the wiring).

import { describe, expect, it } from "vitest";
import { measureOverflow, type OverflowGeometry } from "./useHorizontalOverflow";

/** A 100px wide row starting at x=0, holding 40px chips with no gaps. */
function row(scrollLeft: number, chipCount: number): OverflowGeometry {
  return {
    scrollLeft,
    scrollWidth: chipCount * 40,
    clientWidth: 100,
    box: { left: 0, right: 100 },
    children: Array.from({ length: chipCount }, (_, i) => ({
      left: i * 40 - scrollLeft,
      right: (i + 1) * 40 - scrollLeft,
      label: `chip ${i}`,
    })),
  };
}

describe("measureOverflow", () => {
  it("reports nothing when every chip fits", () => {
    expect(measureOverflow(row(0, 2))).toEqual({ hidden: [], moreLeft: false, moreRight: false });
  });

  it("counts a partly clipped chip as hidden, and everything after it", () => {
    // Chips at 0-40, 40-80, 80-120 (clipped), 120-160 (fully out).
    expect(measureOverflow(row(0, 4))).toEqual({
      hidden: ["chip 2", "chip 3"],
      moreLeft: false,
      moreRight: true,
    });
  });

  it("counts chips scrolled out on the left once the row is scrolled to the end", () => {
    expect(measureOverflow(row(60, 4))).toEqual({
      hidden: ["chip 0", "chip 1"],
      moreLeft: true,
      moreRight: false,
    });
  });

  it("ignores sub-pixel rounding at the edges", () => {
    const g = row(0, 2);
    g.children[1]!.right = 100.6; // fractional layout, not real overflow
    g.scrollWidth = 100.6;
    expect(measureOverflow(g)).toEqual({ hidden: [], moreLeft: false, moreRight: false });
  });
});
