// The trading lease banner (Phase 4 review): shown on every page by the app shell while this
// engine does not hold the trading lease, read from the heartbeat or the status poll.

import { act, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { resetFeedStore, useFeedStore } from "../../store/feed";
import {
  callsOf,
  errorResponse,
  heartbeatEngine,
  jsonResponse,
  makeEngineControl,
  makeHeartbeat,
  makeStatus,
  mockFetch,
} from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { LEASE_FALLBACK } from "../../lib/engineUi";
import { LEASE_DISABLED, LeaseBanner } from "./EngineBanners";

const OTHER_ENGINE =
  "This engine does not hold the trading lease: another engine is running on this database.";
const LOST = "This engine lost its trading lease; it is trying to get it back.";

/** GET /api/system/status with the given lease fields, and GET /api/engine with `lease`. */
function routesFor(
  engine: { lease_held: boolean; lease_lost?: boolean },
  lease: { held: boolean; message: string | null; lost?: boolean } | "error",
) {
  return {
    "GET /api/system/status": () =>
      jsonResponse(200, makeStatus({ engine: { ...makeStatus().engine, ...engine } })),
    "GET /api/engine": () =>
      lease === "error"
        ? errorResponse(503, "engine_unavailable", "The engine is starting.")
        : jsonResponse(200, makeEngineControl({ lease: { kind: "sqlite_file", ...lease } })),
  };
}

describe("LeaseBanner", () => {
  beforeEach(() => resetFeedStore());

  it("never held: the engine's sentence, then that arming and switching on are disabled", async () => {
    mockFetch(
      routesFor({ lease_held: false, lease_lost: false }, { held: false, message: OTHER_ENGINE }),
    );
    renderWithProviders(<LeaseBanner />);
    const banner = await screen.findByTestId("lease-banner");
    expect(banner).toHaveAttribute("role", "alert");
    await waitFor(() => expect(banner).toHaveTextContent(`${OTHER_ENGINE} ${LEASE_DISABLED}`));
    expect(LEASE_DISABLED).toBe(
      "Arming, switching grids on and changing engine settings are disabled in this window.",
    );
  });

  it("lost and being retried: the engine says so", async () => {
    mockFetch(
      routesFor(
        { lease_held: false, lease_lost: true },
        { held: false, message: LOST, lost: true },
      ),
    );
    renderWithProviders(<LeaseBanner />);
    await waitFor(() =>
      expect(screen.getByTestId("lease-banner")).toHaveTextContent(`${LOST} ${LEASE_DISABLED}`),
    );
  });

  it("without the engine's sentence (unreadable or none): a plain one, never nothing", async () => {
    mockFetch(routesFor({ lease_held: false }, "error"));
    renderWithProviders(<LeaseBanner />);
    await waitFor(() =>
      expect(screen.getByTestId("lease-banner")).toHaveTextContent(
        `${LEASE_FALLBACK} ${LEASE_DISABLED}`,
      ),
    );
    expect(LEASE_FALLBACK).toBe(
      "This engine does not hold the trading lease: it serves market data only.",
    );
  });

  it("an answer that still says the lease is held is not used for the sentence", async () => {
    // The status says not held; GET /api/engine (e.g. answered a moment earlier) still says held.
    mockFetch(routesFor({ lease_held: false }, { held: true, message: null }));
    renderWithProviders(<LeaseBanner />);
    await waitFor(() =>
      expect(screen.getByTestId("lease-banner")).toHaveTextContent(
        `${LEASE_FALLBACK} ${LEASE_DISABLED}`,
      ),
    );
  });

  it("held: no banner, and GET /api/engine is not polled for it", async () => {
    const fetchMock = mockFetch(routesFor({ lease_held: true }, { held: true, message: null }));
    renderWithProviders(<LeaseBanner />);
    await waitFor(() =>
      expect(callsOf(fetchMock, "GET", "/api/system/status").length).toBeGreaterThan(0),
    );
    expect(screen.queryByTestId("lease-banner")).not.toBeInTheDocument();
    expect(callsOf(fetchMock, "GET", "/api/engine")).toHaveLength(0);
  });

  it("unknown (no status and no heartbeat yet): no banner", async () => {
    const fetchMock = mockFetch({
      "GET /api/system/status": () => errorResponse(503, "unavailable", "Starting."),
    });
    renderWithProviders(<LeaseBanner />);
    await waitFor(() =>
      expect(callsOf(fetchMock, "GET", "/api/system/status").length).toBeGreaterThan(0),
    );
    expect(screen.queryByTestId("lease-banner")).not.toBeInTheDocument();
  });

  it("follows the heartbeat while the feed is green, and goes away when the lease is held", async () => {
    mockFetch(routesFor({ lease_held: true }, { held: false, message: OTHER_ENGINE }));
    renderWithProviders(<LeaseBanner />);
    expect(screen.queryByTestId("lease-banner")).not.toBeInTheDocument();
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1, {
          engine: heartbeatEngine({ lease_held: false, lease_lost: false }),
        }),
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("lease-banner")).toHaveTextContent(
        `${OTHER_ENGINE} ${LEASE_DISABLED}`,
      ),
    );
    act(() =>
      useFeedStore.setState({
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(2, { engine: heartbeatEngine({ lease_held: true }) }),
      }),
    );
    expect(screen.queryByTestId("lease-banner")).not.toBeInTheDocument();
  });
});
