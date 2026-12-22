import { describe, expect, it } from "vitest";
import type { VenueHealth, VenueId } from "../api/types";
import {
  CURRENT_CONTEXT,
  MAIN_ACCOUNT,
  VENUES,
  VENUE_FRESH_MS,
  splitVenueChips,
  venueTone,
} from "./venues";

describe("CURRENT_CONTEXT", () => {
  it("only claims what the engine has: no venue selected, the engine's 'main' account", () => {
    // Same label as MAIN_ACCOUNT in engine/app/venues/base.py (D-025).
    expect(MAIN_ACCOUNT).toBe("main");
    expect(CURRENT_CONTEXT).toEqual({ venue: null, account: "main", profile: "default" });
  });
});

// A server timestamp per age, so tests can say "heard 1 s ago" without real clocks.
const HEARD_AT = (ageMs: number) => `heard-${ageMs}`;
const ageOf = (iso: string | null) => (iso === null ? null : Number(iso.slice("heard-".length)));

function health(
  id: VenueId,
  connected: boolean,
  latency_ms: number | null = null,
  heardAgoMs: number | null = connected ? 0 : null,
): VenueHealth {
  return {
    id,
    connected,
    latency_ms,
    last_heard_at: heardAgoMs === null ? null : HEARD_AT(heardAgoMs),
  };
}

describe("venueTone", () => {
  it("is green for a connected venue heard from less than VENUE_FRESH_MS ago", () => {
    expect(VENUE_FRESH_MS).toBe(5000);
    expect(venueTone(health("lighter", true), 0)).toBe("green");
    expect(venueTone(health("lighter", true), VENUE_FRESH_MS - 1)).toBe("green");
  });

  it("is amber (stale) for a connected venue that has gone silent: its data may be frozen", () => {
    // The adapter's socket can stay open while messages stop (half-open TCP, a venue stall).
    expect(venueTone(health("lighter", true), VENUE_FRESH_MS)).toBe("amber");
    expect(venueTone(health("lighter", true), 60_000)).toBe("amber");
  });

  it("is amber for a connected venue that was never heard from (no age is not 'fresh')", () => {
    expect(venueTone(health("lighter", true, 40, null), null)).toBe("amber");
  });

  it("is grey when not connected or when there is no health yet, however recent the age", () => {
    expect(venueTone(health("lighter", false), 0)).toBe("grey");
    expect(venueTone(undefined, 0)).toBe("grey");
    expect(venueTone(undefined, null)).toBe("grey");
  });
});

describe("splitVenueChips", () => {
  it("puts every venue in one not-connected summary when nothing is connected", () => {
    const chips = splitVenueChips(
      VENUES,
      VENUES.map((v) => health(v.id, false)),
      ageOf,
    );
    expect(chips.connected).toEqual([]);
    expect(chips.notConnected.map((v) => v.name)).toEqual([
      "Hyperliquid",
      "Lighter",
      "Variational",
      "RISEx",
      "Binance",
      "OKX",
      "Bybit",
    ]);
  });

  it("treats venues with no health yet (before the first status) as not connected", () => {
    const chips = splitVenueChips(VENUES, [], ageOf);
    expect(chips.connected).toEqual([]);
    expect(chips.notConnected).toHaveLength(7);
  });

  it("keeps connected venues in registry order with their latency, whatever the input order", () => {
    const chips = splitVenueChips(
      VENUES,
      [
        health("bybit", true, 120),
        health("okx", false),
        health("lighter", true, 40),
        health("binance", true, null),
      ],
      ageOf,
    );
    expect(chips.connected.map((c) => [c.venue.name, c.latencyMs, c.tone])).toEqual([
      ["Lighter", 40, "green"],
      ["Binance", null, "green"],
      ["Bybit", 120, "green"],
    ]);
    expect(chips.notConnected.map((v) => v.name)).toEqual([
      "Hyperliquid",
      "Variational",
      "RISEx",
      "OKX",
    ]);
  });
});

describe("splitVenueChips staleness", () => {
  it("keeps a stale or never-heard connected venue on its own amber chip, never in n/c", () => {
    const chips = splitVenueChips(
      VENUES,
      [
        health("hyperliquid", true, 30, 1_000), // fresh
        health("lighter", true, 40, 7_000), // stale: socket open, nothing for 7 s
        health("binance", true, 50, null), // connected, never heard
      ],
      ageOf,
    );
    expect(chips.connected).toEqual([
      { venue: VENUES[0], latencyMs: 30, tone: "green", ageMs: 1_000 },
      { venue: VENUES[1], latencyMs: 40, tone: "amber", ageMs: 7_000 },
      { venue: VENUES[4], latencyMs: 50, tone: "amber", ageMs: null },
    ]);
    expect(chips.notConnected.map((v) => v.id)).toEqual(["variational", "risex", "okx", "bybit"]);
  });
});
