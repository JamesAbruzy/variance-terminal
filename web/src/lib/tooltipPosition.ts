// Where to put an InfoTip's tooltip so it stays inside the window. Pure numbers in, numbers out,
// so the rules can be unit-tested without a browser layout engine.

/** Smallest distance kept between the tooltip and the window edge, in px. */
export const TIP_EDGE_PX = 8;

/** How far left of the ⓘ the tooltip starts, so the ⓘ sits just inside its left edge. */
const ANCHOR_INSET_PX = 8;

export interface TipAnchor {
  top: number;
  bottom: number;
  left: number;
}

export interface TipSize {
  width: number;
  height: number;
}

export interface TipPosition {
  top: number;
  left: number;
  /** True when the tooltip sits above the ⓘ (not enough room below it). */
  above: boolean;
}

/**
 * Below the ⓘ when it fits, otherwise above it. `tip.height` includes the tooltip's transparent
 * padding, so `top` touches the ⓘ exactly: there is no gap the pointer could fall into on its
 * way to the text. Never closer than TIP_EDGE_PX to the top, left or right window edge.
 */
export function tooltipPosition(anchor: TipAnchor, tip: TipSize, viewport: TipSize): TipPosition {
  const maxLeft = Math.max(TIP_EDGE_PX, viewport.width - tip.width - TIP_EDGE_PX);
  const left = Math.min(Math.max(TIP_EDGE_PX, anchor.left - ANCHOR_INSET_PX), maxLeft);

  if (anchor.bottom + tip.height + TIP_EDGE_PX <= viewport.height) {
    return { top: anchor.bottom, left, above: false };
  }
  // A position: fixed element cannot be scrolled into view, so flip it above the ⓘ. If it does
  // not fit there either, keep it on screen from the top edge (it may then cover the ⓘ, which
  // is fine: the tooltip belongs to the ⓘ's hover area, so it stays open).
  return { top: Math.max(TIP_EDGE_PX, anchor.top - tip.height), left, above: true };
}
