import { useId, type ReactNode } from "react";
import { InfoTip } from "../ui/InfoTip";

/**
 * One collapsible panel of the grid editor's right column (THE GRID, LADDER, CAPITAL, …): an
 * uppercase title with its ⓘ, and a −/+ button on the right like the reference.
 */
export function EditorSection({
  title,
  tip,
  open,
  onToggle,
  children,
}: {
  title: string;
  tip: string;
  open: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  const contentId = useId();
  return (
    <section aria-label={title} className="rounded border border-border bg-bg">
      <div className="flex items-center gap-1 px-2 py-1">
        <h3 className="m-0 text-[11px] font-semibold tracking-[.06em] text-text uppercase">
          {title}
        </h3>
        <InfoTip text={tip} label={`About ${title.toLowerCase()}`} />
        <button
          type="button"
          aria-expanded={open}
          aria-controls={contentId}
          aria-label={`Show or hide ${title.toLowerCase()}`}
          onClick={onToggle}
          className="num ml-auto inline-flex h-5 w-5 items-center justify-center rounded text-[13px] text-muted hover:bg-panel hover:text-text"
        >
          {open ? "−" : "+"}
        </button>
      </div>
      {open ? (
        <div id={contentId} className="flex flex-col gap-2 border-t border-border px-2 py-2">
          {children}
        </div>
      ) : null}
    </section>
  );
}
