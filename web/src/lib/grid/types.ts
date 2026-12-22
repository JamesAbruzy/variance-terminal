// The shapes of the grid library (Phase 3 contract §6, §7.1, §7.11 and §10).
//
// Field names are snake_case on purpose: a GridConfig is sent to the engine exactly as it is
// here, and a PreviewResult is compared with the engine's own preview key by key, so there is no
// renaming layer to get wrong. Every price, size, USD amount, bps and percent is a decimal
// STRING; only counts, indexes, slider positions and bin numbers are JS numbers.

import type {
  BookLevelTuple,
  DecimalString,
  MarketType,
  Timeframe,
  VenueId,
} from "../../api/types";

export type GridType = "static" | "dynamic" | "bin";
export type SpacingMode = "auto" | "manual";
export type CapitalShape = "spot" | "curve" | "bid_ask";
export type DynamicMode = "trailing" | "rebalance_on_exit" | "schedule";
export type WhenNotBullish = "pause_buys" | "ignore";
export type Agreement = "any" | "majority" | "all";

export interface GridRange {
  min_price: DecimalString;
  max_price: DecimalString;
}

export interface GridBins {
  anchor_price: DecimalString;
  bin_step_bps: number;
  lo: number;
  hi: number;
}

export interface GridDynamic {
  mode: DynamicMode;
  trailing_trigger_bps: DecimalString;
  exit_grace_seconds: number;
  schedule_minutes: number;
  schedule_min_move_bps: DecimalString;
  cooldown_seconds: number;
  max_rebalances_per_day: number;
}

export interface GridLadder {
  rungs: number | null;
  spacing: SpacingMode;
  spacing_bps: DecimalString | null;
  placement: number;
}

export interface GridCapital {
  shape: CapitalShape;
  weighting: number;
  concentration: number;
}

export type SignalIndicator =
  | { kind: "ema"; timeframe: Timeframe | null; fast: number; slow: number }
  | { kind: "rsi"; timeframe: Timeframe | null; period: number; bullish_above: number }
  | { kind: "atr"; timeframe: Timeframe | null; period: number }
  | { kind: "regime"; timeframe: Timeframe | null; lookback: number };

export type IndicatorKind = SignalIndicator["kind"];

export interface GridSignals {
  when_not_bullish: WhenNotBullish;
  timeframe: Timeframe;
  agreement: Agreement;
  follow_regime: boolean;
  indicators: SignalIndicator[];
}

export interface GridAdaptation {
  enabled: boolean;
  spacing_from_volatility: number;
  spacing_from_regime: number;
  capital_from_regime: number;
  weighting_from_momentum: number;
  take_profit_from_regime: number;
}

export interface GridRisk {
  stop_loss_bps: DecimalString | null;
  max_position_usd: DecimalString | null;
  max_open_orders: number | null;
  activation_band_bps: DecimalString | null;
  post_only_cushion_bps: DecimalString;
  park_far_exits_bps: DecimalString | null;
}

export interface GridConfig {
  schema_version: 1;
  venue: VenueId;
  account: string;
  symbol: string;
  market_type: MarketType;
  leverage: number;
  grid_type: GridType;
  range: GridRange | null;
  bins: GridBins | null;
  dynamic: GridDynamic | null;
  ladder: GridLadder;
  take_profit_bps: DecimalString;
  total_usd: DecimalString;
  capital: GridCapital;
  signals: GridSignals;
  adaptation: GridAdaptation;
  risk: GridRisk;
}

/** A market's metadata. A MarketListing (Part 3 §12.1) can be passed as is. */
export interface MarketMetaInput {
  venue: VenueId;
  symbol: string;
  market_type: MarketType;
  base: string;
  quote: string;
  tick_size: DecimalString;
  lot_size: DecimalString;
  min_size: DecimalString;
  min_notional: DecimalString;
  max_leverage: DecimalString | null;
  max_price_sig_figs: number | null;
}

/** An order book, best level first on each side. A WsBook can be passed as is. */
export interface BookSnapshot {
  bids: BookLevelTuple[];
  asks: BookLevelTuple[];
}

export interface TickerPrices {
  mid: DecimalString | null;
  last: DecimalString | null;
  mark: DecimalString | null;
}

export interface MarketContext {
  meta: MarketMetaInput;
  book: BookSnapshot | null;
  ticker: TickerPrices | null;
  venue_order_cap: number | null;
  /**
   * The maker fee THIS account pays on the venue, a fraction ("0.00004" = 0.4 bps; negative for a
   * rebate), from GET /api/venues: Lighter's comes from the account tier. null = not known without
   * API keys, which the preview warns about (fees_unknown); never read it as zero. Deliberately not
   * the market listing's maker_fee: Lighter's reads 0 for every tier.
   */
  maker_fee: DecimalString | null;
}

export type IssueSeverity = "error" | "warning";

export type IssueCode =
  | "market_mismatch"
  | "leverage_too_high"
  | "leverage_unchecked"
  | "too_many_rungs"
  | "too_few_rungs"
  | "bins_too_far"
  | "range_too_wide"
  | "price_below_tick"
  | "rung_prices_collide"
  | "rung_below_min_size"
  | "rung_below_min_notional"
  | "max_position_below_total"
  | "venue_order_cap"
  | "take_profit_below_fees"
  | "fees_unknown"
  | "no_price"
  | "price_outside_range"
  | "no_book"
  | "book_too_thin"
  | "exit_slippage_high";

export interface Issue {
  code: IssueCode;
  severity: IssueSeverity;
  field: string;
  rung: number | null;
  message: string;
}

export interface FieldError {
  field: string;
  message: string;
}

export interface RungPreview {
  index: number;
  price: string;
  tp_price: string;
  budget_usd: string;
  size: string;
  notional_usd: string;
  status: "resting" | "waiting";
  below_min_size: boolean;
  below_min_notional: boolean;
}

export interface PreviewLadder {
  rungs: number;
  range_min: string | null;
  range_max: string | null;
  gap_bps: string | null;
  gap_min_bps: string | null;
  gap_max_bps: string | null;
  rest_cap: number | null;
}

export interface PreviewStats {
  avg_cost_if_filled: string | null;
  avg_to_current_price: string | null;
  committed_now_usd: string | null;
  can_rest_now: number;
  resting_now_usd: string;
  waiting_usd: string;
  per_rung_usd_min: string | null;
  per_rung_usd_max: string | null;
  per_rung_size_min: string | null;
  per_rung_size_max: string | null;
  position_if_filled: string | null;
  cost_if_filled_usd: string | null;
  unallocated_usd: string | null;
  avg_entry: string | null;
  exit_price: string | null;
  exit_slippage_bps: string | null;
  engine_assumed_slippage_bps: string;
  book_can_absorb_pct: string | null;
  book_fully_absorbs: boolean | null;
  book_levels: number | null;
  /**
   * One completed buy-then-sell, in bps of the buy price: both maker fees (rounded up), and what
   * the take-profit keeps after them (rounded down). null when the maker fee is unknown, or the
   * ladder stopped.
   */
  round_trip_fee_bps: string | null;
  net_take_profit_bps: string | null;
}

export interface PreviewResult {
  ref_price: string | null;
  in_range: boolean | null;
  ladder: PreviewLadder;
  rungs: RungPreview[];
  stats: PreviewStats;
  issues: Issue[];
  advanced_set_count: number;
  debug: { positions: string[]; weights: string[] };
}

/**
 * The output of buildLadder. Opaque on purpose: the expensive part of a preview (every exp and
 * ln) happens once in buildLadder, and only previewFromLadder reads what is inside, so the editor
 * can re-run the cheap part on every book tick without rebuilding the ladder.
 */
export type Ladder = { readonly __brand: "Ladder" };

/** A gesture on the chart's range overlay; applyRangeEdit turns it into a new config. */
export type RangeEdit =
  | { kind: "min"; chartPrice: number } // the bottom line was dragged to this chart price
  | { kind: "max"; chartPrice: number }
  | { kind: "move"; minChartPrice: number; maxChartPrice: number } // the band was dragged
  | { kind: "step"; edge: "min" | "max"; direction: 1 | -1; big: boolean }; // arrow keys

/** One file of shared/grid-vectors/ (contract §8.1). */
export interface GoldenVector {
  format: 1;
  name: string;
  description: string;
  input: { config: GridConfig; market: MarketContext };
  expected: PreviewResult;
}
