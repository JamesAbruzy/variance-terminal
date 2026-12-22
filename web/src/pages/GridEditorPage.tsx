// /grids/new?venue=<id>&symbol=<sym> (a new grid), /grids/new (pick a market first) and
// /grids/<id> (a saved grid). This page only finds the market and the saved grid; the editor
// itself is src/components/grid/GridEditor.tsx. Loaded lazily (App.tsx): it pulls in the chart.

import { useEffect, useMemo, useState } from "react";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router";
import { useGrid, useMarkets, useVenues } from "../api/queries";
import type { DecimalString, MarketListing, VenueId } from "../api/types";
import { GridEditor } from "../components/grid/GridEditor";
import { PageHeading } from "../components/PagePlaceholder";
import { PageTitle } from "../components/PageTitle";
import { Button } from "../components/ui/Button";
import { SearchBox } from "../components/ui/SearchBox";
import { SectionLabel } from "../components/ui/SectionLabel";
import { MARKET_DATA_VENUE_IDS, marketTypeLabel, matchesSearch } from "../lib/markets";
import { VENUES, venueName } from "../lib/venues";

const BACK = "← Grid trading";
const LOADING_MARKET = "Loading market…";
/** Most markets the picker lists at once; the search narrows it. */
const PICKER_ROWS = 60;

function isVenueId(value: string | null): value is VenueId {
  return value !== null && VENUES.some((v) => v.id === value);
}

/** A one-line state (loading, unknown market, an error) with a link back to the list. */
function EditorNotice({
  message,
  alert = false,
  onRetry,
}: {
  message: string;
  alert?: boolean;
  /** Shows a "Try again" button. */
  onRetry?: () => void;
}) {
  return (
    <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
      <PageTitle title="Grid editor" />
      <p
        role={alert ? "alert" : undefined}
        className={`m-0 text-[12px] ${alert ? "text-danger" : "text-muted"}`}
      >
        {message}
      </p>
      {onRetry ? (
        <div>
          <Button onClick={onRetry}>Try again</Button>
        </div>
      ) : null}
      <Link to="/grids" className="text-[12px] text-primary hover:underline">
        {BACK}
      </Link>
    </section>
  );
}

type MarketLookup =
  | { status: "loading"; message: string }
  | { status: "problem"; message: string; retry?: () => void }
  | {
      status: "ready";
      market: MarketListing;
      venueOrderCap: number | null;
      makerFee: DecimalString | null;
    };

/**
 * The market's metadata (tick, lot, minimums), the venue's order cap and the account's maker fee:
 * the editor needs all three before it can preview anything. Until they are there it says
 * "Loading market…".
 *
 * The order cap and the maker fee come only from the engine's venue list. If that list cannot be
 * loaded the editor does not open: guessing "no cap" would preview more resting orders than
 * Lighter Standard allows (30 per market), and the engine (and the grid runner) would not
 * honour them (D-083); guessing a fee would make the engine check disagree.
 */
function useMarketLookup(venue: VenueId, symbol: string): MarketLookup {
  const markets = useMarkets();
  const venues = useVenues();
  if (markets.isPending || venues.isPending) return { status: "loading", message: LOADING_MARKET };
  if (!markets.data) {
    return {
      status: "problem",
      message: `Could not load markets: ${markets.error?.message ?? "unknown error"}`,
    };
  }
  const market = markets.data.markets.find((m) => m.venue === venue && m.symbol === symbol);
  if (market) {
    if (!venues.data) {
      if (venues.isFetching) return { status: "loading", message: "Loading venue limits…" };
      return {
        status: "problem",
        message: `Could not load venue limits: ${venues.error?.message ?? "unknown error"}`,
        retry: () => void venues.refetch(),
      };
    }
    const info = venues.data.find((v) => v.id === venue);
    if (!info) {
      return {
        status: "problem",
        message: `Could not load venue limits: the engine does not list ${venueName(venue)}.`,
      };
    }
    return {
      status: "ready",
      market,
      venueOrderCap: info.max_open_orders_per_market,
      // Phase 4 (§10.14): the fee of this market's type, the one the engine's Save check and
      // arm check use (a Binance spot grid pays 10 bps on paper, its perps 2). An engine from
      // before Phase 4 sends only the perp value, which it used for every grid then.
      makerFee:
        info.maker_fee_by_type === undefined
          ? info.maker_fee
          : info.maker_fee_by_type[market.market_type],
    };
  }
  const state = markets.data.venues.find((v) => v.id === venue);
  if (state?.state === "loading") return { status: "loading", message: LOADING_MARKET };
  if (state && state.state !== "ready") {
    return {
      status: "problem",
      message: `${venueName(venue)} market data is not available right now${state.error ? `: ${state.error}` : ""}.`,
    };
  }
  return { status: "problem", message: `Unknown market ${symbol} on ${venue}.` };
}

/** /grids/new without a market: choose a venue, search, and pick one. */
function MarketPicker() {
  const markets = useMarkets();
  const [venue, setVenue] = useState<VenueId>(MARKET_DATA_VENUE_IDS[0]!);
  const [search, setSearch] = useState("");
  const found = useMemo(
    () =>
      (markets.data?.markets ?? [])
        .filter((m) => m.venue === venue && matchesSearch(m, search))
        .sort((a, b) => a.symbol.localeCompare(b.symbol)),
    [markets.data, venue, search],
  );
  return (
    <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
      <PageTitle title="New grid" />
      <PageHeading
        title="New grid"
        tip="Pick the market the grid trades; its tick, lot and minimum order sizes shape the ladder."
        description="Choose a venue and a market. Saving a grid stores its settings; switch it on in the grid list to run it."
      />
      <div className="flex flex-wrap items-center gap-2">
        <label className="inline-flex items-center gap-1 text-[12px]">
          <span className="text-[10px] font-semibold tracking-[.06em] text-muted uppercase">
            Venue
          </span>
          <select
            value={venue}
            onChange={(e) => setVenue(e.target.value as VenueId)}
            className="h-6 rounded border border-input-border bg-bg px-1 text-[12px]"
          >
            {MARKET_DATA_VENUE_IDS.map((id) => (
              <option key={id} value={id}>
                {venueName(id)}
              </option>
            ))}
          </select>
        </label>
        <SearchBox
          value={search}
          onChange={setSearch}
          label="Search symbol"
          placeholder="search symbol…"
        />
        <Link to="/grids" className="ml-auto text-[12px] text-primary hover:underline">
          {BACK}
        </Link>
      </div>
      <SectionLabel as="h2" tip="Click a market to open the grid editor on it.">
        Markets
      </SectionLabel>
      {markets.isPending ? (
        <p className="m-0 text-[12px] text-muted">Loading markets…</p>
      ) : markets.isError && !markets.data ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          Could not load markets: {markets.error.message}
        </p>
      ) : found.length === 0 ? (
        <p className="m-0 text-[12px] text-muted">No market matches.</p>
      ) : (
        <ul className="m-0 grid list-none grid-cols-2 gap-1 p-0 sm:grid-cols-3 lg:grid-cols-5">
          {found.slice(0, PICKER_ROWS).map((m) => (
            <li key={m.symbol}>
              <Link
                to={`/grids/new?${new URLSearchParams({ venue: m.venue, symbol: m.symbol }).toString()}`}
                className="flex items-center justify-between gap-2 rounded border border-border px-2 py-1 text-[12px] hover:border-primary"
              >
                <span className="num font-semibold">{m.symbol}</span>
                <span className="text-[11px] text-muted">
                  {marketTypeLabel(m.market_type, m.quote)}
                </span>
              </Link>
            </li>
          ))}
        </ul>
      )}
      {found.length > PICKER_ROWS ? (
        <p className="m-0 text-[11px] text-muted">
          Showing {PICKER_ROWS} of {found.length} markets. Narrow the search to see more.
        </p>
      ) : null}
    </section>
  );
}

/** A new grid on one market. */
function NewGrid({ venue, symbol }: { venue: VenueId; symbol: string }) {
  const lookup = useMarketLookup(venue, symbol);
  if (lookup.status === "loading") return <EditorNotice message={lookup.message} />;
  if (lookup.status === "problem") {
    return <EditorNotice message={lookup.message} alert onRetry={lookup.retry} />;
  }
  return (
    <GridEditor
      // Keyed by market: another market starts a fresh editor with nothing carried over.
      key={`new|${venue}|${symbol}`}
      meta={lookup.market}
      saved={null}
      venueOrderCap={lookup.venueOrderCap}
      makerFee={lookup.makerFee}
      justSaved={false}
      reload={async () => undefined}
    />
  );
}

/** A saved grid, once both the grid and its market are known. */
function EditGrid({ id }: { id: number }) {
  const grid = useGrid(id);
  const location = useLocation();
  const navigate = useNavigate();
  // Set by the editor when it just created this grid (so the "Saved." line survives the move).
  // Read once: the editor keeps it, and the history entry is cleared so a reload does not
  // announce the save again.
  const [justSaved] = useState(
    () => (location.state as { justSaved?: boolean } | null)?.justSaved === true,
  );
  useEffect(() => {
    if ((location.state as { justSaved?: boolean } | null)?.justSaved) {
      navigate(`${location.pathname}${location.search}`, { replace: true, state: null });
    }
  }, [location, navigate]);
  if (grid.isPending) return <EditorNotice message="Loading grid…" />;
  if (!grid.data) {
    return <EditorNotice message={grid.error?.message ?? `Grid ${id} does not exist.`} alert />;
  }
  return (
    <EditGridMarket
      key={grid.data.id}
      grid={grid.data}
      justSaved={justSaved}
      reload={async () => (await grid.refetch()).data}
    />
  );
}

function EditGridMarket({
  grid,
  justSaved,
  reload,
}: {
  grid: NonNullable<ReturnType<typeof useGrid>["data"]>;
  justSaved: boolean;
  reload: () => Promise<ReturnType<typeof useGrid>["data"]>;
}) {
  const lookup = useMarketLookup(grid.config.venue, grid.config.symbol);
  if (lookup.status === "loading") return <EditorNotice message={lookup.message} />;
  if (lookup.status === "problem") {
    return <EditorNotice message={lookup.message} alert onRetry={lookup.retry} />;
  }
  return (
    <GridEditor
      meta={lookup.market}
      saved={grid}
      venueOrderCap={lookup.venueOrderCap}
      makerFee={lookup.makerFee}
      justSaved={justSaved}
      reload={reload}
    />
  );
}

export function GridEditorPage() {
  const { gridId } = useParams();
  const [params] = useSearchParams();

  if (gridId !== undefined) {
    // Only plain ids reach the engine; anything else cannot be a grid.
    if (!/^\d{1,9}$/.test(gridId))
      return <EditorNotice message={`Grid ${gridId} does not exist.`} alert />;
    return <EditGrid id={Number(gridId)} />;
  }

  const venue = params.get("venue");
  // Canonical symbols are upper-case; accept a hand-typed "sol-perp" too.
  const symbol = params.get("symbol")?.trim().toUpperCase() ?? "";
  if (venue === null && symbol === "") return <MarketPicker />;
  if (!isVenueId(venue) || symbol === "") {
    return (
      <EditorNotice
        message="This link is missing its venue or symbol, or names a venue this terminal does not know."
        alert
      />
    );
  }
  return <NewGrid venue={venue} symbol={symbol} />;
}
