// Refetch the market list and the watchlist when the live feed says they may have changed.
//
// The engine lists only the markets of venues that finished loading. useMarkets polls while a
// venue is loading or failed; this hook covers the moments the feed itself tells us something
// happened, so a page never keeps showing a list from before:
// - every `hello` after a reconnect: the engine may have restarted and be loading its venues again;
// - the first `hello` of a session: only lists that failed to load (say the engine was still
//   starting when the page opened) are fetched again; the others were fetched moments ago;
// - a venue's heartbeat `connected` going from false to true: it is (re)loading its markets.
//
// Only lists some page is showing are refetched (React Query's "active" queries), so this costs
// nothing on pages without markets.

import { useQueryClient, type Query } from "@tanstack/react-query";
import { useEffect } from "react";
import { queryKeys } from "../api/queries";
import type { VenueHealth } from "../api/types";
import { useFeedStore } from "../store/feed";
import { useMarketStore } from "../store/market";

/** True when some venue was disconnected in `before` and is connected in `after`. */
export function venueReconnected(
  before: readonly VenueHealth[] | undefined,
  after: readonly VenueHealth[] | undefined,
): boolean {
  if (!before || !after) return false;
  return after.some(
    (venue) => venue.connected && before.find((b) => b.id === venue.id)?.connected === false,
  );
}

const onlyFailed = (query: Query) => query.state.status === "error";

/**
 * Mounted once, in AppShell. Subscribes to the feed stores directly (no React state), so the
 * heartbeat arriving every second never re-renders anything.
 */
export function useMarketListRefresh(): void {
  const queryClient = useQueryClient();

  useEffect(() => {
    const refresh = (predicate?: (query: Query) => boolean) => {
      for (const queryKey of [queryKeys.markets, queryKeys.watchlist]) {
        // cancelRefetch: false joins a fetch already running instead of restarting it.
        void queryClient.invalidateQueries({ queryKey, predicate }, { cancelRefetch: false });
      }
    };

    const stopMarket = useMarketStore.subscribe((state, previous) => {
      // The epoch goes up on every `hello` (and back to 0 when the feed stops).
      if (state.epoch <= previous.epoch) return;
      refresh(state.epoch === 1 ? onlyFailed : undefined);
    });
    const stopFeed = useFeedStore.subscribe((state, previous) => {
      if (venueReconnected(previous.heartbeat?.venues, state.heartbeat?.venues)) refresh();
    });
    return () => {
      stopMarket();
      stopFeed();
    };
  }, [queryClient]);
}
