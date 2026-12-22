// Display helpers for a running grid (Phase 4 §12.3, §12.5): which live figures a grid row shows,
// the editor's live rung states on the chart, and the "resting · holding · waiting" split.
//
// Every amount is the engine's decimal string. The only arithmetic here is the editor's split
// (live bid value, and waiting = total − resting − holding), done exactly with GD (decimal.js,
// the grid library's 50-digit type), never with JS numbers (Part 4 §0 rule 4).

import type {
  ArmState,
  DecimalString,
  GridOut,
  GridRuntimeDetail,
  GridRuntimeSummary,
  GridStatus,
  KillState,
  RungRuntime,
  VenueId,
  WsGridRuntimeEntry,
} from "../api/types";
import type { OverlayRung } from "../components/chart/overlayGeometry";
import { isPlainDecimal } from "./decimal";
import { DASH, formatPrice, formatUsd } from "./format";
import { GD, canon, roundForDisplay } from "./grid";
import { displayPrice } from "./gridUi";

// ---------------------------------------------------------------------------------------------
// Which runtime a grid row shows
// ---------------------------------------------------------------------------------------------

export interface LiveGrid {
  /** The grid's ON switch: always the polled grid's (see liveGrid). */
  enabled: boolean;
  /** The status pill: the chosen runtime's live status (never the stored `grids.status`). */
  status: GridStatus;
  runtime: GridRuntimeSummary;
  /** Where the figures came from: the WebSocket push, or the polled grid list. */
  source: "feed" | "rest";
}

/** When each source arrived, by the browser's own clock (Date.now()); used to break ties. */
export interface LiveGridArrivals {
  /** The polled grid list (React Query's `dataUpdatedAt`). */
  restReceivedAt?: number | null;
  /** The latest `grids_runtime` push (its `receivedAt`). */
  pushReceivedAt?: number | null;
}

/** Milliseconds of an ISO time, or null for a missing or unreadable one. */
function timeOf(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? null : ms;
}

/** A runtime's live status, or the stored one when an engine sent a runtime without it. */
function statusOf(runtime: GridRuntimeSummary | undefined, stored: GridStatus): GridStatus {
  return runtime?.status ?? stored;
}

/**
 * The figures a grid row shows (§12.1).
 *
 * - ON switch: always the polled grid's `enabled` (the database's switch). The answer to every
 *   switch is written into the polled list at once (useGridAction), so the row follows a click
 *   immediately. The push's `enabled` comes from the engine loop's periodic read of the grids
 *   table and can trail a switch by 1-2 s; trusting it flipped the switch back after a click and
 *   re-enabled it, inviting a second click on the main per-grid safety control.
 * - Runtime figures and the STATUS pill: the WebSocket's `grids_runtime` entry while the feed is
 *   green, else the polled grid. Both carry the runner's live summary, so the newer one wins: the
 *   later runtime `updated_at`. On a tie (switching on or off may not move it):
 *   - a push whose `enabled` differs from the polled grid's was built before the switch the row
 *     already shows (or the poll is a moment behind the engine): the polled grid wins, so the
 *     pill never describes a different switch position from the one shown next to it;
 *   - otherwise the one that arrived last.
 *   The pill is that runtime's `status` (§12.3), never the stored status, which also trails.
 */
export function liveGrid(
  grid: GridOut,
  pushed: WsGridRuntimeEntry | undefined,
  feedGreen: boolean,
  arrivals: LiveGridArrivals = {},
): LiveGrid {
  const rest: LiveGrid = {
    enabled: grid.enabled,
    status: statusOf(grid.runtime, grid.status),
    runtime: grid.runtime,
    source: "rest",
  };
  if (!feedGreen || !pushed) return rest;
  const restAt = timeOf(grid.runtime?.updated_at);
  const pushedAt = timeOf(pushed.runtime.updated_at);
  let restIsNewer: boolean;
  if (restAt !== null && pushedAt !== null && restAt !== pushedAt) {
    restIsNewer = restAt > pushedAt;
  } else if (restAt !== null && pushedAt === null) {
    restIsNewer = true;
  } else if (restAt === null && pushedAt !== null) {
    restIsNewer = false;
  } else if (typeof pushed.enabled === "boolean" && pushed.enabled !== grid.enabled) {
    // The same runtime time, but the push still carries the other switch position: it predates
    // the switch the polled grid shows (whose answer is written into the list at once). Its pill
    // would contradict the switch beside it (e.g. ON with "stopped"), so the polled grid wins
    // until a push agrees or brings a newer runtime. A poll that is behind catches up within 3 s.
    restIsNewer = true;
  } else {
    // The same runtime time (or none on either side): whichever arrived last. Unknown arrival
    // times keep the push, which comes every second.
    const restRx = arrivals.restReceivedAt ?? null;
    const pushRx = arrivals.pushReceivedAt ?? null;
    restIsNewer = restRx !== null && pushRx !== null && restRx > pushRx;
  }
  if (restIsNewer) return rest;
  return {
    enabled: grid.enabled,
    status: statusOf(pushed.runtime, pushed.status),
    runtime: pushed.runtime,
    source: "feed",
  };
}

// ---------------------------------------------------------------------------------------------
// Grid row cells
// ---------------------------------------------------------------------------------------------

/** True when a decimal string is exactly zero ("0", "0.000", "-0"); false for anything else. */
export function isZeroDecimal(value: DecimalString | null | undefined): boolean {
  if (typeof value !== "string" || !isPlainDecimal(value)) return false;
  return new GD(value.trim()).isZero();
}

/** OPEN: "5/8" (open orders / the grid's order cap), "5/—" without a cap. */
export function openText(runtime: GridRuntimeSummary | undefined): string {
  if (!runtime) return DASH;
  return `${runtime.open_orders}/${runtime.rest_cap === null ? DASH : runtime.rest_cap}`;
}

/**
 * INVENTORY: what the held position is worth now ("$42"), "—" when the grid holds nothing. Without
 * a current price the engine has no value; the cost is shown then, so a position never hides.
 */
export function inventoryText(runtime: GridRuntimeSummary | undefined): string {
  if (!runtime || isZeroDecimal(runtime.inventory_size)) return DASH;
  const value = runtime.inventory_value_usd ?? runtime.inventory_cost_usd;
  return isZeroDecimal(value) ? DASH : formatUsd(value);
}

/**
 * True when the grid has never traded: no fill ever (its volume is zero). Its realised PnL is
 * then "—", not "$0.00", so an idle grid does not look like a break-even one.
 */
export function neverTraded(runtime: GridRuntimeSummary | undefined): boolean {
  return !runtime || (isZeroDecimal(runtime.volume_usd) && isZeroDecimal(runtime.realised_pnl_usd));
}

/** REALISED: "$3.21", "-$0.40", "—" for a grid that never traded. */
export function realisedText(runtime: GridRuntimeSummary | undefined): string {
  if (!runtime || neverTraded(runtime)) return DASH;
  return formatUsd(runtime.realised_pnl_usd, { decimals: 2 });
}

/**
 * REALISED's second line: "est. funding -$0.01" when the grid has a funding estimate (Hyperliquid,
 * Lighter: never credited, D-107); null when there is none.
 */
export function estFundingText(runtime: GridRuntimeSummary | undefined): string | null {
  if (!runtime || isZeroDecimal(runtime.funding_estimate_usd)) return null;
  if (!isPlainDecimal(runtime.funding_estimate_usd)) return null;
  return `est. funding ${formatUsd(runtime.funding_estimate_usd, { decimals: 2 })}`;
}

export const EST_FUNDING_TIP =
  "An estimate from the displayed funding rate, whose unit is not confirmed yet. It is not in the paper balance or in realised PnL.";

/** RANGE from the runtime ("104.150–117.776", padded to the tick), or null when it has none. */
export function runtimeRangeText(
  runtime: GridRuntimeSummary | undefined,
  tickSize: string | undefined,
): string | null {
  if (!runtime?.range_min || !runtime.range_max) return null;
  return `${displayPrice(runtime.range_min, tickSize)}–${displayPrice(runtime.range_max, tickSize)}`;
}

/** The asset a grid's position is counted in: SOL for SOL-PERP and SOL/USDC. */
export function baseAsset(symbol: string): string {
  return symbol.includes("/") ? symbol.split("/")[0]! : symbol.split("-")[0]!;
}

/** The size of a held position with its asset, for the confirm dialogs: "0.395 SOL". */
export function heldText(runtime: GridRuntimeSummary | undefined, base: string): string {
  return `${formatPrice(runtime?.inventory_size ?? "0")} ${base}`;
}

// ---------------------------------------------------------------------------------------------
// The editor's live rung states (§12.5)
// ---------------------------------------------------------------------------------------------

/**
 * A rung as the chart overlay colours it: `resting` = a live bid; `holding` = held, exiting,
 * parked, dust or settling (inventory the grid owns); `waiting` = everything else.
 */
export function rungOverlayStatus(rung: RungRuntime): OverlayRung["status"] {
  switch (rung.phase) {
    case "bidding":
      return "resting";
    case "holding":
    case "exiting":
    case "parked":
    case "dust":
    case "settling":
      return "holding";
    case "idle":
      return "waiting";
  }
}

/** Every rung of the running grid (current ladder and carry-over) for the chart overlay. */
export function runtimeOverlayRungs(detail: GridRuntimeDetail): OverlayRung[] {
  return [...detail.rungs, ...detail.carry_over]
    .map((rung) => ({
      price: rung.price,
      notionalUsd: rung.notional_usd,
      status: rungOverlayStatus(rung),
      flagged: false,
    }))
    .sort((a, b) => new GD(a.price).comparedTo(new GD(b.price)));
}

/** The exact value of a decimal string, or zero for a missing or unreadable one. */
function gd(value: DecimalString | null | undefined) {
  return typeof value === "string" && isPlainDecimal(value) ? new GD(value.trim()) : new GD(0);
}

export interface RuntimeSplit {
  /** What the live bids are worth: price × the unfilled size of every live bid. */
  resting: DecimalString;
  /** The inventory's cost. */
  holding: DecimalString;
  /** The rest of the total: total − resting − holding, never below zero. */
  waiting: DecimalString;
  total: DecimalString;
}

/**
 * The split bar of a running grid: resting now (the live bids' value), holding (inventory cost),
 * waiting (what is left of the total size). Exact decimal arithmetic.
 */
export function runtimeSplit(detail: GridRuntimeDetail, totalUsd: DecimalString): RuntimeSplit {
  let resting = new GD(0);
  for (const rung of [...detail.rungs, ...detail.carry_over]) {
    const bid = rung.bid;
    if (rung.phase !== "bidding" || bid === null) continue;
    if (bid.price === null) {
      resting = resting.plus(gd(rung.notional_usd));
      continue;
    }
    const unfilled = gd(bid.size).minus(gd(bid.filled_size));
    if (unfilled.gt(0)) resting = resting.plus(gd(bid.price).times(unfilled));
  }
  const holding = gd(detail.summary.inventory_cost_usd);
  const total = gd(totalUsd);
  const rest = total.minus(resting).minus(holding);
  return {
    resting: canon(resting),
    holding: canon(holding),
    waiting: canon(rest.isNegative() ? new GD(0) : rest),
    total: canon(total),
  };
}

/** "$208": a split amount as whole dollars (display rounding only, D-079). */
export function splitUsd(value: DecimalString | null | undefined): string {
  return typeof value === "string" && isPlainDecimal(value)
    ? `$${formatPrice(roundForDisplay(value.trim(), 0))}`
    : DASH;
}

/**
 * The running grid's split legend in whole dollars that add up: resting, holding and the total
 * are each rounded for display, and waiting is the rounded total minus the other two (never
 * below $0), worked out exactly with GD, like the preview's legend (capitalSplitLegend).
 */
export function runtimeSplitLegend(
  resting: DecimalString | null | undefined,
  holding: DecimalString | null | undefined,
  total: DecimalString | null | undefined,
): { resting: string; holding: string; waiting: string; total: string } {
  const readable = (v: DecimalString | null | undefined): v is string =>
    typeof v === "string" && isPlainDecimal(v);
  if (!readable(resting) || !readable(holding) || !readable(total)) {
    return {
      resting: splitUsd(resting),
      holding: splitUsd(holding),
      waiting: DASH,
      total: splitUsd(total),
    };
  }
  const restingWhole = new GD(roundForDisplay(resting.trim(), 0));
  const holdingWhole = new GD(roundForDisplay(holding.trim(), 0));
  const totalWhole = new GD(roundForDisplay(total.trim(), 0));
  const rest = totalWhole.minus(restingWhole).minus(holdingWhole);
  const waitingWhole = rest.isNegative() ? new GD(0) : rest;
  return {
    resting: `$${formatPrice(canon(restingWhole))}`,
    holding: `$${formatPrice(canon(holdingWhole))}`,
    waiting: `$${formatPrice(canon(waitingWhole))}`,
    total: `$${formatPrice(canon(totalWhole))}`,
  };
}

export interface RunningCounts {
  bidsLive: number;
  /** Rungs that hold inventory and are not parked or settling (holding, exiting, dust). */
  holding: number;
  parked: number;
  cycles: number;
  settling: number;
}

/** The line under the chart: how many rungs rest, hold, are parked; cycles; settling. */
export function runningCounts(detail: GridRuntimeDetail): RunningCounts {
  const all = [...detail.rungs, ...detail.carry_over];
  return {
    bidsLive: detail.summary.bids_live,
    holding: all.filter((r) => r.phase === "holding" || r.phase === "exiting" || r.phase === "dust")
      .length,
    parked: all.filter((r) => r.phase === "parked").length,
    cycles: detail.summary.cycles,
    settling: all.filter((r) => r.phase === "settling").length,
  };
}

/** "error: The grid stopped on an error": a status and the engine's reason, for a sentence. */
function statusWithReason(status: string, reason: string | null | undefined): string {
  const why = typeof reason === "string" ? reason.trim().replace(/\.$/, "") : "";
  return why === "" ? status : `${status}: ${why}`;
}

/**
 * Whether the engine can place orders right now, as the editor's banner needs it: "armed",
 * "disarmed" (also while disarming, or while the kill switch runs), or "unknown" (not read yet,
 * or arming: it may still end disarmed).
 */
export type BannerEngineState = "armed" | "disarmed" | "unknown";

/** The banner's engine state from the arm and kill switches' states (null = unknown). */
export function bannerEngineState(
  armState: ArmState | null,
  killState: KillState | null,
): BannerEngineState {
  // The kill switch disarms the engine and cancels everything: nothing is placed meanwhile.
  if (killState === "running") return "disarmed";
  switch (armState) {
    case "armed":
      return "armed";
    case "disarmed":
    case "disarming":
      return "disarmed";
    default:
      // "arming" may still end disarmed (a refused arm), and null was not read yet.
      return "unknown";
  }
}

/**
 * The statuses the engine gives a switched-on grid only while it is armed (derive_status checks
 * the arm for each), so the status alone says the engine was armed when it was derived.
 */
const ARMED_ONLY_STATUSES: ReadonlySet<string> = new Set([
  "running",
  "max_position",
  "out_of_range",
  "rate_limited",
]);

/**
 * The banner over a grid that is switched on: saving it changes what trades (D-127). The
 * engine's reason for the status follows it, so "open the grid to see why" (the status legend)
 * finds the why: "This grid is running (error: Lighter rejected the order). …".
 *
 * Saving cancels every live bid of the grid in any arm state (the reload, §9.10). Only an armed
 * engine places the new ladder's bids; a disarmed one places nothing until the arm (Phase 4
 * review: the banner promised re-placed bids after a restart, while a save removed them). So:
 * - disarmed (the engine says so, or the grid's status is `disarmed`): the bids come back only
 *   when you arm. A disarmed engine wins over a status that says armed: that status is older,
 *   and the banner must never promise orders that will not be placed;
 * - armed (the engine says so, or it is unknown but the status is one only an armed engine
 *   gives): the bids are re-placed at once;
 * - unknown: says both, without promising either.
 */
export function runningBannerText(
  status: GridStatus,
  reason?: string | null,
  engine: BannerEngineState = "unknown",
): string {
  const what = statusWithReason(status, reason);
  if (status === "disarmed" || engine === "disarmed") {
    // A `disarmed` status already says it; any other status gets the engine's state added.
    const head =
      status === "disarmed"
        ? `This grid is switched on (${what}).`
        : `This grid is switched on (${what}) and the engine is disarmed.`;
    return `${head} Saving applies the new settings now: its resting bids are cancelled, and the new ladder's bids are placed only once you arm; held positions keep the take-profits they have resting.`;
  }
  if (engine === "armed" || ARMED_ONLY_STATUSES.has(status)) {
    return `This grid is running (${what}). Saving applies the new settings at once: its bids are cancelled and re-placed from the new ladder; held positions keep their take-profits.`;
  }
  return `This grid is switched on (${what}). Saving applies the new settings at once: its bids are cancelled, and the new ladder's bids are placed while the engine is armed (none while it is disarmed); held positions keep their take-profits.`;
}

// ---------------------------------------------------------------------------------------------
// Stop exits waiting for the arm
// ---------------------------------------------------------------------------------------------

/**
 * A switched-on grid whose stop loss fired while the engine could not trade (DISARMED, or the
 * grid in ERROR): its orders are cancelled, it still holds its inventory, and the next arm sells
 * that inventory at once (the runner's activation resumes the stop exit, D-114).
 */
export interface PendingStopExit {
  gridId: number;
  symbol: string;
  venue: VenueId;
  /** The grid's held size, the engine's decimal string. */
  size: DecimalString;
}

/**
 * The grid's pending stop exit, or null. Switching the grid off aborts it (the position stays),
 * so only a grid that is still switched on counts.
 */
export function pendingStopExit(grid: GridOut, live: LiveGrid): PendingStopExit | null {
  if (!live.enabled || live.runtime.stop_state !== "exiting") return null;
  return {
    gridId: grid.id,
    symbol: grid.config.symbol,
    venue: grid.config.venue,
    size: live.runtime.inventory_size,
  };
}

/**
 * The Arm panel's warning for one pending stop exit: typing ARM sells that grid's inventory.
 * `venueLabel` is the venue's display name ("Lighter").
 */
export function armSellsText(exit: PendingStopExit, venueLabel: string): string {
  const held = `${formatPrice(exit.size)} ${baseAsset(exit.symbol)}`;
  return `Arming sells grid ${exit.gridId}'s inventory at once (${held}, ${exit.symbol} on ${venueLabel}): its stop loss fired and the sale is waiting for the arm. To keep the position, switch grid ${exit.gridId} off before arming.`;
}

/**
 * The banner over a grid that is switched OFF but whose status still says something (a stop loss
 * that fired, an error, orders still being cancelled, a reconciliation mismatch …), with the
 * engine's reason; null for a plain "stopped" grid with nothing to say.
 */
export function stoppedStatusText(status: GridStatus, reason?: string | null): string | null {
  const hasReason = typeof reason === "string" && reason.trim() !== "";
  if (status === "stopped" && !hasReason) return null;
  return `This grid is switched off (${statusWithReason(status, reason)}).`;
}

/** "Running: 4 resting · 1 holding · 0 parked · 14 cycles" (+ " · 1 settling" when not 0). */
export function runningLine(counts: RunningCounts): string {
  const base = `Running: ${counts.bidsLive} resting · ${counts.holding} holding · ${counts.parked} parked · ${counts.cycles} cycles`;
  return counts.settling > 0 ? `${base} · ${counts.settling} settling` : base;
}
