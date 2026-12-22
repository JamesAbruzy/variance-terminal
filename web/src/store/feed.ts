// Live state from the engine's WebSocket feed. Only FeedClient (src/ws/feed.ts) writes here;
// components read it with useFeedStore(selector).

import { create } from "zustand";
import type { WsHeartbeat } from "../api/types";

export type WsState = "connecting" | "open" | "closed";

export interface FeedState {
  wsState: WsState;
  /** Browser time (Date.now()) when the last heartbeat arrived. Never the server's clock. */
  lastHeartbeatAt: number | null;
  heartbeat: WsHeartbeat | null;
  /** A problem reconnecting cannot fix (e.g. origin rejected). Shown until the page reloads. */
  fatalError: string | null;
}

export const initialFeedState: FeedState = {
  wsState: "closed",
  lastHeartbeatAt: null,
  heartbeat: null,
  fatalError: null,
};

export const useFeedStore = create<FeedState>(() => ({ ...initialFeedState }));

export function resetFeedStore(): void {
  useFeedStore.setState({ ...initialFeedState });
}
