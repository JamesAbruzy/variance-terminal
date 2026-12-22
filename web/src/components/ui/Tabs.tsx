import type { KeyboardEvent } from "react";
import { tabDomId, tabPanelDomId } from "./tabIds";

export interface TabDef<T extends string> {
  id: T;
  label: string;
}

interface TabListProps<T extends string> {
  tabs: readonly TabDef<T>[];
  selected: T;
  onSelect: (id: T) => void;
  /** Accessible name of the tab list ("Grid list view"). */
  label: string;
  /** A useId() value; tab and panel ids are built from it (tabDomId / tabPanelDomId). */
  idBase: string;
}

/**
 * A row of tabs following the WAI-ARIA tabs pattern: arrow keys move between tabs (and wrap),
 * Home / End jump to the ends, and only the selected tab is a Tab stop ("roving tabindex").
 * Selecting is instant, because switching views is cheap. The page renders one
 * `role="tabpanel"` with id tabPanelDomId(idBase), labelled by the selected tab.
 */
export function TabList<T extends string>({
  tabs,
  selected,
  onSelect,
  label,
  idBase,
}: TabListProps<T>) {
  const panelId = tabPanelDomId(idBase);

  function onKeyDown(e: KeyboardEvent<HTMLButtonElement>) {
    const i = tabs.findIndex((t) => t.id === selected);
    const next =
      e.key === "ArrowRight"
        ? (i + 1) % tabs.length
        : e.key === "ArrowLeft"
          ? (i - 1 + tabs.length) % tabs.length
          : e.key === "Home"
            ? 0
            : e.key === "End"
              ? tabs.length - 1
              : -1;
    if (next < 0) return;
    e.preventDefault();
    const id = tabs[next]!.id;
    onSelect(id);
    document.getElementById(tabDomId(idBase, id))?.focus();
  }

  return (
    <div role="tablist" aria-label={label} className="flex items-center gap-0.5">
      {tabs.map((t) => (
        <button
          key={t.id}
          id={tabDomId(idBase, t.id)}
          type="button"
          role="tab"
          aria-selected={selected === t.id}
          aria-controls={panelId}
          tabIndex={selected === t.id ? 0 : -1}
          onClick={() => onSelect(t.id)}
          onKeyDown={onKeyDown}
          className={`h-6 border-b-2 px-2 text-[12px] whitespace-nowrap ${
            selected === t.id
              ? "border-primary font-semibold text-text"
              : "border-transparent text-muted hover:text-text"
          }`}
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}
