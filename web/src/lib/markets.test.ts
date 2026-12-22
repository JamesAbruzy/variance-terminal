import { describe, expect, it } from "vitest";
import type { MarketListing } from "../api/types";
import {
  MARKET_LISTINGS,
  findListing,
  makeMarketStatus,
  makeMarketTicker,
  makeMarkets,
} from "../test/fixtures";
import {
  MARKETS_INCOMPLETE_POLL_MS,
  allVenuesDisabled,
  chartPath,
  compareByVolume,
  countMarkets,
  formatMarketPrice,
  formatMarketSize,
  joinTickers,
  marketCountsSummary,
  marketTypeLabel,
  marketsIncomplete,
  marketsPollInterval,
  marketsVersion,
  matchesSearch,
  maxRowsNote,
  priceDecimals,
  sizeDecimals,
  tickerKey,
} from "./markets";

describe("marketTypeLabel", () => {
  it("names a perp's settle coin; spot is just Spot", () => {
    expect(marketTypeLabel("perp", "USDT")).toBe("Perp · USDT");
    expect(marketTypeLabel("perp", "USDC")).toBe("Perp · USDC");
    expect(marketTypeLabel("spot", "USDC")).toBe("Spot");
  });
});

describe("chartPath", () => {
  it("builds the chart link, encoding a spot symbol's slash", () => {
    expect(chartPath("binance", "SOL-USDC-PERP")).toBe(
      "/market/chart?venue=binance&symbol=SOL-USDC-PERP",
    );
    expect(chartPath("lighter", "LIT/USDC", "1h")).toBe(
      "/market/chart?venue=lighter&symbol=LIT%2FUSDC&tf=1h",
    );
  });
});

describe("matchesSearch", () => {
  const hype = findListing("hyperliquid", "HYPE/USDC"); // venue_symbol "@107"

  it("matches symbol, base or the venue's own name, ignoring case and spaces around", () => {
    expect(matchesSearch(hype, "")).toBe(true);
    expect(matchesSearch(hype, "  hype/ ")).toBe(true);
    expect(matchesSearch(hype, "@107")).toBe(true);
    expect(matchesSearch(findListing("binance", "SOL-USDC-PERP"), "solusdc")).toBe(true);
    expect(matchesSearch(hype, "btc")).toBe(false);
  });
});

describe("joinTickers and compareByVolume", () => {
  const markets = [
    findListing("lighter", "PRL-PERP"),
    findListing("binance", "SOL-PERP"),
    findListing("binance", "ETH-PERP"),
    findListing("hyperliquid", "ETH-PERP"),
  ];

  it("joins by venue and symbol, then sorts by exact volume, missing volumes last", () => {
    const rows = joinTickers(markets, [
      makeMarketTicker("binance", "SOL-PERP", { volume_24h_quote: "1200000000" }),
      // 9 digits vs 10: a text sort would put this first.
      makeMarketTicker("lighter", "PRL-PERP", { volume_24h_quote: "999999999.99" }),
      makeMarketTicker("binance", "ETH-PERP", { volume_24h_quote: null }),
    ]).sort(compareByVolume);
    expect(rows.map((r) => tickerKey(r.market.venue, r.market.symbol))).toEqual([
      "binance|SOL-PERP",
      "lighter|PRL-PERP",
      // No volume: by symbol, then venue.
      "binance|ETH-PERP",
      "hyperliquid|ETH-PERP",
    ]);
    expect(rows[3]!.ticker).toBeUndefined();
  });
});

describe("allVenuesDisabled", () => {
  it("is true only when every listed venue is switched off", () => {
    const markets = makeMarkets();
    expect(allVenuesDisabled(markets.venues)).toBe(false);
    expect(
      allVenuesDisabled(markets.venues.map((v) => ({ ...v, state: "disabled" as const }))),
    ).toBe(true);
    expect(allVenuesDisabled([])).toBe(false);
  });
});

describe("maxRowsNote", () => {
  it("says how many rows are hidden behind the 200-row cap", () => {
    expect(maxRowsNote(1290)).toBe("Showing 200 of 1290 markets. Narrow the search to see more.");
  });
});

describe("market precision: formatMarketPrice / formatMarketSize", () => {
  // Hyperliquid spot HYPE/USDC: tick 0.000001, lot 0.01, 5 significant figures for prices.
  const hlSpot = findListing("hyperliquid", "HYPE/USDC");
  // Binance spot sends every number with 8 decimals.
  const binanceSpot: MarketListing = {
    ...findListing("binance", "SOL/USDT"),
    symbol: "BTC/USDT",
    tick_size: "0.01000000",
    lot_size: "0.00001000",
  };

  it("lines up a Hyperliquid spot book: 3 decimals at ~86 (5 significant figures)", () => {
    expect(priceDecimals(hlSpot, "86.2")).toBe(3);
    expect(["86.2", "86.19", "86.208"].map((p) => formatMarketPrice(p, hlSpot, "86.2"))).toEqual([
      "86.200",
      "86.190",
      "86.208",
    ]);
    expect(["0.4", "19.35"].map((size) => formatMarketSize(size, hlSpot))).toEqual([
      "0.40",
      "19.35",
    ]);
  });

  it("drops Binance's trailing zeros but keeps a half-tick mid's digit", () => {
    expect(formatMarketPrice("83034.33500000", binanceSpot)).toBe("83,034.335");
    expect(formatMarketPrice("83034.33000000", binanceSpot)).toBe("83,034.33");
    expect(formatMarketSize("0.00123000", binanceSpot)).toBe("0.00123");
    const stable = { ...binanceSpot, tick_size: "0.00010000" };
    expect(formatMarketPrice("1.00082500", stable)).toBe("1.000825");
  });

  it("shows the value as given without a market, and a dash for no value", () => {
    expect(formatMarketPrice("83034.33500000", undefined)).toBe("83,034.33500000");
    expect(priceDecimals(undefined, "1")).toBeNull();
    expect(sizeDecimals(undefined)).toBeNull();
    expect(formatMarketPrice(null, binanceSpot)).toBe("—");
    expect(formatMarketSize(undefined, binanceSpot)).toBe("—");
  });

  it("never throws on an unreadable tick, lot or reference price", () => {
    const odd = { ...binanceSpot, tick_size: "1e-2", lot_size: "" };
    expect(formatMarketPrice("1.5", odd)).toBe("1.5");
    expect(formatMarketSize("1.5", odd)).toBe("1.5");
    // A bad reference only loses the significant-figure rule: the tick still applies.
    expect(priceDecimals(hlSpot, "n/a")).toBe(6);
  });
});

describe("marketsVersion, marketsIncomplete, marketsPollInterval", () => {
  it("builds the same version from the market list and from the status endpoint", () => {
    const status = makeMarketStatus();
    const list = makeMarkets();
    list.venues = status.venues.map((v) => ({
      id: v.id,
      state: v.state,
      market_count: v.market_count,
      markets_loaded_at: v.markets_loaded_at,
      error: "list errors are not part of the version",
    }));
    expect(marketsVersion(list.venues)).toBe(marketsVersion(status.venues));
    expect(marketsVersion(undefined)).toBeNull();
  });

  it("changes when a venue's state, market count or load time changes", () => {
    const base = makeMarkets().venues;
    const v = marketsVersion(base);
    const changed = (patch: Partial<(typeof base)[number]>) =>
      marketsVersion(base.map((venue, i) => (i === 1 ? { ...venue, ...patch } : venue)));
    expect(changed({ state: "loading" })).not.toBe(v);
    expect(changed({ market_count: 99 })).not.toBe(v);
    expect(changed({ markets_loaded_at: "2026-10-10T12:05:01.000Z" })).not.toBe(v);
    expect(changed({ error: "a new message" })).toBe(v);
  });

  it("polls only while a venue is loading or failed", () => {
    const ready = makeMarkets();
    expect(marketsIncomplete(ready)).toBe(false);
    expect(marketsPollInterval(ready)).toBe(false);
    expect(marketsPollInterval(undefined)).toBe(false);

    for (const state of ["loading", "error"] as const) {
      const data = makeMarkets();
      data.venues[1] = { ...data.venues[1]!, state };
      expect(marketsIncomplete(data)).toBe(true);
      expect(marketsPollInterval(data)).toBe(MARKETS_INCOMPLETE_POLL_MS);
    }

    const off = makeMarkets();
    off.venues = off.venues.map((venue) => ({ ...venue, state: "disabled" as const }));
    expect(marketsPollInterval(off)).toBe(false);
  });
});

describe("countMarkets and marketCountsSummary", () => {
  it("counts perps, spots and venues", () => {
    const counts = countMarkets(MARKET_LISTINGS);
    expect(counts).toEqual({ total: 24, perp: 20, spot: 4, venues: 3 });
    expect(marketCountsSummary(counts)).toBe("20 perp · 4 spot across 3 venues");
  });

  it("says 'venue' for one, and handles an empty list", () => {
    expect(marketCountsSummary(countMarkets([findListing("lighter", "LIT/USDC")]))).toBe(
      "0 perp · 1 spot across 1 venue",
    );
    expect(countMarkets([])).toEqual({ total: 0, perp: 0, spot: 0, venues: 0 });
  });
});
