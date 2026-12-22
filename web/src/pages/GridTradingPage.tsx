import { memo, useId, useMemo, useState, type ReactNode } from "react";
import { Link } from "react-router";
import { ApiError } from "../api/client";
import {
  useDisableGrid,
  useEnableGrid,
  useGrids,
  useMarkets,
  useTickersSnapshot,
} from "../api/queries";
import type {
  GridEnableOut,
  GridOut,
  GridRuntimeSummary,
  GridStatus,
  MarketListing,
  MarketTicker,
  VenueId,
} from "../api/types";
import { GridPageBanners } from "../components/engine/EngineBanners";
import {
  ArmPanel,
  DiscordPanel,
  ParkFarExitsPanel,
  RearmPanel,
} from "../components/engine/EnginePanels";
import { RefusalText } from "../components/engine/RefusalText";
import { EngineStatusStrip } from "../components/EngineStatusStrip";
import {
  AdoptPositionDialog,
  CancelGridDialog,
  DeleteGridDialog,
  SwitchOffDialog,
} from "../components/grid/GridDialogs";
import { GridStatusLegend } from "../components/grid/GridStatusLegend";
import { GridStatusPill } from "../components/grid/GridStatusPill";
import { HeartbeatLine } from "../components/HeartbeatLine";
import { DifferentCoinTag } from "../components/market/DifferentCoinTag";
import { PageHeading } from "../components/PagePlaceholder";
import { Button } from "../components/ui/Button";
import { FilterChips } from "../components/ui/FilterChips";
import { InfoTip } from "../components/ui/InfoTip";
import { SearchBox } from "../components/ui/SearchBox";
import { SectionLabel } from "../components/ui/SectionLabel";
import { TabList } from "../components/ui/Tabs";
import { Toggle } from "../components/ui/Toggle";
import { tabDomId, tabPanelDomId } from "../components/ui/tabIds";
import { DASH, formatUsd } from "../lib/format";
import { previewGrid, validateDraft } from "../lib/grid";
import {
  EST_FUNDING_TIP,
  estFundingText,
  inventoryText,
  isZeroDecimal,
  liveGrid,
  openText,
  realisedText,
  runtimeRangeText,
  type LiveGrid,
} from "../lib/gridRuntime";
import { displayPrice, gridTypeText } from "../lib/gridUi";
import {
  MAX_MARKET_ROWS,
  allVenuesDisabled,
  chartPath,
  compareByVolume,
  countMarkets,
  formatMarketPrice,
  joinTickers,
  marketCountsSummary,
  marketTypeLabel,
  matchesSearch,
  maxRowsNote,
  tickerKey,
  type MarketCounts,
} from "../lib/markets";
import { useFeedGreen, useLeaseHeld } from "../lib/useEngineView";
import { VENUES, venueName } from "../lib/venues";
import { useEngineStore } from "../store/engine";

type Tab = "running" | "all" | "spot" | "perp";
type MarketTab = Exclude<Tab, "running">;

/**
 * The tabs, each with its count once it is known (no number before that, rather than a
 * misleading "(0)"). Running grids lists every saved grid, switched on or not.
 */
function gridTabs(counts: MarketCounts | null, grids: number | null): { id: Tab; label: string }[] {
  const withCount = (label: string, n: number | null | undefined) =>
    n === null || n === undefined ? label : `${label} (${n})`;
  return [
    { id: "running", label: withCount("Running grids", grids) },
    { id: "all", label: withCount("All markets", counts?.total) },
    { id: "spot", label: withCount("Spot", counts?.spot) },
    { id: "perp", label: withCount("Perpetual", counts?.perp) },
  ];
}

/** Table columns in order; the last, unlabeled one holds Edit / Cancel / Delete. */
const GRID_COLUMNS = [
  "ON",
  "SYMBOL",
  "VENUE",
  "ACCOUNT",
  "TYPE",
  "LEV",
  "GRID",
  "MID",
  "24H VOL",
  "RANGE",
  "LEVELS",
  "OPEN",
  "INVENTORY",
  "CYCLES",
  "REALISED",
  "REGIME",
  "SIGNAL",
  "STATUS",
] as const;
type Column = (typeof GRID_COLUMNS)[number];

// Numeric columns are right-aligned like the reference, so digits line up.
const RIGHT_ALIGNED = new Set<string>([
  "MID",
  "24H VOL",
  "RANGE",
  "LEVELS",
  "OPEN",
  "INVENTORY",
  "CYCLES",
  "REALISED",
]);

/** Columns a bare market row fills in; every other column shows "—" until a grid exists. */
const MARKET_FILLED = new Set<string>(["SYMBOL", "VENUE", "TYPE", "MID", "24H VOL"]);

export const RUNNING_EMPTY = "No grids yet. Pick a market under All markets, or press New grid.";

export const ON_TIP =
  "Switches the grid on: it rests orders while the engine is armed. Switching it off cancels its open orders; its position stays.";
export const CANCEL_TIP = "Switches the grid off and cancels its open orders; its position stays.";
export const DELETE_BLOCKED_TIP =
  "Switch the grid off first: a grid that is on or still has open orders cannot be deleted.";
export const EDIT_RUNNING_TITLE = "Running: saving applies the changes at once.";
export const ADOPT_TIP =
  "The venue holds a different position than this grid's records: take the venue's position over, so the grid's bids can resume.";
const LEASE_TOGGLE_TIP =
  "This engine does not hold the trading lease, so grids cannot be switched on or off here.";

const VENUE_OPTIONS = [
  { id: "all" as const, label: "All" },
  ...VENUES.map((v) => ({ id: v.id, label: v.name })),
];

function cellAlign(col: string): string {
  return RIGHT_ALIGNED.has(col) ? "text-right" : col === "ON" ? "text-left" : "text-center";
}

/** The editor for a new grid on one market. */
function newGridPath(venue: VenueId, symbol: string): string {
  return `/grids/new?${new URLSearchParams({ venue, symbol }).toString()}`;
}

/** One full-width message row (empty state, loading, error), readable while the table scrolls. */
function MessageRow({ children, alert = false }: { children: string; alert?: boolean }) {
  return (
    <tr className="border-t border-border">
      {/* Left-aligned and sticky: centred across the ~950px table, the message would sit past
          the visible edge of the scroller on narrower windows. */}
      <td
        colSpan={GRID_COLUMNS.length + 1}
        className={`h-9 px-2 text-left ${alert ? "text-danger" : "text-muted"}`}
      >
        <span role={alert ? "alert" : undefined} className="sticky left-2 inline-block">
          {children}
        </span>
      </td>
    </tr>
  );
}

function SymbolCell({
  venue,
  symbol,
  market,
}: {
  venue: VenueId;
  symbol: string;
  market: MarketListing | undefined;
}) {
  return (
    <span className="inline-flex items-center whitespace-nowrap">
      <Link
        to={chartPath(venue, symbol)}
        title={`Open the ${symbol} chart on ${venueName(venue)}`}
        className="num font-semibold text-text hover:text-primary hover:underline"
      >
        {symbol}
      </Link>
      {market?.asset_note ? (
        // Binance's PRL is not the owner's PRL (Lighter's): same tag as on Market Overview.
        <DifferentCoinTag note={market.asset_note} venue={venue} symbol={symbol} />
      ) : null}
    </span>
  );
}

/**
 * RANGE and LEVELS of a saved grid. Static and dynamic grids with auto spacing say both in their
 * config; a bin grid or a manual-spacing grid derives them from its ladder, which needs the
 * market's tick and lot (so "—" until the market list has loaded). A running grid's RANGE comes
 * from its runtime instead (a dynamic grid's range moves), see GridRow.
 */
function gridShape(
  grid: GridOut,
  market: MarketListing | undefined,
): { range: string; levels: string } {
  const { config } = grid;
  const tick = market?.tick_size;
  let range = DASH;
  if (config.range) {
    range = `${displayPrice(config.range.min_price, tick)}–${displayPrice(config.range.max_price, tick)}`;
  }
  let levels =
    config.ladder.spacing === "auto" && config.ladder.rungs !== null
      ? String(config.ladder.rungs)
      : DASH;
  const needsLadder = config.grid_type === "bin" || config.ladder.spacing === "manual";
  if (needsLadder && market && validateDraft(config).length === 0) {
    try {
      const preview = previewGrid(config, {
        meta: market,
        book: null,
        ticker: null,
        venue_order_cap: null,
        // Only the rung prices and count are read here; neither depends on the fee.
        maker_fee: null,
      });
      const first = preview.rungs[0];
      const last = preview.rungs[preview.rungs.length - 1];
      // A bin grid's range is its first and last rung's price (tick-rounded bids), the prices
      // it really trades; its raw bin edges carry 30 significant digits.
      if (config.grid_type === "bin" && first && last) {
        range = `${displayPrice(first.price, tick)}–${displayPrice(last.price, tick)}`;
      }
      levels = preview.ladder.rungs > 0 ? String(preview.ladder.rungs) : DASH;
    } catch {
      // A config the maths cannot read (it was validated on save, so this should not happen).
    }
  }
  return { range, levels };
}

/** Which dialog the page shows, and for which grid. */
type Dialog =
  | { kind: "switch-off"; grid: GridOut; runtime: GridRuntimeSummary }
  | { kind: "cancel"; grid: GridOut; runtime: GridRuntimeSummary }
  | { kind: "delete"; grid: GridOut }
  | { kind: "adopt"; grid: GridOut };

/** REALISED: the realised PnL, and a small "est. funding" line when there is an estimate. */
function RealisedCell({ runtime, gridId }: { runtime: GridRuntimeSummary; gridId: number }) {
  const est = estFundingText(runtime);
  return (
    <span className="inline-flex flex-col items-end leading-tight">
      <span>{realisedText(runtime)}</span>
      {est ? (
        <span className="inline-flex items-center gap-0.5 text-[10px] text-muted">
          {est}
          <InfoTip text={EST_FUNDING_TIP} label={`About grid ${gridId}'s estimated funding`} />
        </span>
      ) : null}
    </span>
  );
}

/** STATUS: the pill, and the engine's reason for it as an ⓘ (reachable by keyboard and touch). */
function StatusCell({
  status,
  reason,
  gridId,
}: {
  status: GridStatus;
  reason: string | null;
  gridId: number;
}) {
  return (
    <span className="inline-flex items-center gap-0.5">
      <GridStatusPill status={status} />
      {reason ? <InfoTip text={reason} label={`Why grid ${gridId} is ${status}`} /> : null}
    </span>
  );
}

/** The warnings an enable answer carried, as plain sentences (anything else is dropped). */
function enableWarnings(answer: GridEnableOut): string[] {
  return Array.isArray(answer.warnings)
    ? answer.warnings.filter((w): w is string => typeof w === "string" && w.trim() !== "")
    : [];
}

/**
 * One saved grid as a table row, with its live figures, and lines under it for a refusal of its
 * ON switch and for the warnings of the last switch-on.
 */
function GridRowView({
  grid,
  live,
  market,
  ticker,
  shape,
  leaseHeld,
  onDialog,
}: {
  grid: GridOut;
  live: LiveGrid;
  market: MarketListing | undefined;
  ticker: MarketTicker | undefined;
  shape: { range: string; levels: string };
  /** false = another engine holds the trading lease: the ON switch is disabled. */
  leaseHeld: boolean | null;
  onDialog: (dialog: Dialog) => void;
}) {
  const { config } = grid;
  const rt = live.runtime;
  const name = `${config.symbol} grid on ${venueName(config.venue)}`;
  const cancelHintId = useId();
  const deleteHintId = useId();
  const enable = useEnableGrid();
  const disable = useDisableGrid();
  // A refusal of this row's ON switch (409 grid_cannot_start, live mode, no lease …), shown in a
  // line under the row until the next try.
  const [refusal, setRefusal] = useState<unknown>(null);
  // The warnings of the last successful switch-on (leverage not simulated, a paper fee below the
  // base tier …), shown under the row until dismissed, the next switch, or the grid goes off.
  const [warnings, setWarnings] = useState<string[]>([]);
  const shownWarnings = live.enabled ? warnings : [];
  // The engine's 409 grid_stop_would_fire: the settings saved while the grid was off would fire
  // its stop loss the moment it switches on (selling what it holds at market). The row asks;
  // only "Switch on anyway" sends confirm_stop=true.
  const [stopAsk, setStopAsk] = useState<string | null>(null);

  const hasOrders = rt.open_orders > 0;
  const hasInventory = !isZeroDecimal(rt.inventory_size);
  const busy = enable.isPending || disable.isPending;
  const toggleDisabled = busy || leaseHeld === false;

  const switchOn = (confirmStop: boolean) => {
    setRefusal(null);
    setWarnings([]);
    setStopAsk(null);
    enable.mutate(
      { id: grid.id, confirmStop },
      {
        onError: (err) => {
          if (!confirmStop && err instanceof ApiError && err.code === "grid_stop_would_fire") {
            setStopAsk(err.message);
            return;
          }
          setRefusal(err);
        },
        onSuccess: (answer) => setWarnings(enableWarnings(answer)),
      },
    );
  };

  const onToggle = (on: boolean) => {
    setRefusal(null);
    setWarnings([]);
    setStopAsk(null);
    if (on) {
      switchOn(false);
    } else if (hasOrders || hasInventory) {
      // Orders get cancelled and a position stays: ask first.
      onDialog({ kind: "switch-off", grid, runtime: rt });
    } else {
      disable.mutate(grid.id, { onError: setRefusal });
    }
  };

  const values: Record<Column, ReactNode> = {
    ON: (
      <span
        className="inline-flex items-center gap-1"
        title={leaseHeld === false ? LEASE_TOGGLE_TIP : undefined}
      >
        <Toggle
          checked={live.enabled}
          disabled={toggleDisabled}
          label={`Switch on the ${name}`}
          onChange={onToggle}
        />
        <InfoTip text={ON_TIP} label={`About switching on grid ${grid.id}`} />
      </span>
    ),
    SYMBOL: <SymbolCell venue={config.venue} symbol={config.symbol} market={market} />,
    VENUE: venueName(config.venue),
    ACCOUNT: config.account,
    TYPE: config.market_type,
    LEV: config.market_type === "perp" ? `${config.leverage}x` : DASH,
    GRID: gridTypeText(config, rt.rebalance_count),
    MID: formatMarketPrice(ticker?.mid ?? null, market),
    "24H VOL": formatUsd(ticker?.volume_24h_quote ?? null, { compact: true }),
    // A running grid's own range (a dynamic grid's moves); the saved one otherwise.
    RANGE: runtimeRangeText(rt, market?.tick_size) ?? shape.range,
    LEVELS: shape.levels,
    OPEN: openText(rt),
    INVENTORY: inventoryText(rt),
    CYCLES: String(rt.cycles),
    REALISED: <RealisedCell runtime={rt} gridId={grid.id} />,
    // Regimes and signals are stored but not acted on until Phase 9.
    REGIME: DASH,
    SIGNAL: config.signals.indicators.length === 0 ? "off" : DASH,
    STATUS: <StatusCell status={live.status} reason={rt.status_reason} gridId={grid.id} />,
  };
  const deleteBlocked = live.enabled || hasOrders;
  return (
    <>
      <tr data-testid="grid-row" data-grid-id={grid.id} className="h-7 border-t border-border">
        {GRID_COLUMNS.map((col) => (
          <td
            key={col}
            className={`px-2 whitespace-nowrap ${cellAlign(col)} ${
              RIGHT_ALIGNED.has(col) || col === "LEV" ? "num" : ""
            } ${col === "REGIME" || values[col] === DASH ? "text-muted" : ""}`}
          >
            {values[col]}
          </td>
        ))}
        <td className="px-2 whitespace-nowrap">
          {/* Compact buttons (h-5), like the reference, so the wide table still fits. */}
          <span className="inline-flex items-center gap-1">
            <Link
              to={`/grids/${grid.id}`}
              aria-label={`Edit the ${name}`}
              title={live.enabled ? EDIT_RUNNING_TITLE : undefined}
              className="inline-flex h-5 items-center rounded border border-border bg-bg px-1.5 text-[11px] font-medium hover:bg-panel"
            >
              Edit
            </Link>
            {/* A disabled button shows no tooltip in some browsers: the title sits on a wrapper,
                and screen readers get the same sentence as the button's description. */}
            <span title={CANCEL_TIP}>
              <Button
                disabled={!(live.enabled || hasOrders)}
                aria-describedby={cancelHintId}
                aria-label={`Cancel the ${name}'s orders`}
                size="sm"
                onClick={() => onDialog({ kind: "cancel", grid, runtime: rt })}
              >
                Cancel
              </Button>
              <span id={cancelHintId} className="sr-only">
                {CANCEL_TIP}
              </span>
            </span>
            {live.status === "reconcile_mismatch" ? (
              // Only offered while a reconciliation mismatch pauses the grid; the engine checks
              // that it is a position mismatch and refuses otherwise.
              <Button
                size="sm"
                title={ADOPT_TIP}
                aria-label={`Adopt the account's position into the ${name}`}
                onClick={() => onDialog({ kind: "adopt", grid })}
              >
                Adopt
              </Button>
            ) : null}
            <span title={deleteBlocked ? DELETE_BLOCKED_TIP : undefined}>
              <Button
                variant="danger"
                size="sm"
                disabled={deleteBlocked}
                aria-describedby={deleteBlocked ? deleteHintId : undefined}
                aria-label={`Delete the ${name}`}
                onClick={() => onDialog({ kind: "delete", grid })}
              >
                Delete
              </Button>
              {deleteBlocked ? (
                <span id={deleteHintId} className="sr-only">
                  {DELETE_BLOCKED_TIP}
                </span>
              ) : null}
            </span>
          </span>
        </td>
      </tr>
      {stopAsk !== null && !live.enabled ? (
        <tr data-testid="grid-row-stop-ask" className="border-t border-border bg-danger/5">
          <td colSpan={GRID_COLUMNS.length + 1} className="px-2 py-1 text-left">
            <span className="sticky left-2 inline-flex max-w-[60rem] items-start gap-2">
              <p role="alert" className="m-0 text-[12px] font-medium text-danger">
                {stopAsk}
              </p>
              <Button
                variant="danger"
                size="sm"
                disabled={busy}
                onClick={() => switchOn(true)}
                aria-label={`Switch on the ${name} anyway: its stop loss fires at once`}
              >
                {enable.isPending ? "Switching on…" : "Switch on anyway"}
              </Button>
              <Button size="sm" onClick={() => setStopAsk(null)}>
                Keep it off
              </Button>
            </span>
          </td>
        </tr>
      ) : null}
      {refusal ? (
        <tr data-testid="grid-row-refusal" className="border-t border-border bg-danger/5">
          <td colSpan={GRID_COLUMNS.length + 1} className="px-2 py-1 text-left">
            <span className="sticky left-2 inline-flex max-w-[60rem] items-start gap-2">
              <RefusalText error={refusal} />
              <Button variant="ghost" size="sm" onClick={() => setRefusal(null)}>
                Dismiss
              </Button>
            </span>
          </td>
        </tr>
      ) : null}
      {shownWarnings.length > 0 ? (
        <tr data-testid="grid-row-warnings" className="border-t border-border bg-warn/5">
          <td colSpan={GRID_COLUMNS.length + 1} className="px-2 py-1 text-left">
            <span className="sticky left-2 inline-flex max-w-[60rem] items-start gap-2">
              <div role="status" className="text-[12px] text-warn">
                <p className="m-0 font-medium">{`Grid ${grid.id} is on, with warnings:`}</p>
                <ul className="m-0 list-disc pl-5">
                  {shownWarnings.map((w) => (
                    <li key={w}>{w}</li>
                  ))}
                </ul>
              </div>
              <Button variant="ghost" size="sm" onClick={() => setWarnings([])}>
                Dismiss
              </Button>
            </span>
          </td>
        </tr>
      ) : null}
    </>
  );
}

/** Two LiveGrid views show the same thing (liveGrid builds a new object on every render). */
function sameLive(a: LiveGrid, b: LiveGrid): boolean {
  return (
    a.enabled === b.enabled &&
    a.status === b.status &&
    a.runtime === b.runtime &&
    a.source === b.source
  );
}

/**
 * GridRowView, redrawn only when something it shows changed. The runtime objects keep their
 * identity between polls when nothing changed (React Query's structural sharing) and between
 * pushes of other grids, so an unchanged row is skipped.
 */
const GridRow = memo(
  GridRowView,
  (prev, next) =>
    prev.grid === next.grid &&
    sameLive(prev.live, next.live) &&
    prev.market === next.market &&
    prev.ticker === next.ticker &&
    prev.shape === next.shape &&
    prev.leaseHeld === next.leaseHeld &&
    prev.onDialog === next.onDialog,
);

/**
 * A market with no grid yet: its market columns, "—" elsewhere, and a New grid link. Memoised:
 * up to 200 of them, redrawn only when their market or ticker changed.
 */
const MarketRow = memo(function MarketRow({
  market,
  ticker,
}: {
  market: MarketListing;
  ticker: MarketTicker | undefined;
}) {
  const values: Record<string, ReactNode> = {
    SYMBOL: <SymbolCell venue={market.venue} symbol={market.symbol} market={market} />,
    VENUE: venueName(market.venue),
    TYPE: marketTypeLabel(market.market_type, market.quote),
    MID: formatMarketPrice(ticker?.mid ?? null, market),
    "24H VOL": formatUsd(ticker?.volume_24h_quote ?? null, { compact: true }),
  };
  return (
    <tr className="h-7 border-t border-border">
      {GRID_COLUMNS.map((col) => (
        <td
          key={col}
          className={`px-2 whitespace-nowrap ${cellAlign(col)} ${
            RIGHT_ALIGNED.has(col) ? "num" : ""
          } ${MARKET_FILLED.has(col) ? "" : "text-muted"}`}
        >
          {MARKET_FILLED.has(col) ? values[col] : DASH}
        </td>
      ))}
      <td className="px-2 whitespace-nowrap">
        <Link
          to={newGridPath(market.venue, market.symbol)}
          aria-label={`New grid on ${market.symbol}, ${venueName(market.venue)}`}
          className="text-[11px] text-primary hover:underline"
        >
          New grid
        </Link>
      </td>
    </tr>
  );
});

interface RowFilters {
  venue: VenueId | "all";
  search: string;
}

/** Does a grid pass the venue filter and the search (symbol, base or venue symbol)? */
function gridMatches(grid: GridOut, market: MarketListing | undefined, f: RowFilters): boolean {
  if (f.venue !== "all" && grid.config.venue !== f.venue) return false;
  if (market) return matchesSearch(market, f.search);
  const needle = f.search.trim().toLowerCase();
  return needle === "" || grid.config.symbol.toLowerCase().includes(needle);
}

/**
 * The table body for the selected tab:
 * - Running grids: every saved grid, with its live figures;
 * - All markets / Spot / Perpetual: the engine's markets, highest volume first, where a market
 *   with saved grids shows one row per grid instead of its bare market row.
 * At most MAX_MARKET_ROWS rows.
 */
function TableRows({
  tab,
  filters,
  onDialog,
}: {
  tab: Tab;
  filters: RowFilters;
  onDialog: (dialog: Dialog) => void;
}) {
  const grids = useGrids();
  const markets = useMarkets();
  const tickers = useTickersSnapshot(true);
  // The pushed grid figures, used while the feed is green (§12.1). No per-second clock here:
  // useFeedGreen and useLeaseHeld re-render this table only when their answer changes, so its
  // up to 200 rows are not redrawn every second (Phase 4 review).
  const feedGreen = useFeedGreen();
  const leaseHeld = useLeaseHeld(feedGreen);
  const pushed = useEngineStore((s) => s.gridsRuntime);

  const listings = useMemo(
    () => new Map((markets.data?.markets ?? []).map((m) => [tickerKey(m.venue, m.symbol), m])),
    [markets.data],
  );
  const tickerOf = useMemo(() => {
    const map = new Map(
      (tickers.data?.tickers ?? []).map((t) => [tickerKey(t.venue, t.symbol), t]),
    );
    return (venue: VenueId, symbol: string) => map.get(tickerKey(venue, symbol));
  }, [tickers.data]);
  // RANGE and LEVELS may run the grid maths (bin and manual-spacing grids): once per grid and
  // market list, not on every price poll.
  const shapes = useMemo(() => {
    const out = new Map<number, { range: string; levels: string }>();
    for (const grid of grids.data?.grids ?? []) {
      out.set(
        grid.id,
        gridShape(grid, listings.get(tickerKey(grid.config.venue, grid.config.symbol))),
      );
    }
    return out;
  }, [grids.data, listings]);
  const sortedMarkets = useMemo(
    () => joinTickers(markets.data?.markets ?? [], tickers.data?.tickers).sort(compareByVolume),
    [markets.data, tickers.data],
  );

  const gridRow = (grid: GridOut) => {
    const key = tickerKey(grid.config.venue, grid.config.symbol);
    return (
      <GridRow
        key={`g${grid.id}`}
        grid={grid}
        live={liveGrid(grid, pushed?.byId[grid.id], feedGreen, {
          restReceivedAt: grids.dataUpdatedAt,
          pushReceivedAt: pushed?.receivedAt ?? null,
        })}
        market={listings.get(key)}
        ticker={tickerOf(grid.config.venue, grid.config.symbol)}
        shape={shapes.get(grid.id) ?? { range: DASH, levels: DASH }}
        leaseHeld={leaseHeld}
        onDialog={onDialog}
      />
    );
  };

  if (tab === "running") {
    if (grids.isPending) return <MessageRow>Loading grids…</MessageRow>;
    if (grids.isError && !grids.data) {
      return <MessageRow alert>{`Could not load grids: ${grids.error.message}`}</MessageRow>;
    }
    const all = grids.data?.grids ?? [];
    const shown = all.filter((g) =>
      gridMatches(g, listings.get(tickerKey(g.config.venue, g.config.symbol)), filters),
    );
    if (all.length === 0) return <MessageRow>{RUNNING_EMPTY}</MessageRow>;
    if (shown.length === 0) return <MessageRow>No grid matches these filters.</MessageRow>;
    return (
      <>
        {grids.isError ? (
          // The grids polled before are still shown, but say that they may be out of date.
          <MessageRow alert>{`Could not refresh grids: ${grids.error.message}`}</MessageRow>
        ) : null}
        {shown.map(gridRow)}
      </>
    );
  }

  const marketTab: MarketTab = tab;
  if (markets.isPending) return <MessageRow>Loading markets…</MessageRow>;
  if (markets.isError) {
    return <MessageRow alert>{`Could not load markets: ${markets.error.message}`}</MessageRow>;
  }
  if (allVenuesDisabled(markets.data.venues)) {
    return (
      <MessageRow>
        Market data is switched off on the engine (MARKET_DATA_ENABLED=false).
      </MessageRow>
    );
  }

  // Saved grids by market, so a market with grids shows them instead of its bare row.
  const gridsByMarket = new Map<string, GridOut[]>();
  for (const grid of grids.data?.grids ?? []) {
    const key = tickerKey(grid.config.venue, grid.config.symbol);
    gridsByMarket.set(key, [...(gridsByMarket.get(key) ?? []), grid]);
  }
  const rows: ReactNode[] = [];
  for (const { market, ticker } of sortedMarkets) {
    if (marketTab !== "all" && market.market_type !== marketTab) continue;
    if (filters.venue !== "all" && market.venue !== filters.venue) continue;
    if (!matchesSearch(market, filters.search)) continue;
    const ofMarket = gridsByMarket.get(tickerKey(market.venue, market.symbol));
    if (ofMarket) rows.push(...ofMarket.map(gridRow));
    else
      rows.push(
        <MarketRow key={tickerKey(market.venue, market.symbol)} market={market} ticker={ticker} />,
      );
  }
  if (rows.length === 0) {
    return (
      <MessageRow>
        {markets.data.markets.length === 0
          ? "No markets yet: the venues may still be loading them. This list updates by itself."
          : "No market matches these filters."}
      </MessageRow>
    );
  }
  return (
    <>
      {rows.slice(0, MAX_MARKET_ROWS)}
      {rows.length > MAX_MARKET_ROWS ? <MessageRow>{maxRowsNote(rows.length)}</MessageRow> : null}
    </>
  );
}

export function GridTradingPage() {
  const [tab, setTab] = useState<Tab>("running");
  const [venueFilter, setVenueFilter] = useState<VenueId | "all">("all");
  const [search, setSearch] = useState("");
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const tabsId = useId();
  // The same cached lists the table shows (one request each), for the counts on the tabs.
  const markets = useMarkets();
  const grids = useGrids();
  const counts = useMemo(
    () => (markets.data ? countMarkets(markets.data.markets) : null),
    [markets.data],
  );
  const closeDialog = () => setDialog(null);

  return (
    <div className="flex flex-col gap-2">
      <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
        <PageHeading
          title="Grid trading"
          tip="A grid rests buy orders on a ladder of prices and sells each fill a little higher."
          description="Long-only ladders per venue, perp or spot. Each rung rests a bid and, once filled, sells it back a few bps higher. Every grid runs on its own account so its positions never mix with the arbitrage strategies."
        />
        <EngineStatusStrip />
        <HeartbeatLine />
      </section>

      {/* Lease, halted paper venues, orders resting from before a restart (most serious first). */}
      <GridPageBanners />

      <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
        <div className="flex flex-wrap items-center gap-2">
          <SectionLabel tip="Your grids, and the markets you can start a grid on.">
            Markets &amp; grids
          </SectionLabel>
          {counts && counts.total > 0 ? (
            <span
              data-testid="market-counts"
              className="num ml-auto text-[10px] font-semibold tracking-[.06em] text-muted uppercase"
            >
              {marketCountsSummary(counts)}
            </span>
          ) : null}
        </div>

        {/* Tabs + venue filter + search, on one wrapping row like the reference. */}
        <div className="flex flex-wrap items-center gap-2">
          <TabList
            tabs={gridTabs(counts, grids.data ? grids.data.grids.length : null)}
            selected={tab}
            onSelect={setTab}
            label="Grid list view"
            idBase={tabsId}
          />
          <FilterChips
            label="Venue filter"
            options={VENUE_OPTIONS}
            selected={venueFilter}
            onSelect={setVenueFilter}
          />
          <SearchBox
            value={search}
            onChange={setSearch}
            label="Search symbol"
            placeholder="search symbol…"
          />
          <Link
            to="/grids/new"
            className="ml-auto inline-flex h-6 items-center rounded border border-primary-fill bg-primary-fill px-2 text-[12px] font-medium whitespace-nowrap text-white hover:brightness-90"
          >
            New grid
          </Link>
        </div>

        {/* `relative` makes this scroller the containing block of the absolutely positioned
            sr-only "Actions" label; without it that label escapes the scroller and gives the
            whole page a horizontal scrollbar on narrower windows.
            It is also the tab panel the tabs above control. tabIndex={0} lets keyboard users
            reach it and scroll the wide table with the arrow keys. */}
        <div
          role="tabpanel"
          id={tabPanelDomId(tabsId)}
          aria-labelledby={tabDomId(tabsId, tab)}
          tabIndex={0}
          className="relative overflow-x-auto rounded border border-border"
        >
          <table className="w-full border-collapse text-[12px]">
            <thead className="bg-panel">
              <tr>
                {GRID_COLUMNS.map((col) => (
                  <th
                    key={col}
                    scope="col"
                    className={`h-7 px-2 text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted ${cellAlign(col)}`}
                  >
                    {col}
                  </th>
                ))}
                <th scope="col" className="h-7 px-2">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              <TableRows tab={tab} filters={{ venue: venueFilter, search }} onDialog={setDialog} />
            </tbody>
          </table>
        </div>

        <GridStatusLegend />
      </section>

      {/* The engine's controls, below the table like the reference. */}
      <ArmPanel />
      <RearmPanel />
      <DiscordPanel />
      <ParkFarExitsPanel />

      {dialog?.kind === "switch-off" ? (
        <SwitchOffDialog grid={dialog.grid} runtime={dialog.runtime} onClose={closeDialog} />
      ) : null}
      {dialog?.kind === "cancel" ? (
        <CancelGridDialog grid={dialog.grid} runtime={dialog.runtime} onClose={closeDialog} />
      ) : null}
      {dialog?.kind === "delete" ? (
        <DeleteGridDialog grid={dialog.grid} onClose={closeDialog} />
      ) : null}
      {dialog?.kind === "adopt" ? (
        <AdoptPositionDialog grid={dialog.grid} onClose={closeDialog} />
      ) : null}
    </div>
  );
}
