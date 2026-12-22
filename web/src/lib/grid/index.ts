// The grid library's public face (Phase 3 contract §10). The rest of the app imports grid code
// from here only, never from the files behind it, so their split can change freely.
//
// What lives where:
//   types.ts     the shapes (GridConfig, PreviewResult, ...)
//   decimal.ts   GD (the 50-digit decimal type) and printing helpers
//   defaults.ts  limits, defaults, the advanced fields, a new grid's config
//   draft.ts     validateDraft, advancedSetCount, configsEqual
//   preview.ts   the grid maths: buildLadder, previewFromLadder, previewGrid
//   prices.ts    rounding to the price step; the range presets
//   bins.ts      bin ladders (Meteora-DLMM-style bins)
//   edit.ts      chart gestures, grid type and spacing switches

export type {
  Agreement,
  BookSnapshot,
  CapitalShape,
  DynamicMode,
  FieldError,
  GoldenVector,
  GridAdaptation,
  GridBins,
  GridCapital,
  GridConfig,
  GridDynamic,
  GridLadder,
  GridRange,
  GridRisk,
  GridSignals,
  GridType,
  IndicatorKind,
  Issue,
  IssueCode,
  IssueSeverity,
  Ladder,
  MarketContext,
  MarketMetaInput,
  PreviewLadder,
  PreviewResult,
  PreviewStats,
  RangeEdit,
  RungPreview,
  SignalIndicator,
  SpacingMode,
  TickerPrices,
  WhenNotBullish,
} from "./types";

export { GD, canon, isPlainPositiveDecimal, roundForDisplay } from "./decimal";

export {
  ADVANCED_FIELDS,
  BOOK_DEPTH_MAX,
  DEFAULT_ADAPTATION,
  DEFAULT_DYNAMIC,
  DEFAULT_RISK,
  DEFAULT_SIGNALS,
  ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS,
  GRID_LIMITS,
  MAX_RANGE_RATIO,
  MAX_RUNGS,
  MIN_RUNGS,
  defaultGridConfig,
  defaultIndicator,
} from "./defaults";

export { advancedSetCount, configsEqual, validateDraft } from "./draft";

export {
  blockingIssues,
  buildLadder,
  previewFromLadder,
  previewGrid,
  referencePrice,
} from "./preview";

export { pctFrom, priceFromChart, rangePreset } from "./prices";

export { addEdgeBin, binPrice, binsFromRange, nearestBin, removeEdgeBin, shiftBins } from "./bins";

export { applyRangeEdit, convertGridType, switchSpacing } from "./edit";
