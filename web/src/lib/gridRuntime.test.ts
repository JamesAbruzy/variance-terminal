// The running grid's display helpers (Phase 4 §12.3, §12.5). Money expectations are written by
// hand as decimal strings, never computed with floats.

import { describe, expect, it } from "vitest";
import type { GridRuntimeDetail, RungRuntime } from "../api/types";
import {
  SOL_GRID_CONFIG,
  makeGridOut,
  makeOrder,
  makeRunningRuntime,
  makeRuntime,
} from "../test/fixtures";
import {
  armSellsText,
  bannerEngineState,
  baseAsset,
  estFundingText,
  heldText,
  inventoryText,
  isZeroDecimal,
  liveGrid,
  neverTraded,
  openText,
  pendingStopExit,
  realisedText,
  rungOverlayStatus,
  runningBannerText,
  runningCounts,
  runningLine,
  stoppedStatusText,
  runtimeOverlayRungs,
  runtimeRangeText,
  runtimeSplit,
  runtimeSplitLegend,
  splitUsd,
} from "./gridRuntime";

function rung(overrides: Partial<RungRuntime>): RungRuntime {
  return {
    ladder_epoch: 0,
    index: 0,
    price: "100",
    tp_price: "100.1",
    size: "0.5",
    notional_usd: "50",
    phase: "idle",
    in_plan: false,
    held: "0",
    parked: false,
    carry_over: false,
    retry_after: null,
    bid: null,
    exit: null,
    ...overrides,
  };
}

function detail(rungs: RungRuntime[], carry: RungRuntime[] = [], inventoryCost = "0") {
  return {
    grid_id: 1,
    summary: makeRunningRuntime({ inventory_cost_usd: inventoryCost }),
    rungs,
    carry_over: carry,
    orders: [],
    fills: [],
  } satisfies GridRuntimeDetail;
}

describe("liveGrid: which figures a grid row shows", () => {
  const grid = makeGridOut(1, SOL_GRID_CONFIG, {
    enabled: false,
    status: "stopped",
    runtime: makeRuntime({ cycles: 1, updated_at: "2026-10-11T12:00:00.000Z" }),
  });
  const pushed = {
    id: 1,
    enabled: true,
    status: "running" as const,
    runtime: makeRunningRuntime({ cycles: 2, updated_at: "2026-10-11T12:00:05.000Z" }),
  };

  it("the pushed figures while the feed is green; the ON switch stays the polled grid's", () => {
    const live = liveGrid(grid, pushed, true);
    // The push's `enabled` comes from the engine loop's periodic read of the grids table and
    // can trail a switch by 1-2 s: the switch always follows the database (the polled grid,
    // into which every switch answer is written at once).
    expect(live).toMatchObject({ enabled: false, status: "running", source: "feed" });
    expect(live.runtime.cycles).toBe(2);
  });

  it("the polled grid when the feed is not green, or nothing was pushed for it", () => {
    expect(liveGrid(grid, pushed, false)).toMatchObject({ enabled: false, source: "rest" });
    expect(liveGrid(grid, undefined, true)).toMatchObject({ enabled: false, source: "rest" });
  });

  it("a strictly newer polled grid wins over an older push (no jump back after an action)", () => {
    const newer = { ...grid, runtime: { ...grid.runtime, updated_at: "2026-10-11T12:00:09.000Z" } };
    expect(liveGrid(newer, pushed, true).source).toBe("rest");
    // Equal times, the same switch position and unknown arrival times: the push wins.
    const same = {
      ...grid,
      enabled: true,
      runtime: { ...grid.runtime, updated_at: "2026-10-11T12:00:05.000Z" },
    };
    expect(liveGrid(same, pushed, true).source).toBe("feed");
    // A grid that never ran has no time: the push wins.
    const never = { ...grid, runtime: { ...grid.runtime, updated_at: null } };
    expect(liveGrid(never, pushed, true).source).toBe("feed");
  });

  it("equal runtime times and the same switch position: the source that arrived last wins", () => {
    const same = {
      ...grid,
      enabled: true,
      runtime: { ...grid.runtime, updated_at: "2026-10-11T12:00:05.000Z" },
    };
    expect(
      liveGrid(same, pushed, true, { restReceivedAt: 2000, pushReceivedAt: 1000 }).source,
    ).toBe("rest");
    expect(
      liveGrid(same, pushed, true, { restReceivedAt: 1000, pushReceivedAt: 2000 }).source,
    ).toBe("feed");
    // Neither has a time: the same rule.
    const never = { ...grid, enabled: true, runtime: { ...grid.runtime, updated_at: null } };
    const pushedNever = { ...pushed, runtime: { ...pushed.runtime, updated_at: null } };
    expect(
      liveGrid(never, pushedNever, true, { restReceivedAt: 2000, pushReceivedAt: 1000 }).source,
    ).toBe("rest");
    expect(
      liveGrid(never, pushedNever, true, { restReceivedAt: 1000, pushReceivedAt: 2000 }).source,
    ).toBe("feed");
  });

  it("equal runtime times, but the push has the other switch position: the polled grid wins", () => {
    // The push was built before the switch the polled grid shows: even arriving last, its
    // figures would put a pill from the other switch position next to the switch.
    const same = { ...grid, runtime: { ...grid.runtime, updated_at: "2026-10-11T12:00:05.000Z" } };
    expect(same.enabled).not.toBe(pushed.enabled);
    for (const arrivals of [
      { restReceivedAt: 1000, pushReceivedAt: 2000 },
      { restReceivedAt: 2000, pushReceivedAt: 1000 },
      {},
    ]) {
      expect(liveGrid(same, pushed, true, arrivals)).toMatchObject({
        enabled: false,
        status: "stopped",
        source: "rest",
      });
    }
    // Neither has a time: the same rule.
    const never = { ...grid, runtime: { ...grid.runtime, updated_at: null } };
    const pushedNever = { ...pushed, runtime: { ...pushed.runtime, updated_at: null } };
    expect(
      liveGrid(never, pushedNever, true, { restReceivedAt: 1000, pushReceivedAt: 2000 }).source,
    ).toBe("rest");
    // A strictly newer push still wins whatever its switch says (e.g. a stop loss the engine
    // switched off, before the next poll): its runtime is the latest the engine knows.
    expect(liveGrid(grid, pushed, true).source).toBe("feed");
  });

  // The review's repro: switching a grid on or off leaves runtime.updated_at unchanged, and the
  // next push still carries the old `enabled` and stored status.
  it("after a switch ON with an unchanged updated_at, a later stale push cannot flip it back", () => {
    const at = "2026-10-11T14:08:31.726Z";
    const answered = makeGridOut(2, SOL_GRID_CONFIG, {
      enabled: true,
      status: "disarmed",
      runtime: makeRuntime({ status: "disarmed", mode: "observe", updated_at: at }),
    });
    const stale = {
      id: 2,
      enabled: false,
      status: "stopped" as const,
      runtime: makeRuntime({ status: "stopped", updated_at: at }),
    };
    // The push arrived after the answer (2000 > 1000), yet it predates the switch: the switch
    // and the pill both stay the answer's ("ON" with "disarmed", never "ON" with "stopped").
    const live = liveGrid(answered, stale, true, { restReceivedAt: 1000, pushReceivedAt: 2000 });
    expect(live).toMatchObject({ enabled: true, status: "disarmed", source: "rest" });
    // The review's second stale push: its runtime already moved on but its `enabled` had not.
    const runtimeMoved = { ...stale, runtime: { ...stale.runtime, status: "disarmed" as const } };
    expect(
      liveGrid(answered, runtimeMoved, true, { restReceivedAt: 1000, pushReceivedAt: 3000 }),
    ).toMatchObject({ enabled: true, status: "disarmed" });
    // Once a push agrees with the switch, its figures are used again.
    const caughtUp = { ...runtimeMoved, enabled: true };
    expect(
      liveGrid(answered, caughtUp, true, { restReceivedAt: 1000, pushReceivedAt: 4000 }).source,
    ).toBe("feed");
  });

  it("after a switch OFF with an unchanged updated_at, a later stale push cannot flip it back", () => {
    const at = "2026-10-11T14:08:31.726Z";
    const answered = makeGridOut(2, SOL_GRID_CONFIG, {
      enabled: false,
      status: "stopped",
      runtime: makeRuntime({ status: "stopped", updated_at: at }),
    });
    const stale = {
      id: 2,
      enabled: true,
      status: "disarmed" as const,
      runtime: makeRuntime({ status: "disarmed", mode: "observe", updated_at: at }),
    };
    const live = liveGrid(answered, stale, true, { restReceivedAt: 1000, pushReceivedAt: 2000 });
    // "OFF" with "stopped", never "OFF" with the push's "disarmed" from before the switch.
    expect(live).toMatchObject({ enabled: false, status: "stopped", source: "rest" });
  });

  it("the STATUS pill is the runtime's status, from either source, never the stored status", () => {
    const pushedDiffers = {
      ...pushed,
      status: "disarmed" as const,
      runtime: { ...pushed.runtime, status: "stopping" as const },
    };
    expect(liveGrid(grid, pushedDiffers, true).status).toBe("stopping");
    const restDiffers = {
      ...grid,
      status: "disarmed" as const,
      runtime: { ...grid.runtime, status: "stopped" as const },
    };
    expect(liveGrid(restDiffers, undefined, true).status).toBe("stopped");
  });
});

describe("grid row cells", () => {
  it("isZeroDecimal reads decimal text exactly", () => {
    for (const zero of ["0", "0.000", "-0", "0.0"]) expect(isZeroDecimal(zero)).toBe(true);
    for (const other of ["0.0000000001", "-0.01", "12", "", "abc", null, undefined]) {
      expect(isZeroDecimal(other)).toBe(false);
    }
  });

  it("OPEN: open orders over the cap, — without a cap", () => {
    expect(openText(makeRunningRuntime())).toBe("5/8");
    expect(openText(makeRuntime())).toBe("0/—");
    expect(openText(undefined)).toBe("—");
  });

  it("INVENTORY: the value now, the cost without a price, — when nothing is held", () => {
    expect(inventoryText(makeRunningRuntime())).toBe("$42");
    expect(
      inventoryText(
        makeRunningRuntime({ inventory_value_usd: null, inventory_cost_usd: "1234.5" }),
      ),
    ).toBe("$1,235");
    expect(inventoryText(makeRuntime())).toBe("—");
    expect(inventoryText(makeRuntime({ inventory_value_usd: "0" }))).toBe("—");
  });

  it("REALISED: — for a grid that never traded; cents otherwise, losses included", () => {
    expect(neverTraded(makeRuntime())).toBe(true);
    expect(realisedText(makeRuntime())).toBe("—");
    expect(realisedText(makeRunningRuntime())).toBe("$3.21");
    // Traded, then broke even: $0.00, not —.
    expect(realisedText(makeRuntime({ volume_usd: "40.5", realised_pnl_usd: "0" }))).toBe("$0.00");
    expect(realisedText(makeRuntime({ volume_usd: "40.5", realised_pnl_usd: "-0.4" }))).toBe(
      "-$0.40",
    );
  });

  it("est. funding: only when there is an estimate", () => {
    expect(estFundingText(makeRunningRuntime())).toBe("est. funding -$0.01");
    expect(estFundingText(makeRuntime())).toBeNull();
    expect(estFundingText(makeRuntime({ funding_estimate_usd: "0.256" }))).toBe(
      "est. funding $0.26",
    );
  });

  it("RANGE from the runtime, padded to the tick; null without one", () => {
    expect(runtimeRangeText(makeRunningRuntime(), "0.001")).toBe("104.150–117.776");
    expect(runtimeRangeText(makeRuntime(), "0.001")).toBeNull();
  });

  it("the position's asset and size for the confirm dialogs", () => {
    expect(baseAsset("SOL-PERP")).toBe("SOL");
    expect(baseAsset("BTC-USDC-PERP")).toBe("BTC");
    expect(baseAsset("LIT/USDC")).toBe("LIT");
    expect(heldText(makeRunningRuntime(), "SOL")).toBe("0.395 SOL");
  });
});

describe("the editor's live rung states", () => {
  it("colours each phase: bidding rests, inventory holds, idle waits", () => {
    expect(rungOverlayStatus(rung({ phase: "bidding" }))).toBe("resting");
    for (const phase of ["holding", "exiting", "parked", "dust", "settling"] as const) {
      expect(rungOverlayStatus(rung({ phase }))).toBe("holding");
    }
    expect(rungOverlayStatus(rung({ phase: "idle" }))).toBe("waiting");
  });

  it("draws the current ladder and the carry-over rungs, lowest price first", () => {
    const d = detail(
      [rung({ index: 0, price: "100", phase: "bidding" }), rung({ index: 1, price: "101" })],
      [rung({ ladder_epoch: 0, index: 7, price: "100.5", phase: "exiting", carry_over: true })],
    );
    expect(runtimeOverlayRungs(d).map((r) => [r.price, r.status])).toEqual([
      ["100", "resting"],
      ["100.5", "holding"],
      ["101", "waiting"],
    ]);
  });

  it("splits the total exactly: live bids' unfilled value, inventory cost, the rest", () => {
    const d = detail(
      [
        // 100 × 0.5 = 50
        rung({
          index: 0,
          price: "100",
          phase: "bidding",
          bid: makeOrder({ price: "100", size: "0.5", filled_size: "0" }),
        }),
        // partly filled: 101.1 × (0.5 − 0.2) = 30.33
        rung({
          index: 1,
          price: "101.1",
          phase: "bidding",
          bid: makeOrder({ price: "101.1", size: "0.5", filled_size: "0.2" }),
        }),
        // an idle rung and an exiting rung add nothing to resting
        rung({ index: 2, price: "102" }),
        rung({ index: 3, price: "103", phase: "exiting" }),
      ],
      [],
      "41.6014",
    );
    expect(runtimeSplit(d, "500")).toEqual({
      resting: "80.33",
      holding: "41.6014",
      waiting: "378.0686", // 500 − 80.33 − 41.6014
      total: "500",
    });
    // More held than the total (carry-over after moves): waiting is $0, never negative.
    expect(runtimeSplit(detail([], [], "612.5"), "500").waiting).toBe("0");
  });

  it("the legend's whole dollars add up to the total", () => {
    expect(runtimeSplitLegend("80.5", "41.6014", "500")).toEqual({
      resting: "$80", // half-even
      holding: "$42",
      waiting: "$378",
      total: "$500",
    });
    expect(runtimeSplitLegend("80.33", "612.5", "500").waiting).toBe("$0");
    expect(runtimeSplitLegend(null, "1", "500").waiting).toBe("—");
    expect(splitUsd("2900.4")).toBe("$2,900");
  });

  it("counts the rungs for the running line; settling only when there is one", () => {
    const d = detail(
      [
        rung({ index: 0, phase: "bidding" }),
        rung({ index: 1, phase: "holding" }),
        rung({ index: 2, phase: "exiting" }),
        rung({ index: 3, phase: "dust" }),
        rung({ index: 4, phase: "parked" }),
      ],
      [rung({ index: 9, phase: "settling", carry_over: true })],
    );
    const counts = runningCounts(d);
    expect(counts).toEqual({ bidsLive: 4, holding: 3, parked: 1, cycles: 14, settling: 1 });
    expect(runningLine(counts)).toBe(
      "Running: 4 resting · 3 holding · 1 parked · 14 cycles · 1 settling",
    );
    expect(runningLine({ ...counts, settling: 0 })).toBe(
      "Running: 4 resting · 3 holding · 1 parked · 14 cycles",
    );
  });

  it("the running banner names the status", () => {
    expect(runningBannerText("max_position", null, "armed")).toBe(
      "This grid is running (max_position). Saving applies the new settings at once: its bids are cancelled and re-placed from the new ladder; held positions keep their take-profits.",
    );
    expect(runningBannerText("running", null, "armed")).toBe(
      runningBannerText("running", undefined, "armed"),
    );
    expect(runningBannerText("running", "  ", "armed")).toBe(
      runningBannerText("running", undefined, "armed"),
    );
  });

  it("the running banner gives the engine's reason, so the legend's 'open the grid to see why' finds it", () => {
    expect(
      runningBannerText("error", "Lighter rejected the order: price below the band.", "armed"),
    ).toBe(
      "This grid is running (error: Lighter rejected the order: price below the band). Saving applies the new settings at once: its bids are cancelled and re-placed from the new ladder; held positions keep their take-profits.",
    );
  });

  // Phase 4 review: a save cancels every live bid in any arm state, but only an armed engine
  // places the new ladder's bids. The banner promised re-placed bids also while DISARMED, so a
  // save after a restart silently removed the bids resting from before it.
  const DISARMED_TAIL =
    "Saving applies the new settings now: its resting bids are cancelled, and the new ladder's bids are placed only once you arm; held positions keep the take-profits they have resting.";

  it("disarmed: saving cancels the bids, and the new ones are placed only once you arm", () => {
    expect(
      runningBannerText("disarmed", "The engine is disarmed: nothing is placed.", "disarmed"),
    ).toBe(
      `This grid is switched on (disarmed: The engine is disarmed: nothing is placed). ${DISARMED_TAIL}`,
    );
    // The status alone says so, whatever the engine's state reads (not read yet, too).
    for (const engine of ["unknown", "armed"] as const) {
      expect(runningBannerText("disarmed", null, engine)).toBe(
        `This grid is switched on (disarmed). ${DISARMED_TAIL}`,
      );
    }
    // Never "This grid is running" while disarmed.
    expect(runningBannerText("disarmed", null, "disarmed")).not.toMatch(/is running/);
  });

  it("disarmed engine, another status: says the engine is disarmed too", () => {
    expect(
      runningBannerText("venue_down", "No live order book: nothing new is placed.", "disarmed"),
    ).toBe(
      `This grid is switched on (venue_down: No live order book: nothing new is placed) and the engine is disarmed. ${DISARMED_TAIL}`,
    );
    // A status only an armed engine gives, but the engine now says disarmed (the status is
    // older): never promise bids that will not be placed.
    expect(runningBannerText("running", null, "disarmed")).toBe(
      `This grid is switched on (running) and the engine is disarmed. ${DISARMED_TAIL}`,
    );
  });

  it("engine state unknown: the armed text only for a status only an armed engine gives", () => {
    const armed = (status: string) =>
      `This grid is running (${status}). Saving applies the new settings at once: its bids are cancelled and re-placed from the new ladder; held positions keep their take-profits.`;
    for (const status of ["running", "max_position", "out_of_range", "rate_limited"] as const) {
      expect(runningBannerText(status, null, "unknown")).toBe(armed(status));
      expect(runningBannerText(status)).toBe(armed(status));
    }
    // Any other status: both cases, promising neither.
    expect(runningBannerText("error", "Lighter rejected the order.", "unknown")).toBe(
      "This grid is switched on (error: Lighter rejected the order). Saving applies the new settings at once: its bids are cancelled, and the new ladder's bids are placed while the engine is armed (none while it is disarmed); held positions keep their take-profits.",
    );
  });

  it("the banner's engine state: armed, disarmed (also disarming or killing), else unknown", () => {
    expect(bannerEngineState("armed", "idle")).toBe("armed");
    expect(bannerEngineState("armed", null)).toBe("armed");
    expect(bannerEngineState("disarmed", "idle")).toBe("disarmed");
    expect(bannerEngineState("disarming", "idle")).toBe("disarmed");
    expect(bannerEngineState("disarmed", "done")).toBe("disarmed");
    expect(bannerEngineState("armed", "running")).toBe("disarmed");
    expect(bannerEngineState(null, "running")).toBe("disarmed");
    expect(bannerEngineState("arming", "idle")).toBe("unknown");
    expect(bannerEngineState(null, null)).toBe("unknown");
  });

  it("a switched-off grid's status banner: only when the status or a reason says something", () => {
    expect(stoppedStatusText("stopped", null)).toBeNull();
    expect(stoppedStatusText("stopped", "")).toBeNull();
    expect(
      stoppedStatusText("stop_loss_hit", "The stop loss fired; switch the grid on to restart."),
    ).toBe(
      "This grid is switched off (stop_loss_hit: The stop loss fired; switch the grid on to restart).",
    );
    expect(stoppedStatusText("stopping", null)).toBe("This grid is switched off (stopping).");
  });
});

// Phase 4 review: a stop that fires while the engine cannot trade cancels the grid's orders, but
// the grid stays ON holding everything, and the next arm sells it at once.
describe("stop exits waiting for the arm", () => {
  const exiting = makeRuntime({
    status: "stop_loss_hit",
    status_reason: "The stop loss fired: the inventory is being sold.",
    mode: "observe",
    stop_state: "exiting",
    inventory_size: "3.062",
    inventory_cost_usd: "322.49",
  });

  it("a switched-on grid whose stop exit waits is listed, with what it holds", () => {
    const grid = makeGridOut(4, SOL_GRID_CONFIG, { enabled: true, runtime: exiting });
    const exit = pendingStopExit(grid, liveGrid(grid, undefined, false));
    expect(exit).toEqual({ gridId: 4, symbol: "SOL-PERP", venue: "lighter", size: "3.062" });
    expect(armSellsText(exit!, "Lighter")).toBe(
      "Arming sells grid 4's inventory at once (3.062 SOL, SOL-PERP on Lighter): its stop loss fired and the sale is waiting for the arm. To keep the position, switch grid 4 off before arming.",
    );
  });

  it("the same in ERROR (the stop is still checked there, and sells once armed)", () => {
    const grid = makeGridOut(4, SOL_GRID_CONFIG, {
      enabled: true,
      runtime: { ...exiting, status: "error", mode: "error" },
    });
    expect(pendingStopExit(grid, liveGrid(grid, undefined, false))).not.toBeNull();
  });

  it("not listed: a switched-off grid (that aborted the exit), a finished or no stop", () => {
    const off = makeGridOut(4, SOL_GRID_CONFIG, { enabled: false, runtime: exiting });
    expect(pendingStopExit(off, liveGrid(off, undefined, false))).toBeNull();
    for (const stop_state of ["none", "hit"] as const) {
      const grid = makeGridOut(4, SOL_GRID_CONFIG, {
        enabled: true,
        runtime: { ...exiting, stop_state },
      });
      expect(pendingStopExit(grid, liveGrid(grid, undefined, false))).toBeNull();
    }
  });

  it("follows the newer pushed figures, like the grid row", () => {
    const grid = makeGridOut(4, SOL_GRID_CONFIG, {
      enabled: true,
      runtime: makeRunningRuntime({ updated_at: "2026-10-11T12:00:00.000Z" }),
    });
    const pushed = {
      id: 4,
      enabled: true,
      status: "stop_loss_hit" as const,
      runtime: { ...exiting, updated_at: "2026-10-11T12:00:05.000Z" },
    };
    expect(pendingStopExit(grid, liveGrid(grid, pushed, true))?.size).toBe("3.062");
    expect(pendingStopExit(grid, liveGrid(grid, pushed, false))).toBeNull();
  });

  it("prints a large size exactly (never through a float)", () => {
    const exit = {
      gridId: 9,
      symbol: "BTC-PERP",
      venue: "hyperliquid" as const,
      size: "12345.000000001",
    };
    expect(armSellsText(exit, "Hyperliquid")).toContain(
      "(12,345.000000001 BTC, BTC-PERP on Hyperliquid)",
    );
  });
});
