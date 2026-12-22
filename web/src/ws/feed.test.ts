import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetEngineStore, useEngineStore } from "../store/engine";
import { resetFeedStore, useFeedStore } from "../store/feed";
import {
  FakeSocket,
  makeGridsRuntimeMessage,
  makeHeartbeat,
  makeRunningRuntime,
} from "../test/fixtures";
import {
  CLOSE_STALE,
  FeedClient,
  ORIGIN_REJECTED_MESSAGE,
  STALE_AFTER_MS,
  nextBackoffMs,
} from "./feed";

describe("nextBackoffMs", () => {
  const noJitter = () => 0.5; // factor 0.8 + 0.4 * 0.5 = 1.0

  it("follows 500 ms, 1 s, 2 s, 4 s, 8 s, then caps at 10 s", () => {
    const delays = [0, 1, 2, 3, 4, 5, 6, 50].map((a) => nextBackoffMs(a, noJitter));
    expect(delays).toEqual([500, 1000, 2000, 4000, 8000, 10_000, 10_000, 10_000]);
  });

  it("multiplies by a jitter factor between 0.8 and 1.2", () => {
    expect(nextBackoffMs(0, () => 0)).toBe(400);
    expect(nextBackoffMs(0, () => 0.9999999)).toBe(600);
    expect(nextBackoffMs(9, () => 0)).toBe(8000);
    expect(nextBackoffMs(9, () => 0.9999999)).toBe(12_000);
  });

  it("stays inside the jitter bounds with the real Math.random", () => {
    for (let i = 0; i < 500; i++) {
      const delay = nextBackoffMs(3);
      expect(delay).toBeGreaterThanOrEqual(3200);
      expect(delay).toBeLessThanOrEqual(4800);
    }
  });

  it("treats a negative or invalid attempt as the first one", () => {
    expect(nextBackoffMs(-3, noJitter)).toBe(500);
    expect(nextBackoffMs(Number.NaN, noJitter)).toBe(500);
  });
});

describe("FeedClient", () => {
  let sockets: FakeSocket[];
  let onUnauthorized: ReturnType<typeof vi.fn<() => void>>;
  let client: FeedClient;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-10-09T12:00:00.000Z"));
    resetFeedStore();
    resetEngineStore();
    sockets = [];
    onUnauthorized = vi.fn<() => void>();
    client = new FeedClient({
      url: "ws://test.invalid/ws",
      socketFactory: (url) => {
        const socket = new FakeSocket(url);
        sockets.push(socket);
        return socket;
      },
      onUnauthorized,
      random: () => 0.5, // no jitter, so delays are exact
    });
  });

  afterEach(() => {
    client.stop();
  });

  const latest = () => sockets[sockets.length - 1]!;
  const state = () => useFeedStore.getState();

  it("connects to the given URL and tracks the socket state", () => {
    client.start();
    expect(sockets).toHaveLength(1);
    expect(latest().url).toBe("ws://test.invalid/ws");
    expect(state().wsState).toBe("connecting");
    latest().open();
    expect(state().wsState).toBe("open");
  });

  it("stores each heartbeat with the browser receive time", () => {
    client.start();
    latest().open();
    latest().receive({
      type: "hello",
      version: "0.1.0",
      server_time: "2026-10-09T12:00:00.000Z",
      heartbeat_interval_ms: 1000,
    });
    expect(state().heartbeat).toBeNull();

    latest().receive(makeHeartbeat(1));
    expect(state().heartbeat?.seq).toBe(1);
    expect(state().lastHeartbeatAt).toBe(Date.now());

    vi.advanceTimersByTime(1000);
    latest().receive(makeHeartbeat(2));
    expect(state().heartbeat?.seq).toBe(2);
    expect(state().lastHeartbeatAt).toBe(Date.parse("2026-10-09T12:00:01.000Z"));
  });

  it("ignores bad JSON and unknown message types without closing", () => {
    client.start();
    latest().open();
    latest().receive("{not json");
    latest().receive({ type: "something_new", value: 1 });
    expect(state().heartbeat).toBeNull();
    expect(state().wsState).toBe("open");
    expect(latest().closeCalls).toHaveLength(0);
  });

  it("4401: does not reconnect and runs the signed-out path", () => {
    client.start();
    latest().open();
    latest().receive(makeHeartbeat(1));
    latest().serverClose(4401, "not authenticated");

    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(state().wsState).toBe("closed");
    expect(state().heartbeat).toBeNull(); // old session's data is dropped
    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(1);
    expect(client.isRunning()).toBe(false);
  });

  it("4403: does not reconnect and shows a persistent error", () => {
    client.start();
    latest().open();
    latest().serverClose(4403, "origin not allowed");

    expect(state().fatalError).toBe(ORIGIN_REJECTED_MESSAGE);
    expect(onUnauthorized).not.toHaveBeenCalled();
    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(1);
  });

  it("1006: reconnects with growing backoff, reset by the first heartbeat", () => {
    client.start();
    latest().open();
    latest().serverClose(1006);
    expect(state().wsState).toBe("closed");

    // Attempt 0: 500 ms.
    vi.advanceTimersByTime(499);
    expect(sockets).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(2);

    // Fails again before any heartbeat: attempt 1 waits 1 s.
    latest().serverClose(1006);
    vi.advanceTimersByTime(999);
    expect(sockets).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(3);

    // This one works: a heartbeat resets the counter, so the next drop waits 500 ms again.
    latest().open();
    latest().receive(makeHeartbeat(1));
    latest().serverClose(1001);
    vi.advanceTimersByTime(500);
    expect(sockets).toHaveLength(4);
  });

  it("closes a silent socket with 4000 after 5 s and reconnects", () => {
    client.start();
    const first = latest();
    first.open();
    first.receive(makeHeartbeat(1));

    vi.advanceTimersByTime(STALE_AFTER_MS - 1);
    expect(first.closeCalls).toHaveLength(0);
    vi.advanceTimersByTime(1);
    expect(first.closeCalls).toEqual([{ code: CLOSE_STALE, reason: "no message for 5 s" }]);
    expect(state().wsState).toBe("closed");

    // The counter was reset by the heartbeat, so the reconnect comes after 500 ms.
    vi.advanceTimersByTime(500);
    expect(sockets).toHaveLength(2);
  });

  it("any message keeps the connection from being treated as stale", () => {
    client.start();
    latest().open();
    for (let i = 1; i <= 10; i++) {
      vi.advanceTimersByTime(1000);
      latest().receive(makeHeartbeat(i));
    }
    expect(latest().closeCalls).toHaveLength(0);
    expect(sockets).toHaveLength(1);
  });

  it("stop() closes the socket, clears the state and never reconnects", () => {
    client.start();
    latest().open();
    latest().receive(makeHeartbeat(1));
    client.stop();

    expect(latest().closeCalls).toEqual([{ code: 1000, reason: "client stopped" }]);
    expect(state()).toMatchObject({ wsState: "closed", heartbeat: null, lastHeartbeatAt: null });
    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(1);
  });

  it("stores grids_runtime messages (no subscription needed), stamped with the browser time", () => {
    client.start();
    latest().open();
    latest().receive(
      makeGridsRuntimeMessage([{ id: 3, enabled: true, runtime: makeRunningRuntime() }]),
    );
    const snapshot = useEngineStore.getState().gridsRuntime!;
    expect(snapshot.receivedAt).toBe(Date.parse("2026-10-09T12:00:00.000Z"));
    expect(snapshot.byId[3]).toMatchObject({ id: 3, enabled: true, status: "running" });
    expect(snapshot.byId[3]!.runtime.cycles).toBe(14);
    // Nothing is sent back: grids_runtime is pushed to every socket.
    expect(latest().sent).toEqual([]);
  });

  it("forgets the grid figures on stop() and on 4401 (signed out)", () => {
    client.start();
    latest().open();
    latest().receive(
      makeGridsRuntimeMessage([{ id: 3, enabled: true, runtime: makeRunningRuntime() }]),
    );
    client.stop();
    expect(useEngineStore.getState().gridsRuntime).toBeNull();

    client.start();
    latest().open();
    latest().receive(
      makeGridsRuntimeMessage([{ id: 3, enabled: true, runtime: makeRunningRuntime() }]),
    );
    latest().serverClose(4401);
    expect(useEngineStore.getState().gridsRuntime).toBeNull();
  });

  it("start() after stop() connects again (React StrictMode runs effects twice)", () => {
    client.start();
    client.stop();
    client.start();
    expect(sockets).toHaveLength(2);
    expect(state().wsState).toBe("connecting");
  });
});
