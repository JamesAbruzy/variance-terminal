import { Info } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { tooltipPosition } from "../../lib/tooltipPosition";

interface InfoTipProps {
  /** One sentence explaining what the setting or value next to it means. */
  text: string;
  /**
   * Accessible name of the ⓘ button. Pass a specific one such as "About open orders": a page has
   * many ⓘ buttons, and a screen reader's list of buttons (or voice control's "click …") shows
   * only these names. "More info" is only a fallback.
   */
  label?: string;
}

const TIP_WIDTH = 260;

/**
 * How long the tooltip stays up after the pointer leaves the ⓘ or the tooltip. Long enough to
 * cross from one to the other (or wobble off the edge), short enough to feel immediate.
 */
export const HIDE_DELAY_MS = 150;

/**
 * Put the tooltip next to its ⓘ: below it, or above it near the bottom of the window. Done by
 * hand on the element (not through React state) because the tooltip has to be on screen to be
 * measured, and has to be in place before the browser paints.
 */
function placeTip(button: HTMLElement, tip: HTMLElement): void {
  const pos = tooltipPosition(button.getBoundingClientRect(), tip.getBoundingClientRect(), {
    width: window.innerWidth,
    height: window.innerHeight,
  });
  tip.style.top = `${pos.top}px`;
  tip.style.left = `${pos.left}px`;
}

/**
 * The small ⓘ next to labels. Shows its explanation on mouse hover and on keyboard focus;
 * Escape hides it. The tooltip is `position: fixed` so it is never clipped by a scrolling table
 * or panel around it.
 *
 * Hover follows WCAG 1.4.13: the pointer can move from the ⓘ onto the tooltip (to read a long
 * one) without it disappearing. The tooltip touches the ⓘ (its visual gap is transparent
 * padding that still counts as the tooltip), it sits inside the ⓘ's hover area, and leaving
 * either one only starts a short HIDE_DELAY_MS timer that entering the other cancels.
 */
export function InfoTip({ text, label = "More info" }: InfoTipProps) {
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const tipRef = useRef<HTMLSpanElement>(null);
  const hideTimer = useRef<number | undefined>(undefined);
  const tipId = useId();

  const cancelHide = () => {
    window.clearTimeout(hideTimer.current);
    hideTimer.current = undefined;
  };
  const show = () => {
    cancelHide();
    setOpen(true);
  };
  const hide = () => {
    cancelHide();
    setOpen(false);
  };
  const hideSoon = () => {
    cancelHide();
    hideTimer.current = window.setTimeout(() => {
      hideTimer.current = undefined;
      setOpen(false);
    }, HIDE_DELAY_MS);
  };

  // Place it each time it opens (and if its text changes while open), before the first paint.
  useLayoutEffect(() => {
    if (open && buttonRef.current && tipRef.current) placeTip(buttonRef.current, tipRef.current);
  }, [open, text]);

  useEffect(() => {
    if (!open) return;
    // Escape closes it even when it was opened by hovering (focus is then somewhere else).
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        window.clearTimeout(hideTimer.current);
        setOpen(false);
      }
    };
    // A fixed tooltip does not move when the page scrolls or the window resizes, so it would
    // point at the wrong place: close it. The exception is an ⓘ with keyboard focus, because
    // focusing it can itself scroll the page (the browser brings it into view); then the
    // tooltip moves along with the ⓘ instead of vanishing the moment it appeared.
    const onViewportChange = () => {
      const button = buttonRef.current;
      const tip = tipRef.current;
      if (button && tip && document.activeElement === button) placeTip(button, tip);
      else setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    // capture: scroll events do not bubble, and any scrolling panel can move the ⓘ.
    window.addEventListener("scroll", onViewportChange, { capture: true, passive: true });
    window.addEventListener("resize", onViewportChange);
    return () => {
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", onViewportChange, { capture: true });
      window.removeEventListener("resize", onViewportChange);
    };
  }, [open]);

  // No timer may fire after the ⓘ is gone (e.g. the page changed while it was closing).
  useEffect(() => () => window.clearTimeout(hideTimer.current), []);

  return (
    <span className="inline-flex align-middle" onMouseEnter={show} onMouseLeave={hideSoon}>
      <button
        ref={buttonRef}
        type="button"
        aria-label={label}
        aria-describedby={tipId}
        onFocus={show}
        onBlur={hide}
        className="inline-flex h-3.5 w-3.5 items-center justify-center rounded-full text-muted hover:text-text"
      >
        <Info size={12} aria-hidden="true" />
      </button>
      {/* Always in the DOM (hidden when closed) so aria-describedby always points at it.
          The outer span is the hoverable area: its py-1 is the transparent 4px gap to the ⓘ.
          w-max + maxWidth make its size independent of where it is placed, so the height
          measured before placing it is its real height. Its own enter/leave handlers repeat
          the wrapper's, so hovering it keeps working even if it is ever moved out of the
          wrapper (e.g. into a portal). */}
      <span
        ref={tipRef}
        id={tipId}
        role="tooltip"
        hidden={!open}
        onMouseEnter={cancelHide}
        onMouseLeave={hideSoon}
        style={{ maxWidth: TIP_WIDTH }}
        className="fixed z-50 w-max py-1 text-[12px] leading-snug font-normal tracking-normal normal-case"
      >
        <span className="block rounded border border-border bg-text px-2 py-1 text-bg shadow-md">
          {text}
        </span>
      </span>
    </span>
  );
}
