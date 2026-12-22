import type { ReactNode } from "react";
import { InfoTip } from "./InfoTip";

interface SectionLabelProps {
  children: ReactNode;
  /** Optional ⓘ explanation shown next to the label. */
  tip?: string;
  /**
   * Accessible name of the ⓘ button. Defaults to "About <label text>" so that each ⓘ on a page
   * has its own name (nine identical "More info" buttons cannot be told apart by a screen
   * reader). Only needed when the label is not plain text.
   */
  tipLabel?: string;
  as?: "h1" | "h2" | "h3" | "div";
  className?: string;
}

/** "About markets & grids" for a plain-text label; undefined (InfoTip's fallback) otherwise. */
function tipLabelFor(children: ReactNode): string | undefined {
  // Lower case so screen readers do not spell out an all-caps label letter by letter.
  return typeof children === "string" ? `About ${children.toLowerCase()}` : undefined;
}

/** Small uppercase label used for page titles, section titles and status-strip cells. */
export function SectionLabel({
  children,
  tip,
  tipLabel,
  as: Tag = "h2",
  className = "",
}: SectionLabelProps) {
  return (
    <div className={`flex items-center gap-1 ${className}`}>
      <Tag className="m-0 text-[11px] font-semibold tracking-[.06em] text-muted uppercase">
        {children}
      </Tag>
      {tip ? <InfoTip text={tip} label={tipLabel ?? tipLabelFor(children)} /> : null}
    </div>
  );
}
