import { act, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { RATE_BUDGET_TIP } from "../lib/engineUi";
import { resetFeedStore, useFeedStore } from "../store/feed";
import {
  engineRoutes,
  heartbeatEngine,
  jsonResponse,
  makeHeartbeat,
  makeStatus,
  mockFetch,
} from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { ENGINE_TIP, EngineStatusStrip } from "./EngineStatusStrip";

/** Each cell's value, in order: ENGINE, MODE, GRIDS, OPEN ORDERS, RATE BUDGET, PARKED, AUTO. */
const values = () =>
  screen.getAllByTestId("status-cell").map((cell) => cell.lastElementChild?.textContent);
const engineValue = () => screen.getAllByTestId("status-cell")[0]!.lastElementChild as HTMLElement;

/** A fresh heartbeat with these engine fields (the feed is then green). */
function heartbeat(engine: Parameters<typeof heartbeatEngine>[0]) {
  act(() =>
    useFeedStore.setState({
      wsState: "open",
      lastHeartbeatAt: Date.now(),
      heartbeat: makeHeartbeat(1, { engine: heartbeatEngine(engine) }),
    }),
  );
}

describe("EngineStatusStrip", () => {
  beforeEach(() => {
    resetFeedStore();
  });

  it("reads the status poll while the feed is offline", async () => {
    mockFetch({
      "GET /api/system/status": () =>
        jsonResponse(
          200,
          makeStatus({
            engine: {
              ...makeStatus().engine,
              grids_running: 1,
              grids_total: 3,
              open_orders: 5,
              parked_exits: 2,
              rate_budget_remaining: 26,
              auto_resume: true,
            },
          }),
        ),
      ...engineRoutes(),
    });
    renderWithProviders(<EngineStatusStrip />);
    await waitFor(() =>
      expect(values()).toEqual(["DISARMED", "PAPER", "1/3", "5", "26", "2", "ON"]),
    );
  });

  it("reads the counters from the heartbeat while the feed is green (they arrive every second)", async () => {
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...engineRoutes(),
    });
    renderWithProviders(<EngineStatusStrip />);
    await waitFor(() => expect(values()[0]).toBe("DISARMED"));
    heartbeat({
      armed: true,
      arm_state: "armed",
      open_orders: 7,
      grids_running: 2,
      grids_total: 4,
      parked_exits: 1,
      rate_budget_remaining: 12,
      auto_resume: true,
    });
    expect(values()).toEqual(["ARMED", "PAPER", "2/4", "7", "12", "1", "ON"]);
    // ARMED in the warning colour: an armed engine trades.
    expect(within(engineValue()).getByText("ARMED")).toHaveClass("text-warn");
  });

  it.each([
    ["arming", "idle", "ARMING…", ""],
    ["disarming", "idle", "DISARMING…", ""],
    ["disarmed", "running", "KILLING…", "text-danger"],
    ["armed", "running", "KILLING…", "text-danger"],
  ] as const)("ENGINE says %s / kill %s as %s", (armState, killState, word, colour) => {
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...engineRoutes(),
    });
    renderWithProviders(<EngineStatusStrip />);
    heartbeat({ arm_state: armState, kill_state: killState, armed: armState === "armed" });
    expect(engineValue()).toHaveTextContent(word);
    if (colour) expect(within(engineValue()).getByText(word)).toHaveClass(colour);
  });

  it("explains ENGINE without promising a phase, and lists every order-budget window", async () => {
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...engineRoutes(),
    });
    renderWithProviders(<EngineStatusStrip />);
    expect(screen.getByRole("button", { name: "About engine" })).toHaveAccessibleDescription(
      ENGINE_TIP,
    );
    expect(ENGINE_TIP).not.toMatch(/Phase/);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "About rate budget" })).toHaveAccessibleDescription(
        `${RATE_BUDGET_TIP} Lighter main requests: 26/30 per min; Lighter main single_cancels: 39/40 per min.`,
      ),
    );
  });

  it("shows — everywhere while nothing is known (never a guessed DISARMED)", () => {
    mockFetch({});
    renderWithProviders(<EngineStatusStrip />);
    expect(values()).toEqual(["—", "—", "—", "—", "—", "—", "—"]);
  });
});
