// The grid editor's draft: the GridConfig being edited, whether it differs from what is saved,
// and a copy kept in sessionStorage so unsaved work survives an accidental reload or the
// browser's back button (Phase 3 §11.7, DECISIONS D-090).
//
// Nothing here talks to the engine: saving is the editor's job, and only the Save button saves.

import { useCallback, useEffect, useRef, useState } from "react";
import type { GridConfig, VenueId } from "../api/types";
import { configsEqual } from "../lib/grid";
import { sessionGet, sessionRemove, sessionSet } from "../lib/storage";

/** sessionStorage key prefix; versioned so a future draft shape gets a new key. */
export const DRAFT_KEY_PREFIX = "tt.gridDraft.v1:";
/** Writes wait until typing pauses this long, so every keystroke does not hit storage. */
export const DRAFT_WRITE_DELAY_MS = 500;

/** "tt.gridDraft.v1:7" for saved grid 7; "tt.gridDraft.v1:new:lighter:SOL-PERP" for a new one. */
export function draftStorageKey(gridId: number | null, venue: VenueId, symbol: string): string {
  return `${DRAFT_KEY_PREFIX}${gridId === null ? `new:${venue}:${symbol}` : String(gridId)}`;
}

export interface StoredDraft {
  /** Browser time (Date.now()) of the last write: "You have unsaved changes from 3m ago". */
  savedAt: number;
  config: GridConfig;
}

/**
 * The stored draft for `key`, if it is readable and belongs to the same market as `baseline`.
 * Anything else (old shapes, hand edits, another market) is ignored rather than trusted.
 */
export function readStoredDraft(key: string, baseline: GridConfig): StoredDraft | null {
  const raw = sessionGet(key);
  if (raw === null) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<StoredDraft> | null;
    const config = parsed?.config;
    if (
      typeof parsed?.savedAt !== "number" ||
      typeof config !== "object" ||
      config === null ||
      config.schema_version !== 1 ||
      config.venue !== baseline.venue ||
      config.symbol !== baseline.symbol
    ) {
      return null;
    }
    return { savedAt: parsed.savedAt, config };
  } catch {
    return null;
  }
}

/** The stored draft worth offering: one that differs from what the editor opened with. */
function offerFor(key: string, baseline: GridConfig): StoredDraft | null {
  const stored = readStoredDraft(key, baseline);
  return stored !== null && !configsEqual(stored.config, baseline) ? stored : null;
}

export interface GridDraft {
  /** What the editor shows and would save. */
  draft: GridConfig;
  /** True when Save has something to save (and leaving would lose it from this page). */
  dirty: boolean;
  setDraft: (next: GridConfig) => void;
  /** A stored draft from earlier in this tab that differs from the baseline, until handled. */
  offer: StoredDraft | null;
  /** Use the offered draft. */
  restore: () => void;
  /** Throw the offered draft away. */
  discard: () => void;
  /** Saved: forget the edits (the new baseline is the saved grid) and the stored copy. */
  markSaved: () => void;
  /** Forget the edits but keep the stored copy, and offer it against a new baseline (Reload). */
  reloadFrom: (baseline: GridConfig) => void;
}

export function useGridDraft({
  storageKey,
  baseline,
  isNew,
}: {
  storageKey: string;
  /** The saved grid's config, or a new grid's defaults. */
  baseline: GridConfig;
  /** A new grid is dirty from its first edit (there is nothing saved to compare with). */
  isNew: boolean;
}): GridDraft {
  const [edited, setEdited] = useState<GridConfig | null>(null);
  const [offer, setOffer] = useState<StoredDraft | null>(() => offerFor(storageKey, baseline));
  // The write waiting for the typing pause; flushed at once if the editor closes first.
  const pendingWrite = useRef<string | null>(null);

  const draft = edited ?? baseline;
  const dirty = isNew ? edited !== null : edited !== null && !configsEqual(edited, baseline);

  const flush = useCallback(() => {
    if (pendingWrite.current !== null) sessionSet(storageKey, pendingWrite.current);
    pendingWrite.current = null;
  }, [storageKey]);

  // Every change is written to sessionStorage once typing pauses.
  useEffect(() => {
    if (edited === null) return;
    pendingWrite.current = JSON.stringify({ savedAt: Date.now(), config: edited });
    const timer = window.setTimeout(flush, DRAFT_WRITE_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [edited, flush]);

  // Leaving the editor (a link, the browser's back button) must not lose the last keystrokes.
  useEffect(() => flush, [flush]);

  const clearStored = useCallback(() => {
    pendingWrite.current = null;
    sessionRemove(storageKey);
  }, [storageKey]);

  return {
    draft,
    dirty,
    setDraft: setEdited,
    offer,
    restore: () => {
      if (offer) setEdited(offer.config);
      setOffer(null);
    },
    discard: () => {
      clearStored();
      setOffer(null);
    },
    markSaved: () => {
      clearStored();
      setEdited(null);
      setOffer(null);
    },
    reloadFrom: (next: GridConfig) => {
      flush();
      setEdited(null);
      setOffer(offerFor(storageKey, next));
    },
  };
}
