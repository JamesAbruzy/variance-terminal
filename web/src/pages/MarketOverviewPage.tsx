import { useId, useMemo, useState } from "react";
import { useMarkets, useTickersSnapshot, useWatchlist } from "../api/queries";
import type { MarketType, VenueId, WatchlistEntry } from "../api/types";
import { VenueLatencyStrip } from "../components/market/VenueLatencyStrip";
import { MarketTickerTable, type TickerTableRow } from "../components/market/MarketTickerTable";
import { PageHeading } from "../components/PagePlaceholder";
import { FilterChips, type ChipOption } from "../components/ui/FilterChips";
import { SearchBox } from "../components/ui/SearchBox";
import { SectionLabel } from "../components/ui/SectionLabel";
import { TabList } from "../components/ui/Tabs";
import { tabDomId, tabPanelDomId } from "../components/ui/tabIds";
import { useTickerStreams } from "../hooks/useMarketStream";
import {
  MARKET_DATA_VENUE_IDS,
  MAX_MARKET_ROWS,
  allVenuesDisabled,
  compareByVolume,
  joinTickers,
  matchesSearch,
  maxRowsNote,
  tickerKey,
} from "../lib/markets";
import { useEngineView, type EngineView } from "../lib/useEngineView";
import { useNow } from "../lib/useNow";
import { venueName } from "../lib/venues";

type Tab = "watchlist" | "all";
type VenueFilter = VenueId | "all";
type TypeFilter = MarketType | "all";

const VENUE_OPTIONS: ChipOption<VenueFilter>[] = [
  { id: "all", label: "All" },
  ...MARKET_DATA_VENUE_IDS.map((id) => ({ id, label: venueName(id) })),
];

const TYPE_OPTIONS: ChipOption<TypeFilter>[] = [
  { id: "all", label: "All" },
  { id: "perp", label: "Perp" },
  { id: "spot", label: "Spot" },
];

export const MARKETS_SWITCHED_OFF =
  "Market data is switched off on the engine (MARKET_DATA_ENABLED=false), so there are no markets to show.";

/** A one-line state message in the table area (loading, error, switched off). */
function Notice({ children, alert = false }: { children: string; alert?: boolean }) {
  return (
    <div
      role={alert ? "alert" : undefined}
      className={`px-2 py-3 text-[12px] ${alert ? "text-danger" : "text-muted"}`}
    >
      {children}
    </div>
  );
}

/**
 * The owner's default watchlist, in the engine's order, priced live: one `ticker` stream per row
 * (the engine pushes changed rows once a second). Mounted only while its tab is open, so the
 * streams stop when it is not visible.
 */
function WatchlistTable({ venue, view }: { venue: VenueFilter; view: EngineView }) {
  const watchlist = useWatchlist();
  const markets = useMarkets();
  const entries: WatchlistEntry[] = watchlist.data?.entries ?? [];
  const tickers = useTickerStreams(entries);
  // Each row's listing (tick size), so its mid shows at the market's precision.
  const listings = useMemo(
    () => new Map((markets.data?.markets ?? []).map((m) => [tickerKey(m.venue, m.symbol), m])),
    [markets.data],
  );

  if (watchlist.isPending) return <Notice>Loading the watchlist…</Notice>;
  if (watchlist.isError) {
    return <Notice alert>{`Could not load the watchlist: ${watchlist.error.message}`}</Notice>;
  }

  const rows: TickerTableRow[] = entries
    .filter((e) => venue === "all" || e.venue === venue)
    .map((e) => ({
      venue: e.venue,
      symbol: e.symbol,
      marketType: e.market_type,
      quote: e.quote,
      ticker: tickers[tickerKey(e.venue, e.symbol)],
      market: listings.get(tickerKey(e.venue, e.symbol)),
      // Same ticker, different coin (e.g. Lighter's and Binance's PRL): tagged, never compared.
      assetNote: e.asset_note,
    }));
  return (
    <MarketTickerTable
      rows={rows}
      ageOf={view.ageOf}
      emptyMessage={
        entries.length === 0
          ? "No watchlist market is listed yet: the venues may still be loading their markets. This list updates by itself."
          : "No watchlist market on this venue."
      }
    />
  );
}

/**
 * Every market the engine lists, priced from one tickers snapshot polled every 15 s (cheaper
 * than hundreds of streams). Highest 24h volume first; at most MAX_MARKET_ROWS rows.
 */
function AllMarketsTable({
  venue,
  type,
  search,
  view,
}: {
  venue: VenueFilter;
  type: TypeFilter;
  search: string;
  view: EngineView;
}) {
  const markets = useMarkets();
  const tickers = useTickersSnapshot(true);

  const sorted = useMemo(
    () => joinTickers(markets.data?.markets ?? [], tickers.data?.tickers).sort(compareByVolume),
    [markets.data, tickers.data],
  );

  if (markets.isPending) return <Notice>Loading markets…</Notice>;
  if (markets.isError) {
    return <Notice alert>{`Could not load markets: ${markets.error.message}`}</Notice>;
  }

  const filtered = sorted.filter(
    ({ market }) =>
      (venue === "all" || market.venue === venue) &&
      (type === "all" || market.market_type === type) &&
      matchesSearch(market, search),
  );
  const shown = filtered.slice(0, MAX_MARKET_ROWS);
  return (
    <>
      {tickers.isError ? (
        <Notice alert>{`Could not load prices: ${tickers.error.message}`}</Notice>
      ) : null}
      <MarketTickerTable
        rows={shown.map(({ market, ticker }) => ({
          venue: market.venue,
          symbol: market.symbol,
          marketType: market.market_type,
          quote: market.quote,
          ticker,
          market,
          // Binance's PRLUSDT is not the owner's PRL (Lighter's): tagged, never compared (D-075).
          assetNote: market.asset_note,
        }))}
        ageOf={view.ageOf}
        emptyMessage={
          markets.data.markets.length === 0
            ? "No markets yet: the venues may still be loading them. This list updates by itself."
            : "No market matches these filters."
        }
      />
      {filtered.length > MAX_MARKET_ROWS ? (
        <div className="border-t border-border px-2 py-1.5 text-[12px] text-muted">
          {maxRowsNote(filtered.length)}
        </div>
      ) : null}
    </>
  );
}

export function MarketOverviewPage() {
  const now = useNow(1000);
  const view = useEngineView(now);
  const markets = useMarkets();
  const watchlist = useWatchlist();
  const [tab, setTab] = useState<Tab>("watchlist");
  const [venue, setVenue] = useState<VenueFilter>("all");
  const [type, setType] = useState<TypeFilter>("all");
  const [search, setSearch] = useState("");
  const idBase = useId();

  const switchedOff = markets.data ? allVenuesDisabled(markets.data.venues) : false;
  const tabs = [
    { id: "watchlist" as const, label: `Watchlist (${watchlist.data?.entries.length ?? 0})` },
    { id: "all" as const, label: `All markets (${markets.data?.markets.length ?? 0})` },
  ];

  return (
    <div className="flex flex-col gap-2">
      <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
        <PageHeading
          title="Market overview"
          tip="Live prices, spreads, 24h volume and funding for every market the engine streams, read-only."
          description="Prices across Hyperliquid, Lighter and Binance, straight from the engine: your watchlist streams live, the full list refreshes every 15 s. Click a symbol to open its chart, order book and trades."
        />
        <div className="flex flex-wrap items-center gap-2">
          <SectionLabel tip="Each venue's connection (same colours as the header) and the round trip of the engine's last ping to it, in milliseconds.">
            Venues
          </SectionLabel>
          <VenueLatencyStrip venues={markets.data?.venues} view={view} />
        </div>
      </section>

      <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
        <SectionLabel tip="The watchlist (BTC, ETH, SOL, HYPE, LIT and PRL perps on every venue) or every market, priced by the engine.">
          Markets
        </SectionLabel>

        <div className="flex flex-wrap items-center gap-2">
          <TabList
            tabs={tabs}
            selected={tab}
            onSelect={setTab}
            label="Market list"
            idBase={idBase}
          />
          <FilterChips
            label="Venue filter"
            options={VENUE_OPTIONS}
            selected={venue}
            onSelect={setVenue}
          />
          {tab === "all" ? (
            <>
              <FilterChips
                label="Market type filter"
                options={TYPE_OPTIONS}
                selected={type}
                onSelect={setType}
              />
              <SearchBox
                value={search}
                onChange={setSearch}
                label="Search symbol"
                placeholder="search symbol…"
              />
            </>
          ) : null}
        </div>

        {/* The tab panel scrolls sideways on narrow windows; tabIndex lets keyboard users scroll it. */}
        <div
          role="tabpanel"
          id={tabPanelDomId(idBase)}
          aria-labelledby={tabDomId(idBase, tab)}
          tabIndex={0}
          className="relative overflow-x-auto rounded border border-border"
        >
          {switchedOff ? (
            <Notice>{MARKETS_SWITCHED_OFF}</Notice>
          ) : tab === "watchlist" ? (
            <WatchlistTable venue={venue} view={view} />
          ) : (
            <AllMarketsTable venue={venue} type={type} search={search} view={view} />
          )}
        </div>
      </section>
    </div>
  );
}
