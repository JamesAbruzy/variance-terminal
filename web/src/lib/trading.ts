// Display helpers for the paper trading views (Phase 4 §12.6, §12.7): orders, fills, positions,
// paper accounts and reconciliation. Pure functions that turn the engine's answers into text.
// Every number is the engine's own decimal string; nothing here does arithmetic on it.

import type { MismatchOut, OrderOut, OrderPurpose } from "../api/types";
import { isPlainDecimal } from "./decimal";
import { DASH, formatPrice, formatUsd } from "./format";

/** "bid", "take-profit", "stop exit"; "—" for an order no grid owns. */
export function purposeWord(purpose: OrderPurpose | null): string {
  switch (purpose) {
    case "bid":
      return "bid";
    case "take_profit":
      return "take-profit";
    case "stop_exit":
      return "stop exit";
    default:
      return DASH;
  }
}

/** "partially filled" for "partially_filled": the engine's state words, readable. */
export function stateWord(state: OrderOut["state"]): string {
  return state.replace("_", " ");
}

/**
 * The tags an open order needs besides its state: `unknown outcome` (sent, the venue's answer
 * was unclear; it is looked up, never re-sent) and `cancelling` (a cancel is requested and kept
 * until the order is closed).
 */
export function orderTags(order: OrderOut): string[] {
  const tags: string[] = [];
  if (order.unknown_outcome) tags.push("unknown outcome");
  if (order.cancel_requested) tags.push("cancelling");
  return tags;
}

/** "Grid 3", or "—" for an order or position no grid owns. */
export function gridLabel(gridId: number | null | undefined): string {
  return gridId === null || gridId === undefined ? DASH : `Grid ${gridId}`;
}

/** "Grid 3, Grid 4" for a position several grids hold; "—" for none. */
export function gridsLabel(gridIds: readonly number[]): string {
  return gridIds.length === 0 ? DASH : gridIds.map((id) => `Grid ${id}`).join(", ");
}

/** A price or size exactly as the engine sent it, with thousands separators; "—" for none. */
export function plain(value: string | null | undefined): string {
  return typeof value === "string" && isPlainDecimal(value) ? formatPrice(value) : DASH;
}

/** A USD amount with cents, "$3.21" / "-$0.40"; "—" for none. */
export function usd2(value: string | null | undefined): string {
  return formatUsd(value ?? null, { decimals: 2 });
}

/** "26/60 per min": an account's order budget as the paper venue reports it. */
export function budgetText(
  budget: { limit: number; remaining: number; window_seconds: number } | null,
): string {
  if (budget === null) return DASH;
  const per = budget.window_seconds === 60 ? "min" : `${budget.window_seconds} s`;
  return `${budget.remaining}/${budget.limit} per ${per}`;
}

/**
 * Mismatches in the order System Monitoring lists them: open ones first (errors, then warnings,
 * then info), newest first within each, then the resolved ones, newest first.
 */
export function sortMismatches(list: readonly MismatchOut[]): MismatchOut[] {
  const rank = { error: 0, warning: 1, info: 2 } as const;
  return [...list].sort((a, b) => {
    const openA = a.resolved_at === null ? 0 : 1;
    const openB = b.resolved_at === null ? 0 : 1;
    if (openA !== openB) return openA - openB;
    if (openA === 0 && rank[a.severity] !== rank[b.severity]) {
      return rank[a.severity] - rank[b.severity];
    }
    return b.created_at.localeCompare(a.created_at);
  });
}
