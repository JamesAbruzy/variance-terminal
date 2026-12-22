// The 7 venues in registry order (engine/app/venues/registry.py). Kept here as well so the header
// chips can render immediately, before /api/venues or the first heartbeat has arrived.

import type { VenueHealth, VenueId } from "../api/types";

export interface VenueLabel {
  id: VenueId;
  name: string;
}

export const VENUES: readonly VenueLabel[] = [
  { id: "hyperliquid", name: "Hyperliquid" },
  { id: "lighter", name: "Lighter" },
  { id: "variational", name: "Variational" },
  { id: "risex", name: "RISEx" },
  { id: "binance", name: "Binance" },
  { id: "okx", name: "OKX" },
  { id: "bybit", name: "Bybit" },
];

export function venueName(id: VenueId): string {
  return VENUES.find((v) => v.id === id)?.name ?? id;
}

/**
 * The engine's only account label per venue in Phase 1. Mirrors MAIN_ACCOUNT in
 * engine/app/venues/base.py (DECISIONS D-025): build_adapters keys every adapter as (venue, "main").
 */
export const MAIN_ACCOUNT = "main";

export interface CurrentContext {
  /** null = no venue selected (there is none until the venue switcher arrives). */
  venue: string | null;
  account: string;
  profile: string;
}

/**
 * Current venue, account and profile, as shown in the header and the sidebar. Both read this one
 * constant, so they can never show two different "current" values. It only states what the
 * engine really has: no venue is selected, and the account is the engine's `main` account. Real
 * switchers (and per-grid sub-accounts) arrive in Phase 5.
 */
export const CURRENT_CONTEXT: Readonly<CurrentContext> = {
  venue: null,
  account: MAIN_ACCOUNT,
  profile: "default",
};

/**
 * A connected venue that has been silent for this long counts as stale. Adapters call
 * `mark_heard()` on every message, and a subscribed book updates far more often than this, so
 * 5 s of silence means the socket is open but the data has stopped (half-open TCP, a stall on
 * the venue's side). The adapter's `connected` flag alone would keep saying "yes" then.
 */
export const VENUE_FRESH_MS = 5000;

/**
 * - grey:  not connected (or no health yet)
 * - green: connected and heard from less than VENUE_FRESH_MS ago
 * - amber: connected, but silent for longer, or never heard at all ("stale")
 */
export type VenueTone = "green" | "amber" | "grey";

/** The word for each state, shared by the header chips and System Monitoring. */
export const VENUE_WORD: Record<VenueTone, string> = {
  green: "connected",
  amber: "stale",
  grey: "not connected",
};

/**
 * How healthy is one venue's feed? `ageMs` is how long ago the venue was last heard; get it from
 * `EngineView.ageOf(health.last_heard_at)`, which measures it without trusting the browser's and
 * the server's clocks to agree. null means "never heard", which is stale, not fresh.
 */
export function venueTone(health: VenueHealth | undefined, ageMs: number | null): VenueTone {
  if (health?.connected !== true) return "grey";
  return ageMs !== null && ageMs < VENUE_FRESH_MS ? "green" : "amber";
}

export interface ConnectedVenueChip {
  venue: VenueLabel;
  /** Last measured latency. Frozen while the venue is stale, so only trust it when green. */
  latencyMs: number | null;
  /** green = fresh; amber = connected but stale (it keeps its own chip, never the n/c one). */
  tone: "green" | "amber";
  /** How long ago the venue was last heard; null = never. */
  ageMs: number | null;
}

export interface VenueChips {
  /** Venues that are connected (fresh or stale), in registry order: one chip each. */
  connected: ConnectedVenueChip[];
  /** Everything else (no health yet, or connected=false), in registry order: one summary chip. */
  notConnected: VenueLabel[];
}

/**
 * Split the venues into the header's chips. Like the reference header, only connected venues get
 * their own chip; the rest collapse into one "N n/c" chip, so the row stays short enough to fit
 * and no venue's status can silently scroll out of sight.
 *
 * `ageOf` turns a server timestamp into an age in ms (EngineView.ageOf), so each connected chip
 * can say whether its data is still arriving (see venueTone).
 */
export function splitVenueChips(
  venues: readonly VenueLabel[],
  health: readonly VenueHealth[],
  ageOf: (serverIso: string | null) => number | null,
): VenueChips {
  const connected: ConnectedVenueChip[] = [];
  const notConnected: VenueLabel[] = [];
  for (const venue of venues) {
    const h = health.find((v) => v.id === venue.id);
    if (h?.connected === true) {
      const ageMs = ageOf(h.last_heard_at);
      const tone = venueTone(h, ageMs) === "green" ? "green" : "amber";
      connected.push({ venue, latencyMs: h.latency_ms, tone, ageMs });
    } else {
      notConnected.push(venue);
    }
  }
  return { connected, notConnected };
}
