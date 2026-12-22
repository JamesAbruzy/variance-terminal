// TypeScript mirror of the engine's HTTP and WebSocket shapes (Phase 1 contract §5–6, Phase 2
// contract §10–12, Phase 3 contract §9.5 and §11.1, Phase 4 contract §11).
// Keep these in sync with engine/app/api/schemas.py. Field names are snake_case on purpose:
// they are exactly what the engine sends, so there is no renaming layer to get wrong.

// Type-only: the grid library itself imports a few types from this file, and a type-only cycle
// is erased at build time, so it cannot cause a load-order problem.
import type { BookSnapshot, GridConfig, Issue, PreviewResult, TickerPrices } from "../lib/grid";

export type VenueId =
  "hyperliquid" | "lighter" | "variational" | "risex" | "binance" | "okx" | "bybit";
export type TradingMode = "paper" | "live";
export type IsoTime = string; // "2026-10-09T12:00:00.123Z"
export type DecimalString = string; // money is always a string; never parse into float for math

export interface Health {
  status: "ok";
  version: string;
}

export interface Me {
  authenticated: true;
  session_expires_at: IsoTime;
  idle_timeout_minutes: number;
}

export interface VenueHealth {
  id: VenueId;
  connected: boolean;
  latency_ms: number | null;
  last_heard_at: IsoTime | null;
}

export interface EngineStatus {
  armed: boolean;
  armed_since: IsoTime | null;
  started_at: IsoTime;
  auto_resume: boolean;
  grids_running: number;
  grids_total: number;
  open_orders: number;
  parked_exits: number;
  rate_budget_remaining: number | null;
  last_loop_at: IsoTime | null;
  last_venue_read_at: IsoTime | null;
  /** Phase 4: the arm switch's state (`armed` is true exactly when this is "armed"). */
  arm_state: ArmState;
  kill_state: KillState;
  /** False when another engine holds the trading lease on this database (market data only). */
  lease_held: boolean;
  /**
   * True while this engine has LOST a lease it held and is trying to get it back: its kill switch
   * still reaches its orders. False with `lease_held` false: it never held the lease, so its kill
   * switch reaches nothing. Optional: an engine from before this field omits it (read as unknown).
   */
  lease_lost?: boolean;
  /**
   * Whether this engine's kill switch can reach any order (the engine's own answer, when it sends
   * one). Optional; read as unknown when missing.
   */
  kill_allowed?: boolean;
}

export interface SystemStatus {
  version: string;
  app_env: "dev" | "prod";
  trading_mode: TradingMode;
  engine: EngineStatus;
  venues: VenueHealth[];
  server_time: IsoTime;
}

export interface VenueInfo {
  id: VenueId;
  name: string;
  kind: "perp_dex" | "cex";
  products: ("perp" | "spot")[];
  adapter: "not_implemented" | "read_only" | "trading";
  keys_required: boolean;
  keys_configured: boolean;
  docs: string;
  market_data_phase: number;
  /** null: the venue has no public trading API (Variational), so trading never arrives. */
  trading_phase: number | null;
  /**
   * Phase 3 (D-078): Lighter's account tier from LIGHTER_ACCOUNT_TIER on the server; null for
   * every other venue.
   */
  account_tier: "standard" | "premium" | null;
  /**
   * Most orders one account may keep open on one market (Lighter: 30 on Standard, 1000 on
   * Premium). The grid preview caps "can rest now" at it. null = not known yet (Phases 5-6).
   */
  max_open_orders_per_market: number | null;
  /**
   * The maker fee this account pays, a fraction ("0" for Lighter Standard, "0.00004" = 0.4 bps for
   * Premium). null where it is not known without API keys (D-060): never read it as zero. The grid
   * preview checks every take-profit against it.
   */
  maker_fee: DecimalString | null;
  /**
   * Phase 4 (§10.14): the maker fee per market type. In PAPER mode it is the paper fee (every
   * venue's base tier, or PAPER_FEES); `maker_fee` above stays the perp value.
   */
  maker_fee_by_type: { perp: DecimalString | null; spot: DecimalString | null };
}

/** One entry of a 422 `validation_error`'s `fields`: where the request was wrong, and why. */
export interface ApiFieldError {
  /** e.g. `["body", "config", "total_usd"]`; list positions are numbers. */
  loc: (string | number)[];
  msg: string;
}

export interface ApiErrorBody {
  error: {
    code: string;
    message: string;
    retry_after?: number;
    fields?: ApiFieldError[];
    /** Phase 3: the grid maths' issues, on a 422 `grid_invalid` (contract §9.5). */
    issues?: Issue[];
    /**
     * Phase 4: every reason behind a refusal (arming, switching a grid on, a paper reset), one
     * sentence each, e.g. 409 `grid_cannot_start` or `paper_reset_refused`.
     */
    reasons?: string[];
  };
}

export interface WsHello {
  type: "hello";
  version: string;
  server_time: IsoTime;
  heartbeat_interval_ms: number;
}

export interface WsHeartbeat {
  type: "heartbeat";
  seq: number;
  server_time: IsoTime;
  engine: {
    armed: boolean;
    trading_mode: TradingMode;
    last_loop_at: IsoTime | null;
    last_venue_read_at: IsoTime | null;
    // Phase 4 (D-124): the arm and kill states, the lease and the strip's counters, every second.
    arm_state: ArmState;
    kill_state: KillState;
    lease_held: boolean;
    /** See EngineStatus.lease_lost (optional: unknown when missing). */
    lease_lost?: boolean;
    /** See EngineStatus.kill_allowed (optional: unknown when missing). */
    kill_allowed?: boolean;
    open_orders: number;
    grids_running: number;
    grids_total: number;
    parked_exits: number;
    rate_budget_remaining: number | null;
    auto_resume: boolean;
  };
  venues: VenueHealth[];
}

export interface WsPong {
  type: "pong";
  id: string;
  server_time: IsoTime;
}

export interface WsError {
  type: "error";
  code: string;
  message: string;
  /** The id of the client message it answers; null when that message had no readable id. */
  id: string | null;
}

export type WsServerMessage =
  | WsHello
  | WsHeartbeat
  | WsPong
  | WsError
  | WsSubscribed
  | WsUnsubscribed
  | WsBook
  | WsTrades
  | WsCandle
  | WsTickers
  | WsGridsRuntime; // ignore unknown types

export interface WsPing {
  type: "ping";
  id: string;
}

// ---------------------------------------------------------------------------------------------
// Phase 2: market data (contract §10–12). Every price, size, volume, spread and funding value is a
// DecimalString computed by the engine; the browser only formats it (DECISIONS D-063).
// ---------------------------------------------------------------------------------------------

export type MarketType = "perp" | "spot";
export type Timeframe = "1m" | "15m" | "1h" | "4h" | "12h" | "1d" | "3d" | "1w";
export type StreamChannel = "book" | "trades" | "candles" | "ticker";
export type VenueMarketsStateName = "disabled" | "loading" | "ready" | "error";

export interface VenueMarketsState {
  id: VenueId;
  state: VenueMarketsStateName;
  market_count: number;
  markets_loaded_at: IsoTime | null;
  error: string | null;
}

export interface MarketListing {
  venue: VenueId;
  symbol: string;
  venue_symbol: string;
  market_type: MarketType;
  base: string;
  /** Spot: the quote asset. Perp: the settle asset (USDT or USDC). */
  quote: string;
  tick_size: DecimalString;
  lot_size: DecimalString;
  min_size: DecimalString;
  min_notional: DecimalString;
  max_leverage: DecimalString | null;
  /** null = the venue's public metadata carries no fee. Never read it as zero (D-060). */
  maker_fee: DecimalString | null;
  taker_fee: DecimalString | null;
  max_price_sig_figs: number | null;
  /**
   * Phase 3 (D-075): the cross-venue coin this market trades (engine app/domain/assets.py).
   * "PRL@binance" is Binance's PRLUSDT, a different coin from Lighter's PRL ("PRL").
   */
  asset: string;
  /** Why `asset` is not simply the base (a known ticker clash); null otherwise. */
  asset_note: string | null;
}

export interface MarketsResponse {
  venues: VenueMarketsState[];
  markets: MarketListing[];
}

export interface WatchlistEntry {
  venue: VenueId;
  symbol: string;
  base: string;
  quote: string;
  market_type: "perp";
  /**
   * The cross-venue coin this market trades (engine app/domain/assets.py). Entries of one base
   * are the same coin only when their `asset` matches: "PRL@lighter" and "PRL@binance" are two
   * different coins that share the ticker PRL.
   */
  asset: string;
  /** Why `asset` is not simply the base (a known ticker clash, or prices that disagree); else null. */
  asset_note: string | null;
}

export interface WatchlistResponse {
  bases: string[];
  entries: WatchlistEntry[];
}

export interface FundingInfo {
  /** Signed fraction per `interval_hours`; positive means longs pay. */
  rate: DecimalString;
  interval_hours: number;
  rate_1h: DecimalString;
  next_funding_time: IsoTime | null;
  /** false = display-only: the venue's funding unit is not confirmed (D-040, D-059). */
  unit_confirmed: boolean;
}

export interface MarketTicker {
  venue: VenueId;
  symbol: string;
  market_type: MarketType;
  bid: DecimalString | null;
  ask: DecimalString | null;
  mid: DecimalString | null;
  spread_bps: DecimalString | null;
  last: DecimalString | null;
  mark: DecimalString | null;
  volume_24h_quote: DecimalString | null;
  funding: FundingInfo | null;
  price_source: "book" | "ticker" | null;
  ts: IsoTime | null;
  updated_at: IsoTime;
}

export interface TickersResponse {
  tickers: MarketTicker[];
  server_time: IsoTime;
}

export interface CandleData {
  open_time: IsoTime;
  open: DecimalString;
  high: DecimalString;
  low: DecimalString;
  close: DecimalString;
  volume: DecimalString;
  closed: boolean;
}

export interface CandlesResponse {
  venue: VenueId;
  symbol: string;
  timeframe: Timeframe;
  candles: CandleData[];
  server_time: IsoTime;
}

export interface LinkStatus {
  name: string;
  connected: boolean;
  last_heard_at: IsoTime | null;
  latency_ms: number | null;
  reconnects: number;
  last_error: string | null;
}

export interface BookStatus {
  symbol: string;
  resyncs: number;
  last_update_at: IsoTime | null;
}

export interface VenueMarketStatus {
  id: VenueId;
  state: VenueMarketsStateName;
  connected: boolean;
  links: LinkStatus[];
  market_count: number;
  markets_loaded_at: IsoTime | null;
  tickers_updated_at: IsoTime | null;
  subscriptions: { book: number; trades: number; candles: number };
  books: BookStatus[];
  rest_budget: {
    limit: number;
    remaining: number;
    window_seconds: number;
    /** Phase 3 (D-078): plain requests, or the venue's request weight (Lighter Premium). */
    unit: "requests" | "weight";
  } | null;
  parse_errors: number;
  last_error: string | null;
}

export interface MarketStatusResponse {
  enabled: boolean;
  server_time: IsoTime;
  venues: VenueMarketStatus[];
}

/** One order book level: [price, size], best first. */
export type BookLevelTuple = [DecimalString, DecimalString];

export interface TradeData {
  trade_id: string | null;
  price: DecimalString;
  size: DecimalString;
  /** The aggressor's (taker's) side. */
  side: "buy" | "sell";
  ts: IsoTime;
}

export interface WsSubscribe {
  type: "subscribe";
  id: string;
  channel: StreamChannel;
  venue: VenueId;
  symbol: string;
  timeframe?: Timeframe;
  depth?: number;
}

export interface WsUnsubscribe {
  type: "unsubscribe";
  id: string;
  channel: StreamChannel;
  venue: VenueId;
  symbol: string;
  timeframe?: Timeframe;
}

export interface WsSubscribed {
  type: "subscribed";
  id: string;
  channel: StreamChannel;
  venue: VenueId;
  symbol: string;
  timeframe: Timeframe | null;
}

export interface WsUnsubscribed {
  type: "unsubscribed";
  id: string;
  channel: StreamChannel;
  venue: VenueId;
  symbol: string;
  timeframe: Timeframe | null;
}

export interface WsBook {
  type: "book";
  venue: VenueId;
  symbol: string;
  seq: number | null;
  ts: IsoTime;
  received_at: IsoTime;
  bids: BookLevelTuple[];
  asks: BookLevelTuple[];
}

export interface WsTrades {
  type: "trades";
  venue: VenueId;
  symbol: string;
  /** true on the first message after a subscribe: the hub's recent trades. */
  snapshot: boolean;
  /** Oldest first. */
  trades: TradeData[];
}

export interface WsCandle {
  type: "candle";
  venue: VenueId;
  symbol: string;
  timeframe: Timeframe;
  candle: CandleData;
}

export interface WsTickers {
  type: "tickers";
  tickers: MarketTicker[];
}

// ---------------------------------------------------------------------------------------------
// Phase 3: grids (contract §9.5, §11.1). The grid config and preview types live with the grid
// maths (src/lib/grid) and are re-exported here, never redefined, so there is one definition.
// ---------------------------------------------------------------------------------------------

export type { GridConfig, Issue, PreviewResult, BookSnapshot, TickerPrices } from "../lib/grid";

/** The 13 grid statuses, most serious first (DECISIONS D-087). Phase 3 only stores `stopped`. */
export type GridStatus =
  | "error"
  | "stop_loss_hit"
  | "reconcile_mismatch"
  | "venue_down"
  | "rate_limited"
  | "stopping"
  | "max_position"
  | "out_of_range"
  | "paused_by_signal"
  | "rebalancing"
  | "running"
  | "disarmed"
  | "stopped";

/** One saved grid. `revision` goes up by one on every update; a PUT must name the current one. */
export interface GridOut {
  id: number;
  revision: number;
  status: GridStatus;
  enabled: boolean;
  created_at: IsoTime;
  updated_at: IsoTime;
  config: GridConfig;
  /** Phase 4: the grid's live figures (zeros and nulls for a grid that never ran). */
  runtime: GridRuntimeSummary;
}

/**
 * The answer to POST /api/grids/{id}/enable: the grid, plus the arm check's warnings (leverage not
 * simulated, a paper fee below the venue's base tier, …), one sentence each. `warnings` is
 * optional: an engine that sends none (or an older one) omits it.
 */
export type GridEnableOut = GridOut & { warnings?: string[] };

export interface GridListResponse {
  grids: GridOut[];
}

export interface GridCreateRequest {
  config: GridConfig;
}

export interface GridUpdateRequest {
  revision: number;
  config: GridConfig;
}

/** `market` null: the engine previews against its own live book and ticker. */
export interface GridPreviewRequest {
  config: GridConfig;
  market: { book: BookSnapshot | null; ticker: TickerPrices | null } | null;
}

export interface GridPreviewResponse {
  source: "request" | "live";
  result: PreviewResult;
}

// ---------------------------------------------------------------------------------------------
// Phase 4: the paper engine (contract Part 5 §11). Every money amount, price and size is still a
// DecimalString from the engine's Decimal maths; the browser only formats it (no arithmetic on
// JS numbers, Part 4 §0 rule 4). Counts (orders, cycles, rungs) are plain numbers.
// ---------------------------------------------------------------------------------------------

/** The global arm switch's states. `arming` and `disarming` are short transitions. */
export type ArmState = "disarmed" | "arming" | "armed" | "disarming";
/** The kill switch: `running` until nothing can still rest at any venue, then `done`. */
export type KillState = "idle" | "running" | "done";
/** How the grid runner is driving a grid right now (Part 5 §9.2). */
export type RunnerMode =
  "stopped" | "observe" | "active" | "rebalancing" | "stop_exit" | "stopping" | "error";
export type OrderState =
  "pending" | "resting" | "partially_filled" | "filled" | "cancelled" | "rejected";
export type OrderSide = "buy" | "sell";
export type TimeInForce = "gtc" | "ioc" | "fok" | "post_only";
export type OrderPurpose = "bid" | "take_profit" | "stop_exit";
export type Liquidity = "maker" | "taker";
/** A rung's derived phase (Part 5 §9.3); `settling` = a fill is still being applied. */
export type RungPhase = "idle" | "bidding" | "holding" | "exiting" | "parked" | "dust" | "settling";

/**
 * The error codes Phase 4 adds to the envelope (Part 5 §11). Listed so the UI can react to the
 * ones that need more than their message (e.g. `grid_has_inventory` asks a second time).
 */
export type Phase4ErrorCode =
  | "arm_confirm_mismatch"
  | "live_mode_not_supported"
  | "no_trading_lease"
  | "kill_in_progress"
  | "engine_busy"
  | "reconciliation_pending"
  | "reconciliation_failed"
  | "unknown_own_orders"
  | "market_data_disabled"
  | "discord_url_invalid"
  | "discord_not_configured"
  | "grid_cannot_start"
  | "grid_market_busy"
  | "grid_busy"
  | "grid_running"
  | "grid_has_inventory"
  | "no_position_mismatch"
  | "adopt_refused"
  | "reset_confirm_mismatch"
  | "paper_reset_refused"
  | "not_paper_mode";

// ---- engine control: GET /api/engine (§11.1) --------------------------------------------------

export interface KillAccountProgress {
  venue: VenueId;
  account: string;
  state: "cancelling" | "done" | "error";
  open_orders: number;
  in_flight: number;
  unresolved: number;
  last_error: string | null;
  /** Why this account is not done yet, one sentence ("2 order(s) still in flight"). */
  reason: string | null;
}

export interface RearmCheck {
  name: string;
  ok: boolean;
  detail: string;
}

export interface RearmThisStart {
  result: "off" | "pending" | "rearmed" | "stayed_disarmed";
  decided_at: IsoTime | null;
  reasons: string[];
  checks: RearmCheck[];
}

export interface PaperFeeRow {
  venue: VenueId;
  market_type: MarketType;
  maker_bps: DecimalString;
  taker_bps: DecimalString;
  /** Set by PAPER_FEES on the server. */
  overridden: boolean;
  /** An override below the venue's base tier: paper PnL looks better than live would. */
  below_default: boolean;
}

export interface PaperHalt {
  venue: VenueId;
  reason: string;
  since: IsoTime;
}

export interface RateWindowOut {
  name: string;
  window_seconds: number;
  /** The engine's share: bids and take-profits never go beyond it. */
  limit: number;
  /** The venue's own limit for this account: nothing goes beyond it. */
  venue_limit: number;
  used: number;
  used_by: { orders: number; cancels: number; reads: number };
  remaining: number;
}

export interface RateBudgetOut {
  venue: VenueId;
  account: string;
  waiting: number;
  oldest_wait_s: number | null;
  windows: RateWindowOut[];
}

export interface ArmReportEntry {
  grid_id: number;
  started: boolean;
  mode: RunnerMode | null;
  reasons: string[];
  warnings: string[];
}

export interface EngineControlStatus {
  trading_mode: TradingMode;
  arm_state: ArmState;
  armed_since: IsoTime | null;
  disarm_reason: string | null;
  lease: {
    held: boolean;
    kind: "postgres_advisory" | "sqlite_file" | "memory";
    /** The §10.2 sentence when the lease is not held; null when it is. */
    message: string | null;
    /**
     * True while a lease this engine held is lost and being retried (its kill switch still
     * reaches its orders); false when it is held or was never held. Optional: unknown when missing.
     */
    lost?: boolean;
  };
  kill: {
    state: KillState;
    /** Whether this engine's kill switch can reach any order. Optional: unknown when missing. */
    kill_allowed?: boolean;
    started_at: IsoTime | null;
    finished_at: IsoTime | null;
    accounts: KillAccountProgress[];
  };
  disarm: { cancelling: number };
  boot: {
    reconciled: boolean;
    ok: boolean | null;
    reconciled_at: IsoTime | null;
    /** Grid orders found resting from the previous run when this engine started. */
    orders_from_previous_run: number;
    resumed: "kill" | "disarm" | null;
  };
  auto_rearm: { enabled: boolean; this_start: RearmThisStart | null };
  park_far_exits_bps: DecimalString;
  discord: {
    configured: boolean;
    source: "settings" | "env" | null;
    /** "…k9Zq": the webhook's last 4 characters. The URL itself never reaches the browser. */
    hint: string | null;
    failing: boolean;
    last_test: { ok: boolean; at: IsoTime; message: string } | null;
  };
  paper: {
    fees: PaperFeeRow[];
    halted: PaperHalt[];
    /** PAPER_LATENCY_MS (optional: an older engine omits it). */
    latency_ms?: number;
    /** Below its 50 ms default: paper cancels and maker activations look faster than live. */
    latency_below_default?: boolean;
  };
  rate_budgets: RateBudgetOut[];
  open_orders: number;
  grids_running: number;
  grids_total: number;
  parked_exits: number;
  /** Only in the answer to POST /api/engine/arm: what each switched-on grid did. */
  arm_report: ArmReportEntry[] | null;
  server_time: IsoTime;
}

export interface EngineSettingsUpdate {
  auto_rearm?: boolean;
  /** bps as a decimal string, 0 to 10000, at most 2 decimals. */
  park_far_exits_bps?: DecimalString;
}

export interface DiscordTestResponse {
  ok: boolean;
  message: string;
}

// ---- grid runtime (§11.3) ------------------------------------------------------------------

/**
 * A grid's live figures. Always present on GridOut: zeros and nulls for a grid that never ran.
 * Money is the engine's DecimalString; unrealised PnL is net of the buy fees of held lots.
 */
export interface GridRuntimeSummary {
  status: GridStatus;
  status_reason: string | null;
  mode: RunnerMode;
  open_orders: number;
  /** The grid's order cap (max open orders and the venue's cap); null = no cap. */
  rest_cap: number | null;
  bids_live: number;
  exits_live: number;
  parked_exits: number;
  settling_rungs: number;
  inventory_size: DecimalString;
  inventory_cost_usd: DecimalString;
  inventory_value_usd: DecimalString | null;
  avg_entry: DecimalString | null;
  realised_pnl_usd: DecimalString;
  unrealised_pnl_usd: DecimalString | null;
  open_lot_fees_usd: DecimalString;
  fees_usd: DecimalString;
  funding_usd: DecimalString;
  /** Hyperliquid and Lighter: estimated from the displayed rate, never credited (D-107). */
  funding_estimate_usd: DecimalString;
  funding_simulated: boolean;
  cycles: number;
  volume_usd: DecimalString;
  rebalance_count: number;
  ladder_epoch: number;
  range_min: DecimalString | null;
  range_max: DecimalString | null;
  dust_size: DecimalString;
  stop_price: DecimalString | null;
  stop_state: "none" | "exiting" | "hit";
  ref_price: DecimalString | null;
  updated_at: IsoTime | null;
}

export interface RungRuntime {
  ladder_epoch: number;
  index: number;
  price: DecimalString;
  tp_price: DecimalString;
  size: DecimalString;
  notional_usd: DecimalString;
  phase: RungPhase;
  in_plan: boolean;
  held: DecimalString;
  parked: boolean;
  carry_over: boolean;
  retry_after: IsoTime | null;
  bid: OrderOut | null;
  exit: OrderOut | null;
}

export interface GridRuntimeDetail {
  grid_id: number;
  summary: GridRuntimeSummary;
  /** The current ladder's rungs, lowest price first. */
  rungs: RungRuntime[];
  /** Rungs of earlier ladders that still hold inventory (dynamic moves, reloads). */
  carry_over: RungRuntime[];
  orders: OrderOut[];
  /** The last 20. */
  fills: FillOut[];
}

// ---- trading views (§11.4) -------------------------------------------------------------------

export interface OrderOut {
  venue: VenueId;
  account: string;
  mode: TradingMode;
  symbol: string;
  client_id: string;
  venue_order_id: string | null;
  side: OrderSide;
  price: DecimalString | null;
  size: DecimalString;
  filled_size: DecimalString;
  avg_fill_price: DecimalString | null;
  state: OrderState;
  time_in_force: TimeInForce;
  post_only: boolean;
  reduce_only: boolean;
  reject_reason: string | null;
  grid_id: number | null;
  purpose: OrderPurpose | null;
  ladder_epoch: number | null;
  rung_index: number | null;
  created_at: IsoTime | null;
  updated_at: IsoTime | null;
  closed_at: IsoTime | null;
  /** Sent, but the venue's answer was unclear: it is looked up, never sent again. */
  unknown_outcome: boolean;
  cancel_requested: boolean;
  cancel_reason: string | null;
}

export interface FillOut {
  venue: VenueId;
  account: string;
  mode: TradingMode;
  symbol: string;
  fill_id: string;
  client_id: string | null;
  side: OrderSide;
  price: DecimalString;
  size: DecimalString;
  fee: DecimalString;
  fee_asset: string;
  liquidity: Liquidity;
  grid_id: number | null;
  purpose: OrderPurpose | null;
  rung_index: number | null;
  ts: IsoTime;
}

export interface PaperBalanceOut {
  asset: string;
  total: DecimalString;
  available: DecimalString;
  locked: DecimalString;
}

export interface PaperPositionOut {
  symbol: string;
  market_type: MarketType;
  size: DecimalString;
  entry_price: DecimalString | null;
  mark_price: DecimalString | null;
  unrealised_pnl: DecimalString | null;
  realised_pnl: DecimalString;
  funding_pnl: DecimalString;
  funding_estimate_usd: DecimalString;
  funding_simulated: boolean;
  /** Why the funding is only an estimate (Hyperliquid, Lighter); null when it is applied. */
  funding_note: string | null;
  grid_ids: number[];
}

export interface PaperAccountOut {
  venue: VenueId;
  account: string;
  mode: TradingMode;
  starting_balance: DecimalString;
  reset_at: IsoTime | null;
  /** Why this paper venue is halted, or null. */
  halted: string | null;
  balances: PaperBalanceOut[];
  positions: PaperPositionOut[];
  equity_usd: DecimalString | null;
  equity_note: string | null;
  realised_pnl_usd: DecimalString;
  unrealised_pnl_usd: DecimalString | null;
  funding_pnl_usd: DecimalString;
  funding_estimate_usd: DecimalString;
  fees_usd: DecimalString;
  rate_budget: { limit: number; remaining: number; window_seconds: number } | null;
}

export interface OrdersResponse {
  orders: OrderOut[];
  server_time: IsoTime;
}

export interface FillsResponse {
  fills: FillOut[];
  server_time: IsoTime;
}

export interface PositionsResponse {
  accounts: PaperAccountOut[];
  server_time: IsoTime;
}

export interface PaperResetResponse {
  accounts: PaperAccountOut[];
}

export interface ReconcileRunOut {
  id: number;
  venue: VenueId;
  account: string;
  trigger: "boot" | "interval" | "reconnect" | "anomaly" | "manual";
  started_at: IsoTime;
  finished_at: IsoTime | null;
  ok: boolean | null;
  mismatch_count: number;
  error: string | null;
}

export interface MismatchOut {
  id: number;
  run_id: number;
  venue: VenueId;
  account: string;
  kind: string;
  severity: "info" | "warning" | "error";
  symbol: string | null;
  client_id: string | null;
  grid_ids: number[];
  message: string;
  created_at: IsoTime;
  resolved_at: IsoTime | null;
}

export interface ReconciliationResponse {
  runs: ReconcileRunOut[];
  mismatches: MismatchOut[];
  server_time: IsoTime;
}

// ---- WebSocket (§11.5) -----------------------------------------------------------------------

export interface WsGridRuntimeEntry {
  id: number;
  enabled: boolean;
  status: GridStatus;
  runtime: GridRuntimeSummary;
}

/** Every grid's summary, sent after `hello` and then at most once a second when one changed. */
export interface WsGridsRuntime {
  type: "grids_runtime";
  server_time: IsoTime;
  grids: WsGridRuntimeEntry[];
}
