// Live grid figures from the engine's WebSocket feed (Phase 4 §11.5, §12.1, D-124).
//
// The engine pushes one `grids_runtime` message after `hello`, then at most once a second when any
// grid's summary changed. Only FeedClient (src/ws/feed.ts) writes here; the grid list reads it with
// useEngineStore(selector) and prefers it over the polled GET /api/grids while the feed is green.

import { create } from "zustand";
import type { WsGridRuntimeEntry, WsGridsRuntime } from "../api/types";

export interface GridsRuntimeSnapshot {
  /** Every grid of the latest message, by grid id. */
  byId: Record<number, WsGridRuntimeEntry>;
  /** Browser time (Date.now()) when that message arrived. Never the server's clock. */
  receivedAt: number;
}

export interface EngineFeedState {
  /** The latest `grids_runtime` message, or null before the first one (or after a sign-out). */
  gridsRuntime: GridsRuntimeSnapshot | null;
}

export const initialEngineFeedState: EngineFeedState = { gridsRuntime: null };

export const useEngineStore = create<EngineFeedState>(() => ({ ...initialEngineFeedState }));

/**
 * Store one `grids_runtime` message. It lists every grid, so it replaces the previous one as a
 * whole: a grid missing from it was deleted. Entries that are not well formed are skipped rather
 * than trusted (a misbehaving proxy must not put half a grid on screen).
 */
export function applyGridsRuntime(msg: WsGridsRuntime, receivedAt: number): void {
  if (!Array.isArray(msg.grids)) return;
  const byId: Record<number, WsGridRuntimeEntry> = {};
  for (const entry of msg.grids) {
    if (
      typeof entry === "object" &&
      entry !== null &&
      Number.isInteger(entry.id) &&
      typeof entry.runtime === "object" &&
      entry.runtime !== null
    ) {
      byId[entry.id] = entry;
    }
  }
  useEngineStore.setState({ gridsRuntime: { byId, receivedAt } });
}

/** Forget everything (sign-out, feed stopped): the next session starts empty. */
export function resetEngineStore(): void {
  useEngineStore.setState({ ...initialEngineFeedState });
}
