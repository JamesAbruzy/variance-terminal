// useFeedGreen and useLeaseHeld: the grid list's feed and lease flags without a per-second clock
// (Phase 4 review: a 1 s timer re-rendered up to 200 table rows every second).

import { QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetFeedStore, useFeedStore } from "../store/feed";
import {
  createTestQueryClient,
  heartbeatEngine,
  jsonResponse,
  makeHeartbeat,
  makeStatus,
  mockFetch,
} from "../test/fixtures";
import { useFeedGreen, useLeaseHeld } from "./useEngineView";

describe("useFeedGreen", () => {
  beforeEach(() => {
    resetFeedStore();
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  it("follows the feed, and goes stale 3 s after the last heartbeat", () => {
    const { result } = renderHook(() => useFeedGreen());
    expect(result.current).toBe(false);
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      }),
    );
    expect(result.current).toBe(true);
    // No heartbeat for 3 s: nothing changes in the store, and still the answer turns.
    act(() => vi.advanceTimersByTime(3000));
    expect(result.current).toBe(false);
    act(() => useFeedStore.setState({ lastHeartbeatAt: Date.now() }));
    expect(result.current).toBe(true);
    act(() => useFeedStore.setState({ wsState: "closed" }));
    expect(result.current).toBe(false);
  });

  it("does not re-render its caller every second while the answer stays the same", () => {
    let renders = 0;
    renderHook(() => {
      renders += 1;
      return useFeedGreen();
    });
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      }),
    );
    const before = renders;
    // Ten seconds of heartbeats, one a second: green all along.
    for (let i = 0; i < 10; i += 1) {
      act(() => {
        vi.advanceTimersByTime(1000);
        useFeedStore.setState({ lastHeartbeatAt: Date.now(), heartbeat: makeHeartbeat(i + 2) });
      });
    }
    // React may render once more before it starts skipping identical updates; never ten times.
    expect(renders - before).toBeLessThanOrEqual(1);
  });
});

describe("useLeaseHeld", () => {
  beforeEach(() => resetFeedStore());

  function wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={createTestQueryClient()}>{children}</QueryClientProvider>;
  }

  it("reads the heartbeat while the feed is green, else the status poll", async () => {
    mockFetch({
      "GET /api/system/status": () =>
        jsonResponse(200, makeStatus({ engine: { ...makeStatus().engine, lease_held: false } })),
    });
    const { result, rerender } = renderHook(({ green }) => useLeaseHeld(green), {
      wrapper,
      initialProps: { green: false },
    });
    expect(result.current).toBeNull();
    await waitFor(() => expect(result.current).toBe(false));
    act(() =>
      useFeedStore.setState({
        heartbeat: makeHeartbeat(1, { engine: heartbeatEngine({ lease_held: true }) }),
      }),
    );
    // Not green: the status poll still decides.
    expect(result.current).toBe(false);
    rerender({ green: true });
    expect(result.current).toBe(true);
  });
});
