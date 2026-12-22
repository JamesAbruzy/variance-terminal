import { act, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { resetFeedStore, useFeedStore } from "../store/feed";
import {
  heartbeatEngine,
  jsonResponse,
  makeHeartbeat,
  makeStatus,
  mockFetch,
} from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { HEARTBEAT_TIP, HeartbeatLine } from "./HeartbeatLine";

/** The "engine loop …" / "venue read …" parts of the line, as plain text. */
function parts() {
  const line = screen.getByRole("group", { name: "Engine heartbeat" });
  return {
    loop: within(line).getByText(/^engine loop/).textContent,
    venueRead: within(line).getByText(/^venue read/).textContent,
  };
}

describe("HeartbeatLine", () => {
  beforeEach(() => {
    resetFeedStore();
    mockFetch({ "GET /api/system/status": () => jsonResponse(200, makeStatus()) });
  });

  it("shows — for a loop or venue read that has not happened, and the ⓘ says what — means", () => {
    renderWithProviders(<HeartbeatLine />);
    // A fresh heartbeat, but no engine loop and no market data read yet.
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      }),
    );

    expect(screen.getByText("CONNECTED")).toBeInTheDocument();
    expect(parts()).toEqual({ loop: "engine loop —", venueRead: "venue read —" });
    // A beginner must be able to tell "not yet" from "stuck": the ⓘ explains the dash rather
    // than saying "not running", and no longer promises a phase (the loop runs since Phase 4).
    const info = screen.getByRole("button", { name: "About the engine heartbeat" });
    expect(info).toHaveAccessibleDescription(HEARTBEAT_TIP);
    expect(HEARTBEAT_TIP).toContain("A dash (—) means it has not happened yet");
    expect(HEARTBEAT_TIP).toContain("every second while the engine runs");
    expect(HEARTBEAT_TIP).not.toMatch(/Phase \d/);
    expect(HEARTBEAT_TIP).toMatch(/venue read is the last market-data message from any venue\.$/);
    expect(HEARTBEAT_TIP).not.toContain("Phase 2");
    expect(HEARTBEAT_TIP).not.toMatch(/not running/i);
  });

  it("shows ages instead of — once the engine reports them", () => {
    renderWithProviders(<HeartbeatLine />);
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1, {
          server_time: "2026-10-09T12:00:10.000Z",
          engine: heartbeatEngine({
            last_loop_at: "2026-10-09T12:00:08.000Z",
            last_venue_read_at: "2026-10-09T12:00:03.000Z",
          }),
        }),
      }),
    );

    expect(parts()).toEqual({ loop: "engine loop 2s ago", venueRead: "venue read 7s ago" });
  });
});
