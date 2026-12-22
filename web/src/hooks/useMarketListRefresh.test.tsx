import { QueryClientProvider, type Query } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { queryKeys, useMarkets } from "../api/queries";
import type { VenueHealth } from "../api/types";
import { resetFeedStore, useFeedStore } from "../store/feed";
import { bumpEpoch, resetMarketStore } from "../store/market";
import {
  VENUE_IDS,
  callsTo,
  createTestQueryClient,
  errorResponse,
  jsonResponse,
  makeHeartbeat,
  makeMarkets,
  mockFetch,
} from "../test/fixtures";
import { useMarketListRefresh, venueReconnected } from "./useMarketListRefresh";

function wrapperFor(queryClient: ReturnType<typeof createTestQueryClient>) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  };
}

/** The hook alone, with a spy on the query client's invalidateQueries. */
function renderRefresh() {
  const queryClient = createTestQueryClient();
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  const view = renderHook(() => useMarketListRefresh(), { wrapper: wrapperFor(queryClient) });
  return { queryClient, invalidate, ...view };
}

type InvalidateSpy = ReturnType<typeof renderRefresh>["invalidate"];

const invalidatedKeys = (invalidate: InvalidateSpy) =>
  invalidate.mock.calls.map(([filters]) => filters?.queryKey);

/** Heartbeat venues: every venue disconnected, except those listed. */
function venues(connected: string[]): VenueHealth[] {
  return VENUE_IDS.map((id) => ({
    id,
    connected: connected.includes(id),
    latency_ms: null,
    last_heard_at: null,
  }));
}

function receiveHeartbeat(connected: string[]) {
  act(() => useFeedStore.setState({ heartbeat: makeHeartbeat(1, { venues: venues(connected) }) }));
}

const queryWithStatus = (status: "error" | "success") =>
  ({ state: { status } }) as unknown as Query;

describe("venueReconnected", () => {
  it("is true only for a venue going from disconnected to connected", () => {
    expect(venueReconnected(venues([]), venues(["lighter"]))).toBe(true);
    expect(venueReconnected(venues(["lighter"]), venues(["lighter"]))).toBe(false);
    expect(venueReconnected(venues(["lighter"]), venues([]))).toBe(false);
    // The first heartbeat of a session has nothing to compare with.
    expect(venueReconnected(undefined, venues(["lighter"]))).toBe(false);
  });
});

describe("useMarketListRefresh", () => {
  beforeEach(() => {
    resetFeedStore();
    resetMarketStore();
  });

  it("first hello: refetches only the market lists that failed to load", () => {
    const { invalidate } = renderRefresh();
    act(() => bumpEpoch());

    expect(invalidatedKeys(invalidate)).toEqual([queryKeys.markets, queryKeys.watchlist]);
    for (const [filters, options] of invalidate.mock.calls) {
      const predicate = (filters as { predicate?: (q: Query) => boolean }).predicate!;
      expect(predicate(queryWithStatus("error"))).toBe(true);
      expect(predicate(queryWithStatus("success"))).toBe(false);
      // Joins a fetch already running instead of restarting it.
      expect(options).toEqual({ cancelRefetch: false });
    }
  });

  it("every later hello (a reconnect): refetches the market list and the watchlist", () => {
    const { invalidate } = renderRefresh();
    act(() => bumpEpoch());
    invalidate.mockClear();

    act(() => bumpEpoch());
    expect(invalidatedKeys(invalidate)).toEqual([queryKeys.markets, queryKeys.watchlist]);
    for (const [filters] of invalidate.mock.calls) {
      expect((filters as { predicate?: unknown }).predicate).toBeUndefined();
    }
  });

  it("refetches when a venue's connection comes back, not on every heartbeat", () => {
    const { invalidate } = renderRefresh();
    receiveHeartbeat(["hyperliquid"]); // the first heartbeat: nothing to compare with
    receiveHeartbeat(["hyperliquid"]);
    expect(invalidate).not.toHaveBeenCalled();

    receiveHeartbeat(["hyperliquid", "lighter"]); // Lighter is back
    expect(invalidatedKeys(invalidate)).toEqual([queryKeys.markets, queryKeys.watchlist]);

    invalidate.mockClear();
    receiveHeartbeat(["hyperliquid", "lighter"]);
    receiveHeartbeat(["hyperliquid"]); // a disconnect alone changes nothing
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("does nothing when the feed stops, and stops listening when unmounted", () => {
    const { invalidate, unmount } = renderRefresh();
    act(() => resetMarketStore()); // the epoch goes back to 0 on sign-out
    expect(invalidate).not.toHaveBeenCalled();

    unmount();
    act(() => bumpEpoch());
    receiveHeartbeat([]);
    receiveHeartbeat(["lighter"]);
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("refetches a shown market list after a reconnect's hello", async () => {
    const fetchMock = mockFetch({
      "GET /api/market/markets": () => jsonResponse(200, makeMarkets()),
    });
    const queryClient = createTestQueryClient();
    const { result } = renderHook(
      () => {
        useMarketListRefresh();
        return useMarkets();
      },
      { wrapper: wrapperFor(queryClient) },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(callsTo(fetchMock, "/api/market/markets")).toBe(1);

    act(() => bumpEpoch()); // first hello: the list loaded fine, so it is not fetched again
    act(() => bumpEpoch()); // reconnect
    await waitFor(() => expect(callsTo(fetchMock, "/api/market/markets")).toBe(2));
  });

  it("first hello: retries a market list that failed (the engine was still starting)", async () => {
    let up = false;
    const fetchMock = mockFetch({
      "GET /api/market/markets": () =>
        up ? jsonResponse(200, makeMarkets()) : errorResponse(502, "http_error", "Bad Gateway"),
    });
    const queryClient = createTestQueryClient();
    const { result } = renderHook(
      () => {
        useMarketListRefresh();
        return useMarkets(); // a page showing the list
      },
      { wrapper: wrapperFor(queryClient) },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    up = true;
    act(() => bumpEpoch());
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(callsTo(fetchMock, "/api/market/markets")).toBe(2);
  });
});
