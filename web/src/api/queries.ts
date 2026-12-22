// React Query hooks for every engine endpoint. Components call these instead of fetch directly,
// so caching, polling and retries are decided in one place.

import {
  QueryClient,
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { marketsIncomplete, marketsPollInterval, marketsVersion } from "../lib/markets";
import { DRAFT_KEY_PREFIX } from "../hooks/useGridDraft";
import { sessionRemove } from "../lib/storage";
import { ApiError, apiFetch } from "./client";
import type {
  CandlesResponse,
  DiscordTestResponse,
  EngineControlStatus,
  EngineSettingsUpdate,
  FillsResponse,
  GridConfig,
  GridEnableOut,
  GridListResponse,
  GridOut,
  GridPreviewRequest,
  GridPreviewResponse,
  GridRuntimeDetail,
  MarketStatusResponse,
  MarketsResponse,
  Me,
  OrdersResponse,
  PaperResetResponse,
  PositionsResponse,
  ReconciliationResponse,
  SystemStatus,
  TickersResponse,
  Timeframe,
  VenueId,
  VenueInfo,
  WatchlistResponse,
} from "./types";

export const queryKeys = {
  me: ["auth", "me"] as const,
  // Its own key, not `me`: App's UnauthorizedBridge reads the `me` cache to decide whether a
  // session existed, and the login page's check must not change that answer.
  signedInCheck: ["auth", "signed-in-check"] as const,
  systemStatus: ["system", "status"] as const,
  venues: ["venues"] as const,
  // Phase 2 market data: everything under ["market", ...].
  markets: ["market", "markets"] as const,
  // A prefix: useWatchlist appends the market list's version (see there).
  watchlist: ["market", "watchlist"] as const,
  tickers: ["market", "tickers"] as const,
  candles: (venue: VenueId, symbol: string, timeframe: Timeframe) =>
    ["market", "candles", venue, symbol, timeframe] as const,
  marketStatus: ["market", "status"] as const,
  // Phase 3 grids: everything under ["grids", ...]; invalidating ["grids"] refreshes them all.
  grids: ["grids"] as const,
  grid: (id: number) => ["grids", id] as const,
  // Phase 4: a grid's live rung states (under its own ["grids", id] prefix).
  gridRuntime: (id: number) => ["grids", id, "runtime"] as const,
  // Phase 4 engine control: everything under ["engine", ...].
  engine: ["engine"] as const,
  engineControl: ["engine", "control"] as const,
  // Phase 4 trading views: everything under ["trading", ...].
  trading: ["trading"] as const,
  orders: (params: OrdersParams) => ["trading", "orders", params] as const,
  fills: (params: FillsParams) => ["trading", "fills", params] as const,
  positions: ["trading", "positions"] as const,
  reconciliation: ["trading", "reconciliation"] as const,
};

/** GET /api/orders filters (all optional; the engine's defaults are state=open, limit=100). */
export interface OrdersParams {
  state?: "open" | "recent";
  venue?: VenueId;
  grid_id?: number;
  limit?: number;
}

/** GET /api/fills filters. */
export interface FillsParams {
  venue?: VenueId;
  grid_id?: number;
  limit?: number;
}

/** "?state=open&limit=50" from the parameters that are set ("" when none is). */
function queryString(params: object): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null) search.set(key, String(value));
  }
  const text = search.toString();
  return text === "" ? "" : `?${text}`;
}

/** How many bars the chart asks for (the engine allows 1-1000). */
export const CANDLE_HISTORY_LIMIT = 500;

/** Never retry a 4xx (the request itself is wrong, or we are signed out); retry others twice. */
export function shouldRetry(failureCount: number, error: unknown): boolean {
  if (error instanceof ApiError && error.status >= 400 && error.status < 500) return false;
  return failureCount < 2;
}

export function createQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: shouldRetry },
      mutations: { retry: false },
    },
  });
}

/** Who am I? A 401 here means "not signed in" (RequireAuth redirects to /login). */
export function useMe() {
  return useQuery({
    queryKey: queryKeys.me,
    queryFn: ({ signal }) => apiFetch<Me>("/api/auth/me", { signal }),
    retry: false,
  });
}

/**
 * For the login page: is there already a valid session? Same endpoint as useMe(), but a 401 is
 * the expected "no" here, so it does not fire the app-wide signed-out handler (which would clear
 * every cached query). Never retried, and forgotten as soon as the page is left (gcTime 0), so
 * each visit to /login asks afresh.
 */
export function useSignedInCheck(enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.signedInCheck,
    queryFn: ({ signal }) => apiFetch<Me>("/api/auth/me", { signal, skipUnauthorizedHook: true }),
    enabled,
    retry: false,
    gcTime: 0,
  });
}

/**
 * Engine status, polled every 10 s. The polling is also what keeps the session alive while a
 * tab is open (each authenticated request refreshes the idle timer, see DECISIONS D-019), so it
 * keeps running in background tabs too.
 */
export function useSystemStatus() {
  return useQuery({
    queryKey: queryKeys.systemStatus,
    queryFn: ({ signal }) => apiFetch<SystemStatus>("/api/system/status", { signal }),
    refetchInterval: 10_000,
    refetchIntervalInBackground: true,
  });
}

/** The 7 venues and whether keys are configured. Rarely changes, so cache for 5 minutes. */
export function useVenues() {
  return useQuery({
    queryKey: queryKeys.venues,
    queryFn: ({ signal }) => apiFetch<VenueInfo[]>("/api/venues", { signal }),
    staleTime: 5 * 60_000,
  });
}

export function useLogin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (password: string) =>
      apiFetch<void>("/api/auth/login", { method: "POST", json: { password } }),
    // Anything cached belonged to the previous (signed-out) state; fetch it fresh.
    onSuccess: () => queryClient.invalidateQueries(),
  });
}

export function useLogout() {
  return useMutation({
    mutationFn: () => apiFetch<void>("/api/auth/logout", { method: "POST" }),
  });
}

// ---------------------------------------------------------------------------------------------
// Phase 2: market data (contract §12.2)
// ---------------------------------------------------------------------------------------------

/**
 * Fetch the market list, or keep the one we have when it is still current.
 *
 * The full list is large (every market of every venue, hundreds of kB), so while the list we hold
 * is incomplete (a venue still loading or failed) it is not fetched again on every poll: the small
 * /api/market/status says per venue whether anything changed (state, market count, load time), and
 * only a change fetches the full list.
 *
 * A status check that fails (engine restarting, network blip) keeps the list we hold and tries
 * again at the next poll, so a hiccup never replaces a page's markets with an error. A cancel and
 * a 401 (signed out) are passed on as usual.
 */
async function fetchMarkets({
  client,
  signal,
}: {
  client: QueryClient;
  signal: AbortSignal;
}): Promise<MarketsResponse> {
  const held = client.getQueryData<MarketsResponse>(queryKeys.markets);
  if (held && marketsIncomplete(held)) {
    let status: MarketStatusResponse;
    try {
      status = await apiFetch<MarketStatusResponse>("/api/market/status", { signal });
    } catch (err) {
      if (signal.aborted || (err instanceof ApiError && err.status === 401)) throw err;
      return held;
    }
    if (marketsVersion(status.venues) === marketsVersion(held.venues)) return held;
  }
  return apiFetch<MarketsResponse>("/api/market/markets", { signal });
}

/**
 * Every market the engine lists, plus each venue's loading state.
 *
 * Complete lists change rarely (5 min cache). The engine lists only the markets of venues that
 * finished loading, so while a venue is loading or failed the list is checked every 5 s (cheaply,
 * see fetchMarkets) and updates by itself once the venue is ready; useMarketListRefresh also
 * refetches it after a feed reconnect or when a venue's connection comes back.
 */
export function useMarkets() {
  return useQuery({
    queryKey: queryKeys.markets,
    queryFn: fetchMarkets,
    staleTime: 5 * 60_000,
    // The function form reads the latest data each time, so polling stops once all are ready.
    refetchInterval: (query) => marketsPollInterval(query.state.data),
  });
}

/**
 * The default watchlist (BTC, ETH, SOL, HYPE, LIT, PRL perps on every venue).
 *
 * The engine builds it from the markets it has loaded, so it follows the market list: the list's
 * version (marketsVersion) is part of the key, and a venue that finishes loading changes it, which
 * fetches the watchlist again. The previous entries stay on screen meanwhile (keepPreviousData).
 * Invalidate it with the `queryKeys.watchlist` prefix.
 */
export function useWatchlist() {
  const markets = useMarkets();
  const version = marketsVersion(markets.data?.venues);
  return useQuery({
    queryKey: [...queryKeys.watchlist, version] as const,
    queryFn: ({ signal }) => apiFetch<WatchlistResponse>("/api/market/watchlist", { signal }),
    staleTime: 60_000,
    placeholderData: keepPreviousData,
  });
}

/**
 * Prices for every market in one response, for the long "All markets" tables (hundreds of rows
 * are cheaper polled every 15 s than streamed, D-065). Only fetched and polled while `enabled`.
 */
export function useTickersSnapshot(enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.tickers,
    queryFn: ({ signal }) => apiFetch<TickersResponse>("/api/market/tickers", { signal }),
    enabled,
    refetchInterval: enabled ? 15_000 : false,
  });
}

/**
 * Candle history for the chart (the newest CANDLE_HISTORY_LIMIT bars). Never served from a stale
 * cache (staleTime 0), and never retried on a 4xx (unknown market, bad request, rate limit): the
 * same request would fail the same way. `null` parameters keep it idle.
 */
export function useCandles(
  venue: VenueId | null,
  symbol: string | null,
  timeframe: Timeframe | null,
) {
  const ready = venue !== null && symbol !== null && timeframe !== null;
  return useQuery({
    queryKey: queryKeys.candles(venue ?? "hyperliquid", symbol ?? "", timeframe ?? "1m"),
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({
        venue: venue!,
        symbol: symbol!,
        timeframe: timeframe!,
        limit: String(CANDLE_HISTORY_LIMIT),
      });
      return apiFetch<CandlesResponse>(`/api/market/candles?${params.toString()}`, { signal });
    },
    enabled: ready,
    staleTime: 0,
    // No retry on a 4xx comes from the client-wide default (shouldRetry, createQueryClient).
  });
}

/** Per-venue market-data health for System Monitoring, polled every 5 s. */
export function useMarketStatus() {
  return useQuery({
    queryKey: queryKeys.marketStatus,
    queryFn: ({ signal }) => apiFetch<MarketStatusResponse>("/api/market/status", { signal }),
    refetchInterval: 5_000,
  });
}

// ---------------------------------------------------------------------------------------------
// Phase 3: grids (contract §9.5, §11.1). Saving a grid only stores its settings; switching it on
// (Phase 4, below) is a separate request, and only the engine decides what is placed.
// ---------------------------------------------------------------------------------------------

/**
 * Every saved grid, by id, with its live figures (`runtime`). Polled every 3 s; the grid list
 * prefers the WebSocket's `grids_runtime` while the feed is green (src/store/engine.ts).
 * `enabled` false keeps it idle (the editor of a new grid has no saved grid to follow).
 */
export function useGrids(enabled = true) {
  return useQuery({
    queryKey: queryKeys.grids,
    queryFn: ({ signal }) => apiFetch<GridListResponse>("/api/grids", { signal }),
    staleTime: 0,
    enabled,
    refetchInterval: enabled ? 3_000 : false,
  });
}

/**
 * One saved grid (`id` null keeps the query idle). Never retried on a 4xx (an unknown grid stays
 * unknown); that rule comes from the client-wide default (shouldRetry).
 */
export function useGrid(id: number | null) {
  return useQuery({
    queryKey: queryKeys.grid(id ?? 0),
    queryFn: ({ signal }) => apiFetch<GridOut>(`/api/grids/${id}`, { signal }),
    enabled: id !== null,
    staleTime: 0,
  });
}

/** Save a new grid. The engine re-checks it against the market's rules (422 grid_invalid). */
export function useCreateGrid() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (config: GridConfig) =>
      apiFetch<GridOut>("/api/grids", { method: "POST", json: { config } }),
    onSuccess: (grid) => {
      // The editor opens the saved grid next: give it the answer at once.
      queryClient.setQueryData(queryKeys.grid(grid.id), grid);
      void queryClient.invalidateQueries({ queryKey: queryKeys.grids });
      // The status strip's GRIDS counter (grids_total) changed.
      void queryClient.invalidateQueries({ queryKey: queryKeys.systemStatus });
    },
  });
}

export interface UpdateGridVars {
  id: number;
  /** The revision the edit started from; the engine answers 409 if another tab saved since. */
  revision: number;
  config: GridConfig;
  /**
   * The operator confirmed saving settings that would fire the grid's stop loss at once (the
   * engine answered 409 `grid_stop_would_fire` first): sends `confirm_stop=true`.
   */
  confirmStop?: boolean;
}

/**
 * Save an edited grid. Saving a running grid that holds a position answers 409
 * `grid_stop_would_fire` when the new settings would fire its stop loss at once (and sell at
 * market although the price did not move); the editor then asks before sending `confirmStop`.
 */
export function useUpdateGrid() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, revision, config, confirmStop = false }: UpdateGridVars) =>
      apiFetch<GridOut>(`/api/grids/${id}${confirmStop ? "?confirm_stop=true" : ""}`, {
        method: "PUT",
        json: { revision, config },
      }),
    onSuccess: (grid) => {
      queryClient.setQueryData(queryKeys.grid(grid.id), grid);
      void queryClient.invalidateQueries({ queryKey: queryKeys.grids });
    },
  });
}

export interface DeleteGridVars {
  id: number;
  /**
   * The operator confirmed deleting a grid that still holds a position (the engine answered 409
   * `grid_has_inventory` first): the position stays on the paper account, unmanaged.
   */
  confirmInventory?: boolean;
}

/**
 * Delete a grid. The engine refuses while the grid is on or has open orders (409 `grid_running`)
 * and, unless `confirmInventory`, while it still holds a position (409 `grid_has_inventory`).
 */
export function useDeleteGrid() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, confirmInventory = false }: DeleteGridVars) =>
      apiFetch<void>(`/api/grids/${id}${confirmInventory ? "?confirm_inventory=true" : ""}`, {
        method: "DELETE",
      }),
    onSuccess: (_data, { id }) => {
      // Its unsaved draft in this tab goes too: it belongs to a grid that no longer exists.
      sessionRemove(`${DRAFT_KEY_PREFIX}${id}`); // draftStorageKey(id, ...) of a saved grid
      queryClient.removeQueries({ queryKey: queryKeys.grid(id), exact: true });
      void queryClient.invalidateQueries({ queryKey: queryKeys.grids });
      void queryClient.invalidateQueries({ queryKey: queryKeys.systemStatus });
    },
  });
}

/**
 * Ask the engine for its own preview of exactly the draft, book and ticker the browser used, to
 * prove the two maths agree (the editor's "Engine check", §11.8). A mutation: it is a one-off
 * question about one snapshot, never cached and never retried.
 */
export function useGridPreviewCheck() {
  return useMutation({
    mutationFn: (request: GridPreviewRequest) =>
      apiFetch<GridPreviewResponse>("/api/grids/preview", { method: "POST", json: request }),
    retry: false,
  });
}

// ---------------------------------------------------------------------------------------------
// Phase 4: the paper engine (contract Part 5 §11, §12.1).
//
// Safety: the browser never decides anything about orders. These requests ask the engine to arm,
// disarm, kill, switch a grid on or off, and so on; the engine runs every check itself (the arm
// checks, the risk engine, the trading permit) and answers with what it did. Mutations are never
// retried (createQueryClient): a second arm, kill or reset must always be the operator's own click.
// ---------------------------------------------------------------------------------------------

/**
 * GET /api/engine: the arm and kill states, the lease, re-arm, Discord, park far exits, paper
 * fees and halts, the order budgets. Polled every 2 s; `enabled` false keeps it idle (the
 * header's kill banner only needs it while a kill runs).
 */
export function useEngineControl(enabled = true) {
  return useQuery({
    queryKey: queryKeys.engineControl,
    queryFn: ({ signal }) => apiFetch<EngineControlStatus>("/api/engine", { signal }),
    enabled,
    refetchInterval: enabled ? 2_000 : false,
  });
}

/**
 * After an engine action: the answer is the new state, and every view that shows the engine's
 * state or the grids' statuses is fetched again.
 */
function useAfterEngineAction() {
  const queryClient = useQueryClient();
  return (status: EngineControlStatus | undefined) => {
    if (status) queryClient.setQueryData(queryKeys.engineControl, status);
    void queryClient.invalidateQueries({ queryKey: queryKeys.engine });
    void queryClient.invalidateQueries({ queryKey: queryKeys.grids });
    void queryClient.invalidateQueries({ queryKey: queryKeys.systemStatus });
  };
}

/** POST /api/engine/arm with the text the operator typed (the engine wants exactly "ARM"). */
export function useArmEngine() {
  const after = useAfterEngineAction();
  return useMutation({
    mutationFn: (confirm: string) =>
      apiFetch<EngineControlStatus>("/api/engine/arm", { method: "POST", json: { confirm } }),
    onSuccess: after,
  });
}

/** POST /api/engine/disarm: every open grid order is cancelled; positions stay. */
export function useDisarmEngine() {
  const after = useAfterEngineAction();
  return useMutation({
    mutationFn: () => apiFetch<EngineControlStatus>("/api/engine/disarm", { method: "POST" }),
    onSuccess: after,
  });
}

/**
 * POST /api/engine/kill (202): disarm at once, cancel every order on every venue and account,
 * keep confirming until nothing can still rest. Positions are NOT closed.
 */
export function useKillSwitch() {
  const after = useAfterEngineAction();
  return useMutation({
    mutationFn: () => apiFetch<EngineControlStatus>("/api/engine/kill", { method: "POST" }),
    onSuccess: after,
  });
}

/** PUT /api/engine/settings: re-arm after a restart and the engine's park-far-exits default. */
export function useUpdateEngineSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (update: EngineSettingsUpdate) =>
      apiFetch<unknown>("/api/engine/settings", { method: "PUT", json: update }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.engine }),
  });
}

/**
 * PUT /api/engine/discord with a new webhook URL. The URL goes to the engine once and is never
 * sent back: the engine only ever shows its last 4 characters (D-122).
 */
export function useSetDiscordWebhook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (url: string) =>
      apiFetch<unknown>("/api/engine/discord", { method: "PUT", json: { url } }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.engine }),
  });
}

/** DELETE /api/engine/discord: forget the saved webhook (DISCORD_WEBHOOK_URL applies again). */
export function useRemoveDiscordWebhook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => apiFetch<unknown>("/api/engine/discord", { method: "DELETE" }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.engine }),
  });
}

/** POST /api/engine/discord/test: send a test message; the answer says how Discord replied. */
export function useTestDiscord() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => apiFetch<DiscordTestResponse>("/api/engine/discord/test", { method: "POST" }),
    // The engine records the result (`discord.last_test`, `failing`) either way.
    onSettled: () => void queryClient.invalidateQueries({ queryKey: queryKeys.engine }),
  });
}

/**
 * A grid action's target: the grid id, or the id plus `confirmStop` (switching on a grid whose
 * saved settings would fire its stop loss at once: the engine answered 409
 * `grid_stop_would_fire` first, and the operator confirmed).
 */
export type GridActionVars = number | { id: number; confirmStop?: boolean };

/**
 * A grid action whose answer is the grid (enable, disable, cancel, adopt a position).
 *
 * The answer is the database's grid right after the action, so it goes straight into the polled
 * grid list too: the row's ON switch follows the click at once instead of waiting for the next
 * poll (the WebSocket's `enabled` can trail a switch by 1-2 s, so the row never takes it from
 * there; see liveGrid). The list is then fetched again, which also cancels a poll that started
 * before the action and would otherwise land with the old switch position.
 */
function useGridAction<T extends GridOut = GridOut>(
  action: "enable" | "disable" | "cancel" | "adopt-position",
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (vars: GridActionVars) => {
      const { id, confirmStop = false } = typeof vars === "number" ? { id: vars } : vars;
      const query = confirmStop ? "?confirm_stop=true" : "";
      return apiFetch<T>(`/api/grids/${id}/${action}${query}`, { method: "POST" });
    },
    onSuccess: (answer) => {
      // Only the grid itself is cached: `warnings` belong to this one answer (useEnableGrid).
      const grid: GridEnableOut = { ...answer };
      delete grid.warnings;
      queryClient.setQueryData(queryKeys.grid(grid.id), grid);
      queryClient.setQueryData<GridListResponse>(queryKeys.grids, (list) =>
        list ? { ...list, grids: list.grids.map((g) => (g.id === grid.id ? grid : g)) } : list,
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.grids });
      // The status strip's GRIDS and OPEN ORDERS counters change too.
      void queryClient.invalidateQueries({ queryKey: queryKeys.systemStatus });
    },
  });
}

/**
 * POST /api/grids/{id}/enable: switch a grid on (409 `grid_cannot_start` lists the reasons). The
 * answer may carry `warnings` (leverage not simulated, a paper fee below the base tier); the grid
 * row shows them. 409 `grid_stop_would_fire`: the settings saved while it was off would fire its
 * stop loss at once; the row asks, then sends `{ id, confirmStop: true }`.
 */
export function useEnableGrid() {
  return useGridAction<GridEnableOut>("enable");
}

/** POST /api/grids/{id}/disable: switch a grid off; its open orders are cancelled. */
export function useDisableGrid() {
  return useGridAction("disable");
}

/** POST /api/grids/{id}/cancel: the same as disable (switch off and cancel its orders). */
export function useCancelGrid() {
  return useGridAction("cancel");
}

/** POST /api/grids/{id}/adopt-position: take the account's position over after a mismatch. */
export function useAdoptPosition() {
  return useGridAction("adopt-position");
}

/**
 * GET /api/grids/{id}/runtime: every rung's live state, the grid's orders and its last fills.
 * Polled every second while `enabled` (the grid is switched on); idle otherwise.
 */
export function useGridRuntime(id: number | null, enabled: boolean) {
  const active = id !== null && enabled;
  return useQuery({
    queryKey: queryKeys.gridRuntime(id ?? 0),
    queryFn: ({ signal }) => apiFetch<GridRuntimeDetail>(`/api/grids/${id}/runtime`, { signal }),
    enabled: active,
    refetchInterval: active ? 1_000 : false,
  });
}

/** GET /api/orders: open orders (default) or the most recent ones, newest first. */
export function useOrders(params: OrdersParams = {}) {
  return useQuery({
    queryKey: queryKeys.orders(params),
    queryFn: ({ signal }) =>
      apiFetch<OrdersResponse>(`/api/orders${queryString(params)}`, { signal }),
    refetchInterval: 2_000,
  });
}

/** GET /api/fills: the most recent fills, newest first. */
export function useFills(params: FillsParams = {}) {
  return useQuery({
    queryKey: queryKeys.fills(params),
    queryFn: ({ signal }) =>
      apiFetch<FillsResponse>(`/api/fills${queryString(params)}`, { signal }),
    refetchInterval: 2_000,
  });
}

/** GET /api/positions: every paper account's balances, positions, equity and PnL. */
export function usePositions() {
  return useQuery({
    queryKey: queryKeys.positions,
    queryFn: ({ signal }) => apiFetch<PositionsResponse>("/api/positions", { signal }),
    refetchInterval: 2_000,
  });
}

/** GET /api/reconciliation: the latest reconciliation runs and their mismatches. */
export function useReconciliation() {
  return useQuery({
    queryKey: queryKeys.reconciliation,
    queryFn: ({ signal }) => apiFetch<ReconciliationResponse>("/api/reconciliation", { signal }),
    refetchInterval: 5_000,
  });
}

/** Refresh the trading views and the grids after a reconciliation or a paper reset. */
function useAfterTradingAction() {
  const queryClient = useQueryClient();
  return () => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.trading });
    void queryClient.invalidateQueries({ queryKey: queryKeys.grids });
  };
}

/** POST /api/reconciliation/run (202): reconcile every account now. */
export function useRunReconciliation() {
  const after = useAfterTradingAction();
  return useMutation({
    mutationFn: () => apiFetch<{ started: boolean }>("/api/reconciliation/run", { method: "POST" }),
    onSuccess: after,
  });
}

export interface PaperResetVars {
  /** Exactly what the operator typed; the engine wants "RESET". */
  confirm: string;
  /** One venue, or null for every paper account. */
  venue: VenueId | null;
}

/** POST /api/paper/reset: back to the starting balances (history and ids are kept, D-123). */
export function usePaperReset() {
  const after = useAfterTradingAction();
  return useMutation({
    mutationFn: (vars: PaperResetVars) =>
      apiFetch<PaperResetResponse>("/api/paper/reset", { method: "POST", json: vars }),
    onSuccess: after,
  });
}
