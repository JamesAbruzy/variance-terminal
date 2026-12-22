// Display helpers for the paper engine's controls (Phase 4 §12): the arm state's word, the order
// budgets, the kill switch's progress, re-arm after a restart and the park-far-exits input.
// Pure functions that only turn the engine's answers into text; no money arithmetic happens here.

import type {
  ArmState,
  EngineControlStatus,
  KillState,
  RateBudgetOut,
  RateWindowOut,
  RearmThisStart,
  VenueId,
} from "../api/types";
import { compareDecimal } from "./decimal";
import { DASH, formatClockUtc } from "./format";
import { venueName } from "./venues";

// ---------------------------------------------------------------------------------------------
// The ENGINE cell
// ---------------------------------------------------------------------------------------------

export type EngineWordTone = "plain" | "warn" | "danger";

/**
 * The status strip's ENGINE value: KILLING… (danger) while the kill switch runs, else the arm
 * state; ARMED in the warning colour, because an armed engine trades. null = unknown ("—").
 */
export function engineStateWord(
  armState: ArmState | null,
  killState: KillState | null,
): { text: string; tone: EngineWordTone } | null {
  if (killState === "running") return { text: "KILLING…", tone: "danger" };
  switch (armState) {
    case "disarmed":
      return { text: "DISARMED", tone: "plain" };
    case "arming":
      return { text: "ARMING…", tone: "plain" };
    case "armed":
      return { text: "ARMED", tone: "warn" };
    case "disarming":
      return { text: "DISARMING…", tone: "plain" };
    default:
      return null;
  }
}

// ---------------------------------------------------------------------------------------------
// Order budgets (rate gates, D-119)
// ---------------------------------------------------------------------------------------------

/** "min" for a 60 s window, "10 s" otherwise: "26/30 per min", "45/50 per 10 s". */
export function windowLabel(seconds: number): string {
  return seconds === 60 ? "min" : `${seconds} s`;
}

/** "Lighter main" — a venue and an account, as every engine view names them. */
export function accountLabel(venue: VenueId, account: string): string {
  return `${venueName(venue)} ${account}`;
}

/** "Lighter main requests: 26/30 per min" for every window of every gate. */
export function rateBudgetLines(budgets: readonly RateBudgetOut[]): string[] {
  return budgets.flatMap((gate) =>
    gate.windows.map(
      (w: RateWindowOut) =>
        `${accountLabel(gate.venue, gate.account)} ${w.name}: ${w.remaining}/${w.limit} per ${windowLabel(w.window_seconds)}`,
    ),
  );
}

export const RATE_BUDGET_TIP =
  "The lowest order budget left over every venue window: requests the engine may still send in its share of each venue's rate limit (market data keeps the rest).";

/** The RATE BUDGET cell's ⓘ: the sentence above, then every window when they are known. */
export function rateBudgetTip(budgets: readonly RateBudgetOut[] | undefined): string {
  const lines = rateBudgetLines(budgets ?? []);
  return lines.length === 0 ? RATE_BUDGET_TIP : `${RATE_BUDGET_TIP} ${lines.join("; ")}.`;
}

/** "orders 2 · cancels 1 · reads 1": what used a window's budget. */
export function usedByText(w: RateWindowOut): string {
  return `orders ${w.used_by.orders} · cancels ${w.used_by.cancels} · reads ${w.used_by.reads}`;
}

// ---------------------------------------------------------------------------------------------
// Kill switch
// ---------------------------------------------------------------------------------------------

/**
 * "Lighter main: 2 order(s) still in flight" for every account the kill switch has not finished.
 * An account without a reason yet says "cancelling".
 */
export function killPendingLines(status: EngineControlStatus | undefined): string[] {
  if (!status) return [];
  return status.kill.accounts
    .filter((a) => a.state !== "done")
    .map(
      (a) =>
        `${accountLabel(a.venue, a.account)}: ${a.reason ?? a.last_error ?? (a.state === "error" ? "error" : "cancelling")}`,
    );
}

/**
 * Can this engine's kill switch reach any order?
 * - `reaches`: it holds the trading lease, or it LOST a lease it held and is retrying (cancels are
 *   not permit-gated, so they still reach its venues);
 * - `no_lease`: it never held the lease, so it has no orders to cancel while the engine that holds
 *   the lease keeps trading;
 * - `unknown`: the engine did not say (not read yet, or an engine from before these fields).
 * Only `no_lease` disables the kill: a kill switch must fail toward being available.
 */
export type KillReach = "reaches" | "no_lease" | "unknown";

export function killReach(fields: {
  leaseHeld: boolean | null | undefined;
  leaseLost: boolean | null | undefined;
  /** The engine's own answer, when it sends one; it wins over the lease fields. */
  killAllowed?: boolean | null | undefined;
}): KillReach {
  if (typeof fields.killAllowed === "boolean") return fields.killAllowed ? "reaches" : "no_lease";
  if (fields.leaseHeld === true) return "reaches";
  if (fields.leaseHeld === false && typeof fields.leaseLost === "boolean") {
    return fields.leaseLost ? "reaches" : "no_lease";
  }
  return "unknown";
}

/** The kill reach from GET /api/engine (the kill dialog's fallback when the heartbeat is unsure). */
export function controlKillReach(status: EngineControlStatus | null | undefined): KillReach {
  if (!status) return "unknown";
  return killReach({
    leaseHeld: status.lease.held,
    leaseLost: status.lease.lost,
    killAllowed: status.kill.kill_allowed,
  });
}

// ---------------------------------------------------------------------------------------------
// Re-arm after a restart (D-121)
// ---------------------------------------------------------------------------------------------

/** "12:00:05 UTC" from an ISO time, "—" without one. */
export function clockUtc(iso: string | null | undefined): string {
  const clock = formatClockUtc(iso);
  return clock === DASH ? DASH : `${clock} UTC`;
}

/**
 * The re-arm panel's "This start" line: `off`, `re-armed at {time}`, `stayed disarmed: {reasons}`,
 * or `checking…` while the engine still waits for its checks.
 */
export function rearmThisStartText(thisStart: RearmThisStart | null | undefined): string {
  if (!thisStart) return "This start: checking…";
  switch (thisStart.result) {
    case "off":
      return "This start: off";
    case "pending":
      return "This start: checking…";
    case "rearmed":
      return `This start: re-armed at ${clockUtc(thisStart.decided_at)}`;
    case "stayed_disarmed":
      return `This start: stayed disarmed: ${thisStart.reasons.join("; ")}`;
  }
}

// ---------------------------------------------------------------------------------------------
// Park far exits (D-115)
// ---------------------------------------------------------------------------------------------

/** Whole bps with at most 2 decimals, like the engine accepts ("800", "12.5", "0"). */
const BPS_TEXT = /^\d{1,5}(\.\d{1,2})?$/;

/**
 * Why a park-far-exits value cannot be saved, or null when it can: 0 to 10000 bps with at most
 * 2 decimals (the engine checks the same and answers 422 otherwise). Compared as decimal text,
 * never as a float.
 */
export function parkBpsError(text: string): string | null {
  const t = text.trim();
  if (t === "") return "Enter a number of bps (0 turns parking off).";
  if (!BPS_TEXT.test(t)) return "Use a number of bps with at most 2 decimals, e.g. 800.";
  if (compareDecimal(t, "10000") > 0) return "At most 10000 bps.";
  return null;
}

// ---------------------------------------------------------------------------------------------
// The Grid Trading page's banners (§12.3)
// ---------------------------------------------------------------------------------------------

/** "Paper Lighter is halted: …. It reloads by itself; orders there are not matched meanwhile." */
export function haltedText(venue: VenueId, reason: string): string {
  return `Paper ${venueName(venue)} is halted: ${reason}. It reloads by itself; orders there are not matched meanwhile.`;
}

/**
 * "3 orders are still resting from before the restart and can still fill. …": the paper venue
 * keeps matching them whatever the arm state, so bids can fill and build a position while
 * DISARMED, with no take-profit resting until the engine is armed.
 */
export function restingAfterRestartText(n: number): string {
  return `${n} ${n === 1 ? "order is" : "orders are"} still resting from before the restart and can still fill. While DISARMED the engine places no take-profits or new bids; a stop loss only cancels the grid's orders, and selling waits until you arm. Arm to resume, or switch the grids off (or use the kill switch) to cancel them.`;
}

/**
 * How many grid orders from the previous run still rest while the engine is DISARMED, or 0.
 * A boot never cancels anything (D-103); once the engine was armed or the orders are gone, the
 * banner no longer applies (a disarm still cancelling is not "from before the restart").
 */
export function restingFromBeforeRestart(data: EngineControlStatus): number {
  if (data.arm_state !== "disarmed" || data.kill.state === "running") return 0;
  if (data.disarm.cancelling > 0) return 0;
  return Math.min(data.boot.orders_from_previous_run, data.open_orders);
}

// ---------------------------------------------------------------------------------------------
// The trading lease (§10.2)
// ---------------------------------------------------------------------------------------------

/** Shown until the engine's own lease sentence is read (or when it has none). */
export const LEASE_FALLBACK =
  "This engine does not hold the trading lease: it serves market data only.";

/**
 * Under each engine setting while this engine does not hold the trading lease (Phase 4 review):
 * it would store the change in the shared database, but the engine that trades keeps the copy it
 * read at its start, so the change would look applied and do nothing.
 */
export const SETTINGS_NEED_LEASE = "Settings changed here do not reach the engine that trades.";

/**
 * True unless the engine said it holds the trading lease. Fails closed: a missing or unreadable
 * answer counts as not held.
 */
export function leaseNotHeld(data: EngineControlStatus): boolean {
  return data.lease.held !== true;
}

/** The engine's own sentence for a lease it does not hold, or the plain fallback. */
export function leaseMessage(data: EngineControlStatus): string {
  const message = data.lease.message;
  return typeof message === "string" && message.trim() !== "" ? message : LEASE_FALLBACK;
}

// ---------------------------------------------------------------------------------------------
// The Live Dashboard's paper accounts (§12.6)
// ---------------------------------------------------------------------------------------------

/** The engine is in PAPER mode and holds the lease, yet it has no paper account. */
export const NO_PAPER_ACCOUNTS_STARTUP =
  "No paper accounts: market data is off (MARKET_DATA_ENABLED), no market-data venue is enabled (MARKET_DATA_VENUES), or the paper venues did not start (see the engine log; is the database migrated? README, Running grids on paper).";
export const NO_PAPER_ACCOUNTS_LIVE =
  "No paper accounts: paper accounts exist only in PAPER mode (TRADING_MODE=paper).";
/** The engine's state could not be read: every cause is still possible. */
export const NO_PAPER_ACCOUNTS_UNKNOWN =
  "No paper accounts. The engine's state cannot be read, so the cause is not known: TRADING_MODE is not paper, this engine does not hold the trading lease, market data is off, or the paper venues did not start.";
/** The engine's state is still being read (the first poll). */
export const NO_PAPER_ACCOUNTS_READING =
  "No paper accounts. Reading the engine's state to say why…";

/**
 * Why GET /api/positions lists no paper account (Phase 4 review). The engine answers an empty
 * list for every cause, so the cause comes from GET /api/engine: live mode, no trading lease
 * (its paper accounts are on the engine that holds it), else one of the start-up causes, worded
 * like the engine's own arm refusal. `control`: the engine's state, or null/undefined while it is
 * not known; `failed`: its latest poll failed (then old values are not trusted).
 */
export function noPaperAccountsText(
  control: EngineControlStatus | null | undefined,
  failed = false,
): string {
  if (failed) return NO_PAPER_ACCOUNTS_UNKNOWN;
  if (!control) return NO_PAPER_ACCOUNTS_READING;
  if (control.trading_mode === "live") return NO_PAPER_ACCOUNTS_LIVE;
  if (leaseNotHeld(control)) {
    return `No paper accounts in this window. ${leaseMessage(control)} Paper accounts exist only on the engine that holds the trading lease.`;
  }
  return NO_PAPER_ACCOUNTS_STARTUP;
}
