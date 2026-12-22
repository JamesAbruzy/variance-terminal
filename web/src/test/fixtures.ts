// Shared test helpers. Nothing here opens a real network connection: fetch is replaced with a
// vi.fn() router and WebSocket with FakeSocket.

import { QueryClient } from "@tanstack/react-query";
import { vi } from "vitest";
import type {
  CandleData,
  CandlesResponse,
  EngineControlStatus,
  FillOut,
  GridConfig,
  GridOut,
  GridPreviewRequest,
  GridRuntimeDetail,
  GridRuntimeSummary,
  MarketListing,
  MarketStatusResponse,
  MarketTicker,
  MarketsResponse,
  OrderOut,
  PaperAccountOut,
  ReconciliationResponse,
  RungRuntime,
  SystemStatus,
  TickersResponse,
  TradeData,
  VenueId,
  VenueInfo,
  WatchlistResponse,
  WsBook,
  WsGridsRuntime,
  WsHeartbeat,
} from "../api/types";
import { previewGrid } from "../lib/grid";
import type { FeedSocket } from "../ws/feed";

// ---------------------------------------------------------------------------------------------
// fetch
// ---------------------------------------------------------------------------------------------

export function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

export function errorResponse(
  status: number,
  code: string,
  message: string,
  headers: Record<string, string> = {},
) {
  return jsonResponse(status, { error: { code, message } }, headers);
}

export function noContent() {
  return new Response(null, { status: 204 });
}

type RouteHandler = (init: RequestInit | undefined) => Response | Promise<Response>;

/**
 * Replace global fetch with a tiny router keyed by "METHOD /path". A route with a query string
 * ("GET /api/market/candles?venue=...") matches only that exact URL; a route without one also
 * matches the path with any query. Unknown routes get the engine's 404 envelope. Returns the mock
 * so tests can inspect calls.
 */
export function mockFetch(routes: Record<string, RouteHandler>) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url =
      typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
    const method = (init?.method ?? "GET").toUpperCase();
    const path = url.split("?")[0];
    const handler = routes[`${method} ${url}`] ?? routes[`${method} ${path}`];
    if (!handler) return errorResponse(404, "not_found", "Not found.");
    return handler(init);
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

// ---------------------------------------------------------------------------------------------
// Fixtures matching the Phase 1 engine responses
// ---------------------------------------------------------------------------------------------

export const VENUE_IDS = [
  "hyperliquid",
  "lighter",
  "variational",
  "risex",
  "binance",
  "okx",
  "bybit",
] as const;

export const ME = {
  authenticated: true,
  session_expires_at: "2026-10-10T00:00:00.000Z",
  idle_timeout_minutes: 60,
};

export function makeStatus(overrides: Partial<SystemStatus> = {}): SystemStatus {
  return {
    version: "0.1.0",
    app_env: "dev",
    trading_mode: "paper",
    engine: {
      armed: false,
      armed_since: null,
      started_at: "2026-10-09T12:00:00.000Z",
      auto_resume: false,
      grids_running: 0,
      grids_total: 0,
      open_orders: 0,
      parked_exits: 0,
      rate_budget_remaining: null,
      last_loop_at: null,
      last_venue_read_at: null,
      // Phase 4: every start is DISARMED, and this engine holds the trading lease.
      arm_state: "disarmed",
      kill_state: "idle",
      lease_held: true,
    },
    venues: VENUE_IDS.map((id) => ({
      id,
      connected: false,
      latency_ms: null,
      last_heard_at: null,
    })),
    server_time: "2026-10-09T12:00:05.123Z",
    ...overrides,
  };
}

export const VENUE_INFO: VenueInfo[] = [
  ["hyperliquid", "Hyperliquid", "perp_dex", 2, 5, true],
  ["lighter", "Lighter", "perp_dex", 2, 5, true],
  // trading_phase null: no public trading API (engine registry, DECISIONS D-043).
  ["variational", "Variational", "perp_dex", 6, null, false],
  ["risex", "RISEx", "perp_dex", 6, 6, true],
  ["binance", "Binance", "cex", 2, 6, true],
  ["okx", "OKX", "cex", 6, 6, true],
  ["bybit", "Bybit", "cex", 6, 6, true],
].map(([id, name, kind, md, tr, req]) => ({
  id: id as VenueInfo["id"],
  name: name as string,
  kind: kind as VenueInfo["kind"],
  products: ["perp"],
  // Phase 2: the three market-data venues have read-only adapters; the rest are still stubs.
  adapter: md === 2 ? "read_only" : "not_implemented",
  keys_required: req as boolean,
  keys_configured: id === "binance",
  docs: `docs/venues/${id as string}.md`,
  market_data_phase: md as number,
  trading_phase: tr as number | null,
  // Phase 3 (D-078): Lighter's tier and its per-market open-order cap; null elsewhere.
  account_tier: id === "lighter" ? ("standard" as const) : null,
  max_open_orders_per_market: id === "lighter" ? 30 : null,
  // Lighter Standard's maker fee is 0; the other venues publish the account's fee only to keys.
  maker_fee: id === "lighter" ? "0" : null,
  // Phase 4 (§10.14): per market type. Kept equal to the Phase 3 values here, so the editor's
  // fee checks stay as they were; a test that needs paper fees overrides this.
  maker_fee_by_type: id === "lighter" ? { perp: "0", spot: "0" } : { perp: null, spot: null },
}));

export function makeHeartbeat(seq: number, overrides: Partial<WsHeartbeat> = {}): WsHeartbeat {
  return {
    type: "heartbeat",
    seq,
    server_time: "2026-10-09T12:00:05.123Z",
    engine: {
      armed: false,
      trading_mode: "paper",
      last_loop_at: null,
      last_venue_read_at: null,
      arm_state: "disarmed",
      kill_state: "idle",
      lease_held: true,
      open_orders: 0,
      grids_running: 0,
      grids_total: 0,
      parked_exits: 0,
      rate_budget_remaining: null,
      auto_resume: false,
    },
    venues: VENUE_IDS.map((id) => ({
      id,
      connected: false,
      latency_ms: null,
      last_heard_at: null,
    })),
    ...overrides,
  };
}

/** A heartbeat's engine part with some fields changed (the rest as makeHeartbeat sends them). */
export function heartbeatEngine(
  overrides: Partial<WsHeartbeat["engine"]> = {},
): WsHeartbeat["engine"] {
  return { ...makeHeartbeat(0).engine, ...overrides };
}

/** Routes for a signed-in operator with a healthy engine (Phase 1 endpoints plus market data). */
export function signedInRoutes(): Record<string, RouteHandler> {
  return {
    "GET /api/auth/me": () => jsonResponse(200, ME),
    "GET /api/system/status": () => jsonResponse(200, makeStatus()),
    "GET /api/venues": () => jsonResponse(200, VENUE_INFO),
    "POST /api/auth/logout": () => noContent(),
    ...marketRoutes(),
    ...gridRoutes(),
    ...engineRoutes(),
  };
}

// ---------------------------------------------------------------------------------------------
// WebSocket
// ---------------------------------------------------------------------------------------------

/** Stand-in for the browser WebSocket. Tests drive it with open(), receive() and serverClose(). */
export class FakeSocket implements FeedSocket {
  static instances: FakeSocket[] = [];

  readonly url: string;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  readonly sent: string[] = [];
  readonly closeCalls: { code?: number; reason?: string }[] = [];

  constructor(url: string) {
    this.url = url;
    FakeSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(code?: number, reason?: string): void {
    this.closeCalls.push({ code, reason });
  }

  open(): void {
    this.onopen?.(new Event("open"));
  }

  receive(message: unknown): void {
    const data = typeof message === "string" ? message : JSON.stringify(message);
    this.onmessage?.(new MessageEvent("message", { data }));
  }

  serverClose(code: number, reason = ""): void {
    this.onclose?.(new CloseEvent("close", { code, reason }));
  }
}

// ---------------------------------------------------------------------------------------------
// React Query
// ---------------------------------------------------------------------------------------------

/** No retries, so a failing request shows its error immediately. */
export function createTestQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}

// ---------------------------------------------------------------------------------------------
// Phase 2 market data (contract §10.2 shapes). Values are made up but realistic; every number is
// a string, as the engine sends it.
// ---------------------------------------------------------------------------------------------

export const MARKETS_LOADED_AT = "2026-10-10T12:00:01.234Z";
export const MARKET_SERVER_TIME = "2026-10-10T12:38:18.000Z";

/**
 * The engine's known ticker clashes (DISTINCT_ASSETS in engine/app/domain/assets.py): since the
 * owner chose Lighter's PRL (D-075), only Binance's PRL (and both BBs, not in these fixtures) has
 * an asset id of its own.
 */
const DISTINCT_ASSETS = new Set(["binance|PRL", "binance|BB", "lighter|BB"]);

function listing(
  venue: VenueId,
  symbol: string,
  venue_symbol: string,
  quote: string,
  tick_size: string,
  lot_size: string,
  extra: Partial<MarketListing> = {},
): MarketListing {
  const spot = symbol.includes("/");
  const base = spot ? symbol.split("/")[0]! : symbol.split("-")[0]!;
  const clash = DISTINCT_ASSETS.has(`${venue}|${base}`);
  return {
    venue,
    symbol,
    venue_symbol,
    market_type: spot ? "spot" : "perp",
    base,
    quote,
    tick_size,
    lot_size,
    min_size: lot_size,
    min_notional: venue === "binance" ? "5" : "10",
    max_leverage: null,
    maker_fee: null,
    taker_fee: null,
    max_price_sig_figs: venue === "hyperliquid" ? 5 : null,
    asset: clash ? `${base}@${venue}` : base,
    asset_note: clash ? clashNote(venue, base) : null,
    ...extra,
  };
}

const LIGHTER_FEES = { maker_fee: "0", taker_fee: "0" };

/** Markets in the engine's order: venue (registry order), perps before spot, then symbol. */
export const MARKET_LISTINGS: MarketListing[] = [
  listing("hyperliquid", "BTC-PERP", "BTC", "USDC", "0.1", "0.00001", { max_leverage: "40" }),
  listing("hyperliquid", "ETH-PERP", "ETH", "USDC", "0.01", "0.0001", { max_leverage: "25" }),
  listing("hyperliquid", "HYPE-PERP", "HYPE", "USDC", "0.001", "0.01", { max_leverage: "10" }),
  listing("hyperliquid", "LIT-PERP", "LIT", "USDC", "0.0001", "0.1", { max_leverage: "5" }),
  listing("hyperliquid", "SOL-PERP", "SOL", "USDC", "0.001", "0.01", { max_leverage: "20" }),
  listing("hyperliquid", "HYPE/USDC", "@107", "USDC", "0.000001", "0.01"),
  listing("lighter", "BTC-PERP", "BTC", "USDC", "0.1", "0.00001", LIGHTER_FEES),
  listing("lighter", "ETH-PERP", "ETH", "USDC", "0.01", "0.0001", LIGHTER_FEES),
  listing("lighter", "HYPE-PERP", "HYPE", "USDC", "0.0001", "0.01", LIGHTER_FEES),
  listing("lighter", "LIT-PERP", "LIT", "USDC", "0.0001", "0.1", LIGHTER_FEES),
  listing("lighter", "PRL-PERP", "PRL", "USDC", "0.0001", "0.01", LIGHTER_FEES),
  // As in the Phase 3 contract's worked example (§7.12): min size 0.050, max leverage 50.
  listing("lighter", "SOL-PERP", "SOL", "USDC", "0.001", "0.001", {
    ...LIGHTER_FEES,
    min_size: "0.050",
    max_leverage: "50",
  }),
  listing("lighter", "LIT/USDC", "LIT/USDC", "USDC", "0.0001", "0.01", LIGHTER_FEES),
  listing("binance", "BTC-PERP", "BTCUSDT", "USDT", "0.10", "0.001"),
  listing("binance", "BTC-USDC-PERP", "BTCUSDC", "USDC", "0.10", "0.001"),
  listing("binance", "ETH-PERP", "ETHUSDT", "USDT", "0.01", "0.001"),
  listing("binance", "ETH-USDC-PERP", "ETHUSDC", "USDC", "0.01", "0.001"),
  listing("binance", "HYPE-PERP", "HYPEUSDT", "USDT", "0.0010", "0.01"),
  listing("binance", "LIT-PERP", "LITUSDT", "USDT", "0.0001", "1"),
  listing("binance", "PRL-PERP", "PRLUSDT", "USDT", "0.0001", "1"),
  listing("binance", "SOL-PERP", "SOLUSDT", "USDT", "0.0100", "0.01"),
  listing("binance", "SOL-USDC-PERP", "SOLUSDC", "USDC", "0.0100", "0.01"),
  listing("binance", "SOL/USDC", "SOLUSDC", "USDC", "0.01", "0.001"),
  listing("binance", "SOL/USDT", "SOLUSDT", "USDT", "0.01", "0.001"),
];

export function findListing(venue: VenueId, symbol: string): MarketListing {
  const market = MARKET_LISTINGS.find((m) => m.venue === venue && m.symbol === symbol);
  if (!market) throw new Error(`no fixture market ${symbol} on ${venue}`);
  return market;
}

export function makeMarkets(overrides: Partial<MarketsResponse> = {}): MarketsResponse {
  const count = (venue: VenueId) => MARKET_LISTINGS.filter((m) => m.venue === venue).length;
  return {
    venues: (["hyperliquid", "lighter", "binance"] as const).map((id) => ({
      id,
      state: "ready" as const,
      market_count: count(id),
      markets_loaded_at: MARKETS_LOADED_AT,
      error: null,
    })),
    markets: MARKET_LISTINGS,
    ...overrides,
  };
}

const WATCHLIST_BASES = ["BTC", "ETH", "SOL", "HYPE", "LIT", "PRL"];

/** The engine's note on a known ticker clash (engine hub, DISTINCT_ASSETS in domain/assets.py). */
export function clashNote(venue: VenueId, base: string): string {
  const name = { hyperliquid: "Hyperliquid", lighter: "Lighter", binance: "Binance" }[
    venue as "hyperliquid" | "lighter" | "binance"
  ];
  return `${name}'s ${base} is a different coin from ${base} on other venues (a known ticker clash): never compared.`;
}

/**
 * The engine's watchlist order: for each base, for each venue in registry order, BASE-PERP and
 * then BASE-USDC-PERP where the venue lists them. Since Phase 3 (D-075) a market joins only when
 * its asset id is its base, so Binance's PRL (a different coin, "PRL@binance") is left out and
 * Lighter's PRL is the plain asset "PRL": 19 entries here (Hyperliquid has no PRL).
 */
export const WATCHLIST: WatchlistResponse = {
  bases: WATCHLIST_BASES,
  entries: WATCHLIST_BASES.flatMap((base) =>
    (["hyperliquid", "lighter", "binance"] as const).flatMap((venue) =>
      [`${base}-PERP`, `${base}-USDC-PERP`]
        .map((symbol) => MARKET_LISTINGS.find((m) => m.venue === venue && m.symbol === symbol))
        .filter((m): m is MarketListing => m !== undefined && m.asset === m.base)
        .map((m) => ({
          venue: m.venue,
          symbol: m.symbol,
          base: m.base,
          quote: m.quote,
          market_type: "perp" as const,
          asset: m.asset,
          asset_note: m.asset_note,
        })),
    ),
  ),
};

/**
 * A ticker for a fixture market. Hyperliquid and Lighter funding is unconfirmed (display-only,
 * D-059); Binance funding is confirmed, with an 8 h interval. Spot has no funding.
 */
export function makeMarketTicker(
  venue: VenueId,
  symbol: string,
  overrides: Partial<MarketTicker> = {},
): MarketTicker {
  const market = findListing(venue, symbol);
  const perp = market.market_type === "perp";
  const funding: MarketTicker["funding"] = !perp
    ? null
    : venue === "binance"
      ? {
          rate: "0.0001",
          interval_hours: 8,
          rate_1h: "0.0000125",
          next_funding_time: "2026-10-10T16:00:00.000Z",
          unit_confirmed: true,
        }
      : {
          rate: "0.0000125",
          interval_hours: 1,
          rate_1h: "0.0000125",
          next_funding_time: "2026-10-10T13:00:00.000Z",
          unit_confirmed: false,
        };
  return {
    venue,
    symbol,
    market_type: market.market_type,
    bid: "109.67",
    ask: "109.68",
    mid: "109.675",
    spread_bps: "0.91",
    last: null,
    mark: perp ? "109.67" : null,
    volume_24h_quote: "1000000",
    funding,
    price_source: "book",
    ts: "2026-10-10T12:38:17.897Z",
    updated_at: "2026-10-10T12:38:17.910Z",
    ...overrides,
  };
}

/** Distinct 24h volumes, so "highest volume first" has one right answer; the rest have none. */
export const FIXTURE_VOLUMES: Record<string, string> = {
  "binance|BTC-PERP": "9000000000.5",
  "binance|ETH-PERP": "8000000000",
  "hyperliquid|BTC-PERP": "2500000000",
  "binance|SOL-PERP": "1200000000",
  "hyperliquid|SOL-PERP": "112193451.5923001319",
  "lighter|SOL-PERP": "88000000",
  "binance|SOL-USDC-PERP": "45000000",
  "hyperliquid|HYPE/USDC": "30000000",
  "lighter|PRL-PERP": "1500000",
};

export function makeTickersResponse(): TickersResponse {
  return {
    tickers: MARKET_LISTINGS.map((m) =>
      makeMarketTicker(m.venue, m.symbol, {
        volume_24h_quote: FIXTURE_VOLUMES[`${m.venue}|${m.symbol}`] ?? null,
      }),
    ),
    server_time: MARKET_SERVER_TIME,
  };
}

export function makeCandle(open_time: string, overrides: Partial<CandleData> = {}): CandleData {
  return {
    open_time,
    open: "109.633",
    high: "109.663",
    low: "109.631",
    close: "109.662",
    volume: "88.128",
    closed: true,
    ...overrides,
  };
}

/** Three 15m bars of Binance SOL-USDC-PERP, the last one still forming. */
export function makeCandlesResponse(overrides: Partial<CandlesResponse> = {}): CandlesResponse {
  return {
    venue: "binance",
    symbol: "SOL-USDC-PERP",
    timeframe: "15m",
    server_time: MARKET_SERVER_TIME,
    candles: [
      makeCandle("2026-10-10T12:00:00.000Z", { open: "109.10", close: "109.40" }),
      makeCandle("2026-10-10T12:15:00.000Z", { open: "109.40", high: "109.90", close: "109.80" }),
      makeCandle("2026-10-10T12:30:00.000Z", {
        open: "109.80",
        high: "109.95",
        low: "109.55",
        close: "109.66",
        volume: "1234.56",
        closed: false,
      }),
    ],
    ...overrides,
  };
}

export function makeBook(overrides: Partial<WsBook> = {}): WsBook {
  return {
    type: "book",
    venue: "binance",
    symbol: "SOL-USDC-PERP",
    seq: 11782248047909,
    ts: "2026-10-10T12:00:00.123Z",
    received_at: "2026-10-10T12:00:00.140Z",
    bids: [
      ["109.65", "12.40"],
      ["109.64", "3.02"],
    ],
    asks: [
      ["109.66", "8.10"],
      ["109.67", "1.50"],
    ],
    ...overrides,
  };
}

export function makeTrade(overrides: Partial<TradeData> = {}): TradeData {
  return {
    trade_id: "34045227915",
    price: "109.66",
    size: "40.00",
    side: "buy",
    ts: "2026-10-10T12:00:01.119Z",
    ...overrides,
  };
}

/**
 * Market-data health: Hyperliquid ready with one healthy link, Lighter still loading, Binance
 * ready with its spot link down (so 2 of 3 links up).
 */
export function makeMarketStatus(
  overrides: Partial<MarketStatusResponse> = {},
): MarketStatusResponse {
  const link = (
    name: string,
    connected: boolean,
    latency_ms: number | null,
    reconnects: number,
  ) => ({
    name,
    connected,
    last_heard_at: connected ? "2026-10-10T12:38:17.950Z" : null,
    latency_ms,
    reconnects,
    last_error: connected ? null : "connection reset",
  });
  return {
    enabled: true,
    server_time: MARKET_SERVER_TIME,
    venues: [
      {
        id: "hyperliquid",
        state: "ready",
        connected: true,
        links: [link("ws", true, 38, 2)],
        market_count: 6,
        markets_loaded_at: MARKETS_LOADED_AT,
        tickers_updated_at: "2026-10-10T12:38:10.000Z",
        subscriptions: { book: 5, trades: 0, candles: 0 },
        books: [{ symbol: "BTC-PERP", resyncs: 0, last_update_at: "2026-10-10T12:38:17.000Z" }],
        rest_budget: { limit: 600, remaining: 560, window_seconds: 60, unit: "weight" },
        parse_errors: 0,
        last_error: null,
      },
      {
        id: "lighter",
        state: "loading",
        connected: false,
        links: [],
        market_count: 0,
        markets_loaded_at: null,
        tickers_updated_at: null,
        subscriptions: { book: 0, trades: 0, candles: 0 },
        books: [],
        rest_budget: null,
        parse_errors: 0,
        last_error: null,
      },
      {
        id: "binance",
        state: "ready",
        connected: false,
        links: [
          link("futures-public", true, 41, 0),
          link("futures-market", true, 44, 1),
          link("spot", false, null, 3),
        ],
        market_count: 11,
        markets_loaded_at: "2026-10-10T12:35:00.000Z",
        tickers_updated_at: "2026-10-10T12:38:00.000Z",
        subscriptions: { book: 9, trades: 0, candles: 1 },
        books: [
          { symbol: "SOL-USDC-PERP", resyncs: 1, last_update_at: "2026-10-10T12:38:15.000Z" },
          { symbol: "BTC-PERP", resyncs: 0, last_update_at: null },
        ],
        rest_budget: { limit: 1200, remaining: 1135, window_seconds: 60, unit: "weight" },
        parse_errors: 2,
        last_error: "spot link: connection reset",
      },
    ],
    ...overrides,
  };
}

/**
 * A venue that is still loading its markets, then finishes: `markets()`, `status()` and
 * `watchlist()` answer like the engine does in the current phase, and `finish()` moves the venue
 * to ready (with a new load time). The engine lists only the markets of ready venues.
 */
export function loadingVenueEngine(venue: VenueId) {
  let ready = false;
  const READY_AT = "2026-10-10T12:39:00.000Z";
  const markets = (): MarketsResponse => {
    const data = makeMarkets();
    data.venues = data.venues.map((v) =>
      v.id !== venue
        ? v
        : ready
          ? { ...v, markets_loaded_at: READY_AT }
          : { ...v, state: "loading" as const, market_count: 0, markets_loaded_at: null },
    );
    if (!ready) data.markets = data.markets.filter((m) => m.venue !== venue);
    return data;
  };
  const status = (): MarketStatusResponse => {
    const base = makeMarketStatus();
    const template = base.venues[0]!;
    return {
      ...base,
      venues: markets().venues.map((v) => ({
        ...template,
        id: v.id,
        state: v.state,
        market_count: v.market_count,
        markets_loaded_at: v.markets_loaded_at,
      })),
    };
  };
  const watchlist = (): WatchlistResponse => ({
    ...WATCHLIST,
    entries: WATCHLIST.entries.filter((e) => ready || e.venue !== venue),
  });
  return {
    finish: () => {
      ready = true;
    },
    routes: (): Record<string, RouteHandler> => ({
      "GET /api/market/markets": () => jsonResponse(200, markets()),
      "GET /api/market/status": () => jsonResponse(200, status()),
      "GET /api/market/watchlist": () => jsonResponse(200, watchlist()),
    }),
  };
}

/** How many times the fetch mock was called for exactly this path (query string ignored). */
export function callsTo(fetchMock: ReturnType<typeof mockFetch>, path: string): number {
  return fetchMock.mock.calls.filter(([input]) => String(input).split("?")[0] === path).length;
}

/** Market-data routes answering with the fixtures above. */
export function marketRoutes(): Record<string, RouteHandler> {
  return {
    "GET /api/market/markets": () => jsonResponse(200, makeMarkets()),
    "GET /api/market/watchlist": () => jsonResponse(200, WATCHLIST),
    "GET /api/market/tickers": () => jsonResponse(200, makeTickersResponse()),
    "GET /api/market/candles": () => jsonResponse(200, makeCandlesResponse()),
    "GET /api/market/status": () => jsonResponse(200, makeMarketStatus()),
  };
}

// ---------------------------------------------------------------------------------------------
// Phase 3 grids (contract §6, §9.5). The engine stores every decimal as a string.
// ---------------------------------------------------------------------------------------------

/** The Phase 3 contract's worked example (§6.1 / §7.12): 12 rungs, $500, Lighter SOL-PERP. */
export const SOL_GRID_CONFIG: GridConfig = {
  schema_version: 1,
  venue: "lighter",
  account: "main",
  symbol: "SOL-PERP",
  market_type: "perp",
  leverage: 1,
  grid_type: "static",
  range: { min_price: "104.15", max_price: "117.776" },
  bins: null,
  dynamic: null,
  ladder: { rungs: 12, spacing: "auto", spacing_bps: null, placement: 0 },
  take_profit_bps: "10",
  total_usd: "500",
  capital: { shape: "spot", weighting: 0, concentration: 0 },
  signals: {
    when_not_bullish: "pause_buys",
    timeframe: "1h",
    agreement: "majority",
    follow_regime: false,
    indicators: [],
  },
  adaptation: {
    enabled: false,
    spacing_from_volatility: 0,
    spacing_from_regime: 0,
    capital_from_regime: 0,
    weighting_from_momentum: 0,
    take_profit_from_regime: 0,
  },
  risk: {
    stop_loss_bps: null,
    max_position_usd: null,
    max_open_orders: 8,
    activation_band_bps: "500",
    post_only_cushion_bps: "1",
    park_far_exits_bps: null,
  },
};

/** The worked example's order book (§7.12): mid 110.2995, inside the SOL grid's range. */
export function makeSolBook(overrides: Partial<WsBook> = {}): WsBook {
  return makeBook({
    venue: "lighter",
    symbol: "SOL-PERP",
    bids: [
      ["110.299", "5.200"],
      ["110.298", "3.100"],
      ["110.297", "40.000"],
    ],
    asks: [
      ["110.300", "4.000"],
      ["110.301", "8.000"],
    ],
    ...overrides,
  });
}

/** A dynamic (trailing) grid on Hyperliquid BTC-PERP, leverage 5. */
export const BTC_DYNAMIC_CONFIG: GridConfig = {
  ...SOL_GRID_CONFIG,
  venue: "hyperliquid",
  symbol: "BTC-PERP",
  leverage: 5,
  grid_type: "dynamic",
  range: { min_price: "60581", max_price: "82342" },
  dynamic: {
    mode: "trailing",
    trailing_trigger_bps: "50",
    exit_grace_seconds: 300,
    schedule_minutes: 240,
    schedule_min_move_bps: "100",
    cooldown_seconds: 600,
    max_rebalances_per_day: 12,
  },
  ladder: { rungs: 66, spacing: "auto", spacing_bps: null, placement: 0 },
  total_usd: "2000",
  signals: {
    ...SOL_GRID_CONFIG.signals,
    indicators: [{ kind: "ema", timeframe: null, fast: 21, slow: 50 }],
  },
  risk: { ...SOL_GRID_CONFIG.risk, max_open_orders: 10 },
};

/** A bin grid on Lighter's LIT/USDC spot market: anchor 3.9782, 50 bps bins 0 … 9 (10 bins). */
export const LIT_BIN_CONFIG: GridConfig = {
  ...SOL_GRID_CONFIG,
  symbol: "LIT/USDC",
  market_type: "spot",
  grid_type: "bin",
  range: null,
  bins: { anchor_price: "3.9782", bin_step_bps: 50, lo: 0, hi: 9 },
  ladder: { rungs: null, spacing: "auto", spacing_bps: null, placement: 0 },
  take_profit_bps: "35",
  total_usd: "290",
  risk: { ...SOL_GRID_CONFIG.risk, max_open_orders: null },
};

export function makeGridOut(
  id: number,
  config: GridConfig,
  overrides: Partial<GridOut> = {},
): GridOut {
  return {
    id,
    revision: 1,
    status: "stopped",
    enabled: false,
    created_at: "2026-10-11T09:00:00.000Z",
    updated_at: "2026-10-11T09:00:00.000Z",
    config,
    runtime: makeRuntime(),
    ...overrides,
  };
}

/** Three saved grids, one of each type, as GET /api/grids answers them (by id). */
export const SAVED_GRIDS: GridOut[] = [
  makeGridOut(1, SOL_GRID_CONFIG),
  makeGridOut(2, BTC_DYNAMIC_CONFIG, { revision: 3 }),
  makeGridOut(3, LIT_BIN_CONFIG),
];

/**
 * The engine's answer to POST /api/grids/preview for a request that carries its own book and
 * ticker: the grid maths on the same inputs (the engine's Python maths and the browser's agree to
 * the last digit, which the golden vectors prove). Lighter's order cap is the Standard tier's 30.
 */
export function enginePreviewResponse(body: GridPreviewRequest) {
  const meta = findListing(body.config.venue, body.config.symbol);
  const info = VENUE_INFO.find((v) => v.id === body.config.venue);
  return {
    source: body.market === null ? "live" : "request",
    result: previewGrid(body.config, {
      meta,
      book: body.market?.book ?? null,
      ticker: body.market?.ticker ?? null,
      venue_order_cap: info?.max_open_orders_per_market ?? null,
      // The engine checks a grid against the fee of its own market type (§10.14).
      maker_fee: info?.maker_fee_by_type[body.config.market_type] ?? null,
    }),
  };
}

/** Grid CRUD routes over an in-memory list (a copy of `grids`), like the engine answers them. */
export function gridRoutes(grids: readonly GridOut[] = SAVED_GRIDS): Record<string, RouteHandler> {
  const list = [...grids];
  const routes: Record<string, RouteHandler> = {
    "GET /api/grids": () => jsonResponse(200, { grids: list }),
    "POST /api/grids": (init) => {
      const { config } = JSON.parse(String(init?.body)) as { config: GridConfig };
      const created = makeGridOut(Math.max(0, ...list.map((g) => g.id)) + 1, config);
      list.push(created);
      return jsonResponse(201, created);
    },
    "POST /api/grids/preview": (init) =>
      jsonResponse(
        200,
        enginePreviewResponse(JSON.parse(String(init?.body)) as GridPreviewRequest),
      ),
  };
  for (const grid of grids) {
    const path = `/api/grids/${grid.id}`;
    routes[`GET ${path}`] = () => {
      const current = list.find((g) => g.id === grid.id);
      return current
        ? jsonResponse(200, current)
        : errorResponse(404, "grid_not_found", `Grid ${grid.id} does not exist.`);
    };
    routes[`PUT ${path}`] = (init) => {
      const body = JSON.parse(String(init?.body)) as { revision: number; config: GridConfig };
      const i = list.findIndex((g) => g.id === grid.id);
      const current = list[i]!;
      if (body.revision !== current.revision) {
        return errorResponse(
          409,
          "grid_conflict",
          `Grid ${grid.id} was changed in another tab or window (it is now at revision ${current.revision}). Reload it before saving.`,
        );
      }
      const updated = { ...current, revision: current.revision + 1, config: body.config };
      list[i] = updated;
      return jsonResponse(200, updated);
    };
    routes[`DELETE ${path}`] = () => {
      const i = list.findIndex((g) => g.id === grid.id);
      if (i < 0) return errorResponse(404, "grid_not_found", `Grid ${grid.id} does not exist.`);
      list.splice(i, 1);
      return noContent();
    };
    // Phase 4: switching on and off, as a DISARMED engine answers them.
    const setEnabled = (enabled: boolean) => {
      const i = list.findIndex((g) => g.id === grid.id);
      const current = list[i]!;
      const status = enabled ? ("disarmed" as const) : ("stopped" as const);
      const updated: GridOut = {
        ...current,
        enabled,
        status,
        runtime: { ...current.runtime, status, mode: enabled ? "observe" : "stopped" },
      };
      list[i] = updated;
      return jsonResponse(200, updated);
    };
    routes[`POST ${path}/enable`] = () => setEnabled(true);
    routes[`POST ${path}/disable`] = () => setEnabled(false);
    routes[`POST ${path}/cancel`] = () => setEnabled(false);
    routes[`GET ${path}/runtime`] = () => {
      const current = list.find((g) => g.id === grid.id)!;
      return jsonResponse(
        200,
        makeRuntimeDetail(current.id, undefined, { ...current.runtime }, current.config),
      );
    };
  }
  return routes;
}

// ---------------------------------------------------------------------------------------------
// Phase 4: the paper engine (contract Part 5 §11). Values follow the contract's examples: a
// running Lighter SOL-PERP grid with 4 bids and 1 take-profit resting, 14 cycles, $3.21 realised.
// ---------------------------------------------------------------------------------------------

export const P4_TIME = "2026-10-11T12:01:02.000Z";

/** A grid's live figures; the defaults are a grid that never ran (zeros and nulls). */
export function makeRuntime(overrides: Partial<GridRuntimeSummary> = {}): GridRuntimeSummary {
  return {
    status: "stopped",
    status_reason: null,
    mode: "stopped",
    open_orders: 0,
    rest_cap: null,
    bids_live: 0,
    exits_live: 0,
    parked_exits: 0,
    settling_rungs: 0,
    inventory_size: "0",
    inventory_cost_usd: "0",
    inventory_value_usd: null,
    avg_entry: null,
    realised_pnl_usd: "0",
    unrealised_pnl_usd: null,
    open_lot_fees_usd: "0",
    fees_usd: "0",
    funding_usd: "0",
    funding_estimate_usd: "0",
    funding_simulated: false,
    cycles: 0,
    volume_usd: "0",
    rebalance_count: 0,
    ladder_epoch: 0,
    range_min: null,
    range_max: null,
    dust_size: "0",
    stop_price: null,
    stop_state: "none",
    ref_price: null,
    updated_at: null,
    ...overrides,
  };
}

/** The contract's example of a running grid's summary (§11.3). */
export function makeRunningRuntime(overrides: Partial<GridRuntimeSummary> = {}) {
  return makeRuntime({
    status: "running",
    mode: "active",
    open_orders: 5,
    rest_cap: 8,
    bids_live: 4,
    exits_live: 1,
    inventory_size: "0.395",
    inventory_cost_usd: "41.6014",
    inventory_value_usd: "41.7034",
    avg_entry: "105.320",
    realised_pnl_usd: "3.21",
    unrealised_pnl_usd: "0.102",
    funding_estimate_usd: "-0.0124",
    cycles: 14,
    volume_usd: "1210.55",
    range_min: "104.15",
    range_max: "117.776",
    ref_price: "110.2995",
    updated_at: P4_TIME,
    ...overrides,
  });
}

let orderCounter = 0;

/** One order record as GET /api/orders answers it (a resting Lighter SOL-PERP bid by default). */
export function makeOrder(overrides: Partial<OrderOut> = {}): OrderOut {
  orderCounter += 1;
  return {
    venue: "lighter",
    account: "main",
    mode: "paper",
    symbol: "SOL-PERP",
    client_id: String(16 + orderCounter),
    venue_order_id: `paper-lighter-${16 + orderCounter}`,
    side: "buy",
    price: "105.320",
    size: "0.395",
    filled_size: "0",
    avg_fill_price: null,
    state: "resting",
    time_in_force: "post_only",
    post_only: true,
    reduce_only: false,
    reject_reason: null,
    grid_id: 1,
    purpose: "bid",
    ladder_epoch: 0,
    rung_index: 1,
    created_at: "2026-10-11T12:00:30.000Z",
    updated_at: "2026-10-11T12:00:30.500Z",
    closed_at: null,
    unknown_outcome: false,
    cancel_requested: false,
    cancel_reason: null,
    ...overrides,
  };
}

/** One fill as GET /api/fills answers it (a maker buy on Lighter by default). */
export function makeFill(overrides: Partial<FillOut> = {}): FillOut {
  return {
    venue: "lighter",
    account: "main",
    mode: "paper",
    symbol: "SOL-PERP",
    fill_id: "paperfill-lighter-9",
    client_id: "17",
    side: "buy",
    price: "105.320",
    size: "0.395",
    fee: "0",
    fee_asset: "USDC",
    liquidity: "maker",
    grid_id: 1,
    purpose: "bid",
    rung_index: 1,
    ts: "2026-10-11T12:00:45.000Z",
    ...overrides,
  };
}

/**
 * A running grid's rung detail: the config's ladder (from the grid maths, no book), each rung in
 * the phase `phases` gives it (idle otherwise). Bidding rungs carry a live bid, exiting rungs a
 * live take-profit; rungs that hold inventory hold their size.
 */
export function makeRuntimeDetail(
  id = 1,
  phases: Partial<Record<number, RungRuntime["phase"]>> = {
    0: "bidding",
    1: "bidding",
    2: "bidding",
    3: "bidding",
    4: "exiting",
  },
  summary: Partial<GridRuntimeSummary> = {},
  config: GridConfig = SOL_GRID_CONFIG,
): GridRuntimeDetail {
  const preview = previewGrid(config, {
    meta: findListing(config.venue, config.symbol),
    book: null,
    ticker: null,
    venue_order_cap: null,
    maker_fee: null,
  });
  const holds = new Set(["holding", "exiting", "parked", "dust", "settling"]);
  const rungs: RungRuntime[] = preview.rungs.map((r) => {
    const phase = phases[r.index] ?? "idle";
    return {
      ladder_epoch: 0,
      index: r.index,
      price: r.price,
      tp_price: r.tp_price,
      size: r.size,
      notional_usd: r.notional_usd,
      phase,
      in_plan: phase === "bidding",
      held: holds.has(phase) ? r.size : "0",
      parked: phase === "parked",
      carry_over: false,
      retry_after: null,
      bid:
        phase === "bidding"
          ? makeOrder({ grid_id: id, price: r.price, size: r.size, rung_index: r.index })
          : null,
      exit:
        phase === "exiting"
          ? makeOrder({
              grid_id: id,
              side: "sell",
              purpose: "take_profit",
              price: r.tp_price,
              size: r.size,
              rung_index: r.index,
              reduce_only: true,
            })
          : null,
    };
  });
  return {
    grid_id: id,
    summary: makeRunningRuntime(summary),
    rungs,
    carry_over: [],
    orders: rungs.flatMap((r) => [r.bid, r.exit].filter((o): o is OrderOut => o !== null)),
    fills: [makeFill({ grid_id: id })],
  };
}

/** GET /api/engine for a freshly started, DISARMED paper engine holding the lease (§11.1). */
export function makeEngineControl(
  overrides: Partial<EngineControlStatus> = {},
): EngineControlStatus {
  return {
    trading_mode: "paper",
    arm_state: "disarmed",
    armed_since: null,
    disarm_reason: "Engine started (every start is DISARMED).",
    lease: { held: true, kind: "sqlite_file", message: null },
    kill: {
      state: "idle",
      started_at: null,
      finished_at: null,
      accounts: [],
    },
    disarm: { cancelling: 0 },
    boot: {
      reconciled: true,
      ok: true,
      reconciled_at: "2026-10-11T12:00:03.120Z",
      orders_from_previous_run: 0,
      resumed: null,
    },
    auto_rearm: {
      enabled: false,
      this_start: {
        result: "off",
        decided_at: "2026-10-11T12:00:05.000Z",
        reasons: ["Re-arm after a restart is off."],
        checks: [{ name: "setting", ok: false, detail: "Re-arm after a restart is off." }],
      },
    },
    park_far_exits_bps: "0",
    discord: {
      configured: false,
      source: null,
      hint: null,
      failing: false,
      last_test: null,
    },
    paper: {
      latency_ms: 50,
      latency_below_default: false,
      fees: [
        {
          venue: "hyperliquid",
          market_type: "perp",
          maker_bps: "1.5",
          taker_bps: "4.5",
          overridden: false,
          below_default: false,
        },
        {
          venue: "lighter",
          market_type: "perp",
          maker_bps: "0",
          taker_bps: "0",
          overridden: false,
          below_default: false,
        },
        {
          venue: "binance",
          market_type: "spot",
          maker_bps: "10",
          taker_bps: "10",
          overridden: false,
          below_default: false,
        },
      ],
      halted: [],
    },
    rate_budgets: [
      {
        venue: "lighter",
        account: "main",
        waiting: 0,
        oldest_wait_s: null,
        windows: [
          {
            name: "requests",
            window_seconds: 60,
            limit: 30,
            venue_limit: 60,
            used: 4,
            used_by: { orders: 2, cancels: 1, reads: 1 },
            remaining: 26,
          },
          {
            name: "single_cancels",
            window_seconds: 60,
            limit: 40,
            venue_limit: 40,
            used: 1,
            used_by: { orders: 0, cancels: 1, reads: 0 },
            remaining: 39,
          },
        ],
      },
    ],
    open_orders: 0,
    grids_running: 0,
    grids_total: 0,
    parked_exits: 0,
    arm_report: null,
    server_time: P4_TIME,
    ...overrides,
  };
}

/** One paper account as GET /api/positions answers it (the contract's Lighter example). */
export function makePaperAccount(overrides: Partial<PaperAccountOut> = {}): PaperAccountOut {
  return {
    venue: "lighter",
    account: "main",
    mode: "paper",
    starting_balance: "10000",
    reset_at: "2026-10-11T09:00:00.000Z",
    halted: null,
    balances: [
      { asset: "USDC", total: "10003.21", available: "9550.00", locked: "453.21" },
      { asset: "USDT", total: "10000", available: "10000", locked: "0" },
    ],
    positions: [
      {
        symbol: "SOL-PERP",
        market_type: "perp",
        size: "0.395",
        entry_price: "105.32",
        mark_price: "105.40",
        unrealised_pnl: "0.0316",
        realised_pnl: "3.21",
        funding_pnl: "0",
        funding_estimate_usd: "-0.0124",
        funding_simulated: false,
        funding_note:
          "Lighter funding is not simulated in paper: its unit is not confirmed yet (DECISIONS D-059). The estimate shown uses the displayed rate and is not in your balance.",
        grid_ids: [1],
      },
    ],
    equity_usd: "10003.24",
    equity_note: "Equity excludes estimated funding (-$0.01, unverified).",
    realised_pnl_usd: "3.21",
    unrealised_pnl_usd: "0.03",
    funding_pnl_usd: "0",
    funding_estimate_usd: "-0.0124",
    fees_usd: "0",
    rate_budget: { limit: 60, remaining: 58, window_seconds: 60 },
    ...overrides,
  };
}

/** GET /api/reconciliation: two runs, one open error mismatch and one resolved warning. */
export function makeReconciliation(
  overrides: Partial<ReconciliationResponse> = {},
): ReconciliationResponse {
  return {
    runs: [
      {
        id: 12,
        venue: "lighter",
        account: "main",
        trigger: "interval",
        started_at: "2026-10-11T12:01:00.000Z",
        finished_at: "2026-10-11T12:01:00.400Z",
        ok: true,
        mismatch_count: 1,
        error: null,
      },
      {
        id: 11,
        venue: "lighter",
        account: "main",
        trigger: "boot",
        started_at: "2026-10-11T12:00:03.000Z",
        finished_at: "2026-10-11T12:00:03.120Z",
        ok: false,
        mismatch_count: 0,
        error: "Lighter did not answer in time.",
      },
    ],
    mismatches: [
      {
        id: 7,
        run_id: 10,
        venue: "lighter",
        account: "main",
        kind: "foreign_order",
        severity: "warning",
        symbol: "SOL-PERP",
        client_id: null,
        grid_ids: [],
        message: "An order this engine did not place rests on SOL-PERP.",
        created_at: "2026-10-11T11:59:00.000Z",
        resolved_at: "2026-10-11T12:00:30.000Z",
      },
      {
        id: 8,
        run_id: 12,
        venue: "lighter",
        account: "main",
        kind: "position_mismatch",
        severity: "error",
        symbol: "SOL-PERP",
        client_id: null,
        grid_ids: [1],
        message: "Lighter holds 0.790 SOL-PERP; the grids expect 0.395.",
        created_at: "2026-10-11T12:01:00.400Z",
        resolved_at: null,
      },
    ],
    server_time: P4_TIME,
    ...overrides,
  };
}

/** A `grids_runtime` push message for the given grids (id, enabled, status, runtime). */
export function makeGridsRuntimeMessage(
  grids: { id: number; enabled: boolean; runtime: GridRuntimeSummary }[],
): WsGridsRuntime {
  return {
    type: "grids_runtime",
    server_time: P4_TIME,
    grids: grids.map((g) => ({ ...g, status: g.runtime.status })),
  };
}

/** The Phase 4 read routes, answered from the fixtures above (each can be overridden). */
export function engineRoutes(
  control: EngineControlStatus = makeEngineControl(),
): Record<string, RouteHandler> {
  return {
    "GET /api/engine": () => jsonResponse(200, control),
    "GET /api/orders": () => jsonResponse(200, { orders: [], server_time: P4_TIME }),
    "GET /api/fills": () => jsonResponse(200, { fills: [], server_time: P4_TIME }),
    "GET /api/positions": () =>
      jsonResponse(200, { accounts: [makePaperAccount()], server_time: P4_TIME }),
    "GET /api/reconciliation": () => jsonResponse(200, makeReconciliation()),
  };
}

/** The JSON body a fetch mock call sent, parsed. */
export function sentJson(call: unknown[] | undefined): unknown {
  const init = call?.[1] as RequestInit | undefined;
  return init?.body === undefined ? undefined : JSON.parse(String(init.body));
}

/** Every call of the fetch mock to "METHOD /path" (query string ignored). */
export function callsOf(
  fetchMock: ReturnType<typeof mockFetch>,
  method: string,
  path: string,
): unknown[][] {
  return fetchMock.mock.calls.filter(
    ([input, init]) =>
      String(input).split("?")[0] === path &&
      ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() === method,
  );
}
