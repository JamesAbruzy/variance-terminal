// Small market helpers shared by Market Overview, the chart page and the Grid Trading tables.
// Nothing here does arithmetic on prices: values stay the engine's strings (DECISIONS D-063).

import type {
  DecimalString,
  MarketListing,
  MarketTicker,
  MarketType,
  MarketsResponse,
  Timeframe,
  VenueId,
  VenueMarketsState,
  VenueMarketsStateName,
} from "../api/types";
import { compareDecimal, decimalsOf, isPlainDecimal, pricePrecision } from "./decimal";
import { formatDecimal } from "./format";
import { venueName } from "./venues";

/**
 * The venues that stream market data in Phase 2, in registry order. Mirrors
 * MARKET_DATA_VENUE_IDS in engine/app/core/config.py (Phase 6 adds OKX, Bybit, RISEx, Variational).
 */
export const MARKET_DATA_VENUE_IDS: readonly VenueId[] = ["hyperliquid", "lighter", "binance"];

/** Most rows a market table renders at once; a longer list asks the user to narrow the search. */
export const MAX_MARKET_ROWS = 200;

export function maxRowsNote(total: number): string {
  return `Showing ${MAX_MARKET_ROWS} of ${total} markets. Narrow the search to see more.`;
}

/** The ⓘ text next to an `unverified` funding value (DECISIONS D-040, D-059). */
export function unverifiedFundingTip(venue: VenueId): string {
  return `${venueName(venue)}'s funding unit is not confirmed yet, so this value is shown for information only and is never used by a strategy (DECISIONS D-040).`;
}

/** "Perp · USDT", "Perp · USDC" or "Spot". A perp's quote is its settle asset (D-027, D-055). */
export function marketTypeLabel(marketType: MarketType, quote: string): string {
  return marketType === "perp" ? `Perp · ${quote}` : "Spot";
}

/** Key of one market across venues: tickers in the store are kept under it. */
export function tickerKey(venue: VenueId, symbol: string): string {
  return `${venue}|${symbol}`;
}

/**
 * Link to the chart page. URLSearchParams encodes the slash of a spot symbol ("SOL/USDC" becomes
 * "SOL%2FUSDC"), so it survives as one query value.
 */
export function chartPath(venue: VenueId, symbol: string, timeframe?: Timeframe): string {
  const params = new URLSearchParams({ venue, symbol });
  if (timeframe) params.set("tf", timeframe);
  return `/market/chart?${params.toString()}`;
}

/** Does the search text match this market's symbol, base or venue name (ignoring case)? */
export function matchesSearch(market: MarketListing, search: string): boolean {
  const needle = search.trim().toLowerCase();
  if (needle === "") return true;
  return [market.symbol, market.base, market.venue_symbol].some((field) =>
    field.toLowerCase().includes(needle),
  );
}

/** A market listing plus its latest ticker (if any), as one table row. */
export interface MarketRow {
  market: MarketListing;
  ticker: MarketTicker | undefined;
}

/** Join the market list with tickers by venue and symbol. */
export function joinTickers(
  markets: readonly MarketListing[],
  tickers: readonly MarketTicker[] | undefined,
): MarketRow[] {
  const byKey = new Map<string, MarketTicker>();
  for (const t of tickers ?? []) byKey.set(tickerKey(t.venue, t.symbol), t);
  return markets.map((market) => ({
    market,
    ticker: byKey.get(tickerKey(market.venue, market.symbol)),
  }));
}

/**
 * Highest 24h volume first (exact Decimal comparison), markets without a volume last, then by
 * symbol, then by venue, so the order is stable between refreshes.
 */
export function compareByVolume(a: MarketRow, b: MarketRow): number {
  const va = a.ticker?.volume_24h_quote ?? null;
  const vb = b.ticker?.volume_24h_quote ?? null;
  if (va !== null && vb !== null) {
    const byVolume = compareDecimal(vb, va);
    if (byVolume !== 0) return byVolume;
  } else if (va !== null) {
    return -1;
  } else if (vb !== null) {
    return 1;
  }
  return (
    a.market.symbol.localeCompare(b.market.symbol) || a.market.venue.localeCompare(b.market.venue)
  );
}

/** True when the engine reports every market-data venue as switched off. */
export function allVenuesDisabled(venues: readonly VenueMarketsState[]): boolean {
  return venues.length > 0 && venues.every((v) => v.state === "disabled");
}

// ---------------------------------------------------------------------------------------------
// Keeping the market list current (see useMarkets in src/api/queries.ts)
// ---------------------------------------------------------------------------------------------

/**
 * How often to check whether the market list changed while a venue is still loading its markets
 * or failed to (the engine lists only the markets of venues that finished loading).
 */
export const MARKETS_INCOMPLETE_POLL_MS = 5_000;

/** The fields both /api/market/markets and /api/market/status report per venue. */
interface VenueListState {
  id: VenueId;
  state: VenueMarketsStateName;
  market_count: number;
  markets_loaded_at: string | null;
}

/**
 * One string that changes whenever a venue's market list changes: its state, its number of markets
 * or the time the engine (re)loaded it. Built the same way from the market list and from the small
 * status endpoint, so the two can be compared. null when there is nothing to compare.
 */
export function marketsVersion(venues: readonly VenueListState[] | undefined): string | null {
  if (!venues) return null;
  return venues
    .map((v) => `${v.id}:${v.state}:${v.market_count}:${v.markets_loaded_at ?? ""}`)
    .join(",");
}

/** True while some venue is still loading its market list, or failed to load it. */
export function marketsIncomplete(data: MarketsResponse | undefined): boolean {
  return (
    data !== undefined && data.venues.some((v) => v.state === "loading" || v.state === "error")
  );
}

/** The market list's refetchInterval: poll while it is incomplete, otherwise not at all. */
export function marketsPollInterval(data: MarketsResponse | undefined): number | false {
  return marketsIncomplete(data) ? MARKETS_INCOMPLETE_POLL_MS : false;
}

/** Number of markets by type, and how many venues list at least one. */
export interface MarketCounts {
  total: number;
  perp: number;
  spot: number;
  venues: number;
}

export function countMarkets(markets: readonly MarketListing[]): MarketCounts {
  const perp = markets.filter((m) => m.market_type === "perp").length;
  return {
    total: markets.length,
    perp,
    spot: markets.length - perp,
    venues: new Set(markets.map((m) => m.venue)).size,
  };
}

/**
 * "449 perp · 367 spot across 3 venues", like the reference grid list. Lower case on purpose:
 * the page shows it upper case with CSS, and screen readers would spell out "PERP" letter by letter.
 */
export function marketCountsSummary(counts: MarketCounts): string {
  const venues = counts.venues === 1 ? "1 venue" : `${counts.venues} venues`;
  return `${counts.perp} perp · ${counts.spot} spot across ${venues}`;
}

// ---------------------------------------------------------------------------------------------
// Showing prices and sizes at the market's precision (string-only, no float, D-063)
// ---------------------------------------------------------------------------------------------

/**
 * Decimals to show for this market's prices around `ref`: the tick size's decimals, fewer on
 * venues with a significant-figure limit (Hyperliquid). null when the market is unknown.
 */
export function priceDecimals(
  market: MarketListing | undefined,
  ref: DecimalString | null | undefined,
): number | null {
  if (!market || !isPlainDecimal(market.tick_size)) return null;
  const usableRef = typeof ref === "string" && isPlainDecimal(ref) ? ref : null;
  return pricePrecision(market, usableRef);
}

/** Decimals to show for this market's sizes: the lot size's. null when the market is unknown. */
export function sizeDecimals(market: MarketListing | undefined): number | null {
  if (!market || !isPlainDecimal(market.lot_size)) return null;
  return decimalsOf(market.lot_size);
}

/**
 * A price padded to the market's precision so a column lines up ("86.2" -> "86.200" on a 3-decimal
 * market), never rounded. `ref` picks the precision on venues with a significant-figure limit; it
 * defaults to the value itself. Without a market: the value as given.
 */
export function formatMarketPrice(
  value: DecimalString | null | undefined,
  market: MarketListing | undefined,
  ref: DecimalString | null | undefined = value,
): string {
  return formatDecimal(value, priceDecimals(market, ref));
}

/** A size padded to the market's lot decimals ("0.4" -> "0.40" for a 0.01 lot), never rounded. */
export function formatMarketSize(
  value: DecimalString | null | undefined,
  market: MarketListing | undefined,
): string {
  return formatDecimal(value, sizeDecimals(market));
}
