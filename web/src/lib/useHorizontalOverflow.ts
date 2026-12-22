// Tells a horizontally scrolling row which of its children are (partly) out of view, so the UI
// can show a fade and a "+N" count instead of hiding things silently behind a hidden scrollbar.

import { useEffect, useState, type RefObject } from "react";

export interface HorizontalOverflow {
  /** The `title` of every child that is not fully visible, left to right. */
  hidden: string[];
  /** More content sits past the left edge (the row has been scrolled). */
  moreLeft: boolean;
  /** More content sits past the right edge. */
  moreRight: boolean;
}

export const NO_OVERFLOW: HorizontalOverflow = { hidden: [], moreLeft: false, moreRight: false };

/** What measureOverflow needs from the DOM; plain numbers so it can be unit-tested. */
export interface OverflowGeometry {
  scrollLeft: number;
  scrollWidth: number;
  clientWidth: number;
  box: { left: number; right: number };
  children: { left: number; right: number; label: string }[];
}

// Browsers report fractional pixel sizes; 1px of slack stops rounding noise counting as overflow.
const SLACK_PX = 1;

/** Pure part of the hook: which children are clipped, and on which side is there more. */
export function measureOverflow(g: OverflowGeometry): HorizontalOverflow {
  const hidden = g.children
    .filter((c) => c.left < g.box.left - SLACK_PX || c.right > g.box.right + SLACK_PX)
    .map((c) => c.label);
  return {
    hidden,
    moreLeft: g.scrollLeft > SLACK_PX,
    moreRight: g.scrollLeft + g.clientWidth < g.scrollWidth - SLACK_PX,
  };
}

function sameOverflow(a: HorizontalOverflow, b: HorizontalOverflow): boolean {
  return (
    a.moreLeft === b.moreLeft &&
    a.moreRight === b.moreRight &&
    a.hidden.length === b.hidden.length &&
    a.hidden.every((label, i) => label === b.hidden[i])
  );
}

function readGeometry(el: HTMLElement): OverflowGeometry {
  const box = el.getBoundingClientRect();
  return {
    scrollLeft: el.scrollLeft,
    scrollWidth: el.scrollWidth,
    clientWidth: el.clientWidth,
    box: { left: box.left, right: box.right },
    children: Array.from(el.children, (child) => {
      const r = child.getBoundingClientRect();
      return { left: r.left, right: r.right, label: child.getAttribute("title") ?? "" };
    }),
  };
}

/**
 * Watch `ref`'s children for horizontal overflow. Re-measures when the row or any child changes
 * size (window resize, a latency text getting longer) and when the row is scrolled.
 *
 * `contentKey` must change whenever the set of children changes, so the new children get
 * observed too. Without ResizeObserver (old browsers, jsdom in tests) it reports no overflow.
 */
export function useHorizontalOverflow(
  ref: RefObject<HTMLElement | null>,
  contentKey: string,
): HorizontalOverflow {
  const [overflow, setOverflow] = useState<HorizontalOverflow>(NO_OVERFLOW);

  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;

    const measure = () => {
      const next = measureOverflow(readGeometry(el));
      // Keep the old object when nothing changed, so React skips the re-render.
      setOverflow((prev) => (sameOverflow(prev, next) ? prev : next));
    };

    // observe() also fires once right away, which gives the first measurement.
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    for (const child of Array.from(el.children)) observer.observe(child);
    el.addEventListener("scroll", measure, { passive: true });
    return () => {
      observer.disconnect();
      el.removeEventListener("scroll", measure);
    };
  }, [ref, contentKey]);

  return overflow;
}
