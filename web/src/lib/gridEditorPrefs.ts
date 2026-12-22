// Which grid editor sections are open, remembered in localStorage["tt.gridEditor.v1"] (Phase 3
// §11.4). Everything is open by default. An unreadable or hand-edited value never breaks the
// editor: each section's flag is checked on the way in.

import { safeGet, safeSet } from "./storage";

export const GRID_EDITOR_PREFS_KEY = "tt.gridEditor.v1";

export const EDITOR_SECTIONS = [
  "grid",
  "advanced",
  "ladder",
  "capital",
  "signals",
  "adaptation",
  "risk",
] as const;
export type EditorSectionId = (typeof EDITOR_SECTIONS)[number];
export type SectionOpen = Record<EditorSectionId, boolean>;

export const DEFAULT_SECTION_OPEN: Readonly<SectionOpen> = {
  grid: true,
  advanced: true,
  ladder: true,
  capital: true,
  signals: true,
  adaptation: true,
  risk: true,
};

export function readSectionOpen(): SectionOpen {
  const open: SectionOpen = { ...DEFAULT_SECTION_OPEN };
  const raw = safeGet(GRID_EDITOR_PREFS_KEY);
  if (raw === null) return open;
  let stored: unknown;
  try {
    stored = JSON.parse(raw);
  } catch {
    return open;
  }
  if (typeof stored !== "object" || stored === null) return open;
  const s = stored as Record<string, unknown>;
  for (const id of EDITOR_SECTIONS) {
    if (typeof s[id] === "boolean") open[id] = s[id];
  }
  return open;
}

export function writeSectionOpen(open: SectionOpen): void {
  safeSet(GRID_EDITOR_PREFS_KEY, JSON.stringify(open));
}
