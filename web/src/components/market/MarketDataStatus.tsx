import { useMarketStatus, useVenues } from "../../api/queries";
import type { VenueInfo, VenueMarketStatus } from "../../api/types";
import { serverEventAgeMs } from "../../lib/feedStatus";
import { DASH, formatAgo } from "../../lib/format";
import { venueName } from "../../lib/venues";
import { InfoTip } from "../ui/InfoTip";
import { SectionLabel } from "../ui/SectionLabel";

const TH = "px-2 py-1.5 text-[11px] font-semibold tracking-[.06em] text-muted uppercase";

const STATE_CLASS: Record<VenueMarketStatus["state"], string> = {
  ready: "text-ok",
  loading: "text-muted",
  error: "font-semibold text-danger",
  disabled: "text-muted",
};

/** "2/3 up", with each link's name, state and latency in the hover text. */
function linksText(v: VenueMarketStatus): { text: string; title: string } {
  if (v.links.length === 0) return { text: DASH, title: "No WebSocket link open" };
  const up = v.links.filter((l) => l.connected).length;
  const title = v.links
    .map(
      (l) =>
        `${l.name}: ${l.connected ? "up" : "down"}${l.latency_ms === null ? "" : ` · ${l.latency_ms} ms`}${l.last_error ? ` · ${l.last_error}` : ""}`,
    )
    .join("\n");
  return { text: `${up}/${v.links.length} up`, title };
}

/** "28/30 requests/min" or "11700/12000 weight/min": what is left of the budget, and its unit. */
function budgetText(v: VenueMarketStatus): string {
  const b = v.rest_budget;
  if (b === null) return DASH;
  const per = b.window_seconds === 60 ? "min" : `${b.window_seconds} s`;
  return `${b.remaining}/${b.limit} ${b.unit}/${per}`;
}

const TIER_NAME: Record<NonNullable<VenueInfo["account_tier"]>, string> = {
  standard: "Standard",
  premium: "Premium",
};

/** The ⓘ next to Lighter's tier (Phase 3 §11.9, DECISIONS D-078). */
export const LIGHTER_TIER_TIP =
  "Lighter Standard: 60 requests a minute in total (market data uses at most half), taker orders and cancels wait 300 ms, and at most 30 orders can be open per market. Premium: 24,000 weighted requests a minute, 0 ms cancels, 1,000 open orders per market. Set LIGHTER_ACCOUNT_TIER on the server after changing tiers.";

/**
 * The REST budget cell. Lighter's budget depends on the account tier, so its cell also names the
 * tier the engine was configured with (` · Standard`), with an explanation.
 */
function BudgetCell({ v, tier }: { v: VenueMarketStatus; tier: VenueInfo["account_tier"] }) {
  const text = budgetText(v);
  // No budget yet (markets still loading): just "—", like every other venue.
  if (v.id !== "lighter" || tier === null || v.rest_budget === null) return <>{text}</>;
  return (
    <span className="inline-flex items-center gap-1">
      {text} · {TIER_NAME[tier]}
      <InfoTip text={LIGHTER_TIER_TIP} label="About the Lighter account tier" />
    </span>
  );
}

/**
 * System Monitoring's "Market data" section: per-venue state of the engine's market-data hub
 * (links, reconnects, subscriptions, REST budget, last error) and the health of every order book
 * the engine keeps. Polled every 5 s from /api/market/status.
 */
export function MarketDataStatus({ now }: { now: number }) {
  const status = useMarketStatus();
  const venues = useVenues();
  const tierOf = (id: VenueMarketStatus["id"]) =>
    venues.data?.find((v) => v.id === id)?.account_tier ?? null;

  if (status.isPending) {
    return <div className="text-[12px] text-muted">Loading market data status…</div>;
  }
  if (status.isError) {
    return (
      <div role="alert" className="text-[12px] text-danger">
        Could not load market data status: {status.error.message}
      </div>
    );
  }
  const data = status.data;
  if (!data.enabled) {
    return (
      <div className="text-[12px] text-muted">
        Market data is switched off (MARKET_DATA_ENABLED=false): the engine opens no venue
        connection.
      </div>
    );
  }
  // "Last update" ages measured against the response's own server_time, so the laptop's and the
  // VPS's clocks never need to agree.
  const ageOf = (iso: string | null) =>
    serverEventAgeMs(iso, data.server_time, status.dataUpdatedAt, now);
  const books = data.venues.flatMap((v) => v.books.map((b) => ({ venue: v.id, ...b })));

  return (
    <div className="flex flex-col gap-2">
      <div className="overflow-x-auto rounded border border-border">
        <table aria-label="Market data venues" className="w-full border-collapse text-left">
          <thead className="bg-panel">
            <tr>
              <th className={TH}>Venue</th>
              <th className={TH}>State</th>
              <th className={TH}>Links</th>
              <th className={`${TH} text-right`}>Reconnects</th>
              <th className={TH}>Subscriptions</th>
              <th className={`${TH} text-right`}>Markets</th>
              <th className={`${TH} text-right`}>REST budget</th>
              <th className={TH}>Last error</th>
            </tr>
          </thead>
          <tbody>
            {data.venues.map((v) => {
              const links = linksText(v);
              const reconnects = v.links.reduce((sum, l) => sum + l.reconnects, 0);
              const s = v.subscriptions;
              return (
                <tr key={v.id} className="h-7 border-t border-border">
                  <td className="px-2 font-medium whitespace-nowrap">{venueName(v.id)}</td>
                  <td className={`px-2 whitespace-nowrap ${STATE_CLASS[v.state]}`}>{v.state}</td>
                  <td className="num px-2 whitespace-nowrap" title={links.title}>
                    {links.text}
                  </td>
                  <td className="num px-2 text-right">{reconnects}</td>
                  <td className="num px-2 whitespace-nowrap">
                    book {s.book} · trades {s.trades} · candles {s.candles}
                  </td>
                  <td className="num px-2 text-right">{v.market_count}</td>
                  <td className="num px-2 text-right whitespace-nowrap">
                    <BudgetCell v={v} tier={tierOf(v.id)} />
                  </td>
                  <td className={`px-2 text-[12px] ${v.last_error ? "text-danger" : "text-muted"}`}>
                    {v.last_error ?? DASH}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      <SectionLabel
        as="h3"
        tip="Every order book the engine keeps in sync. A resync means the venue's update stream had a gap, so the engine fetched a fresh snapshot instead of showing a wrong book."
      >
        Order books
      </SectionLabel>
      <div className="overflow-x-auto rounded border border-border">
        <table aria-label="Order books" className="w-full border-collapse text-left">
          <thead className="bg-panel">
            <tr>
              <th className={TH}>Venue</th>
              <th className={TH}>Symbol</th>
              <th className={`${TH} text-right`}>Resyncs</th>
              <th className={`${TH} text-right`}>Last update</th>
            </tr>
          </thead>
          <tbody>
            {books.length === 0 ? (
              <tr className="border-t border-border">
                <td colSpan={4} className="h-8 px-2 text-[12px] text-muted">
                  No order book yet.
                </td>
              </tr>
            ) : (
              books.map((b) => {
                const age = ageOf(b.last_update_at);
                return (
                  <tr key={`${b.venue}|${b.symbol}`} className="h-7 border-t border-border">
                    <td className="px-2 whitespace-nowrap">{venueName(b.venue)}</td>
                    <td className="num px-2 whitespace-nowrap">{b.symbol}</td>
                    <td className={`num px-2 text-right ${b.resyncs > 0 ? "text-warn" : ""}`}>
                      {b.resyncs}
                    </td>
                    <td className="num px-2 text-right">{age === null ? DASH : formatAgo(age)}</td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
