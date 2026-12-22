import {
  OrderBudgetsSection,
  PaperVenuesLine,
  ReconciliationSection,
} from "../components/engine/EngineMonitoring";
import { HeartbeatLine } from "../components/HeartbeatLine";
import { MarketDataStatus } from "../components/market/MarketDataStatus";
import { ComingInPhase, PageHeading } from "../components/PagePlaceholder";
import { SectionLabel } from "../components/ui/SectionLabel";
import { StatusDot } from "../components/ui/StatusDot";
import { DASH, formatAgo } from "../lib/format";
import { useEngineView } from "../lib/useEngineView";
import { useNow } from "../lib/useNow";
import { VENUES, VENUE_FRESH_MS, venueTone, type VenueTone } from "../lib/venues";

const TH = "px-2 py-1.5 text-[11px] font-semibold tracking-[.06em] text-muted uppercase";

// Same rule as the header chips (venueTone), so the two can never disagree about a venue.
const CONNECTED_TEXT: Record<VenueTone, { word: string; className: string }> = {
  green: { word: "yes", className: "" },
  amber: { word: "stale", className: "font-semibold text-warn" },
  grey: { word: "no", className: "" },
};

export const CONNECTIONS_TIP = `yes = connected and heard from in the last ${VENUE_FRESH_MS / 1000} s; stale = connected but silent for longer, so its data may be frozen; no = not connected. Hyperliquid, Lighter and Binance stream market data since Phase 2; the other venues arrive in Phase 6.`;

const MARKET_DATA_TIP =
  "The engine's market-data connections per venue: WebSocket links up, reconnects since start, live subscriptions, markets listed, the REST request budget left this minute (market data may use only half of each venue's limit), and the last error.";

export function SystemMonitoringPage() {
  const now = useNow(1000);
  const view = useEngineView(now);

  return (
    <section className="flex flex-col gap-3 rounded border border-border bg-bg p-2">
      <PageHeading
        title="System monitoring"
        tip="Health of the engine and of each venue connection, updated live from the engine's heartbeat."
        description="Per-venue connection health from the engine's live heartbeat, and the state of its market-data feeds."
      />
      <HeartbeatLine />

      <div className="flex flex-col gap-1">
        <SectionLabel tip={CONNECTIONS_TIP}>Venue connections</SectionLabel>
        <div className="overflow-x-auto rounded border border-border">
          <table className="w-full border-collapse text-left">
            <thead className="bg-panel">
              <tr>
                <th className={TH}>Venue</th>
                <th className={TH}>Connected</th>
                <th className={`${TH} text-right`}>Latency</th>
                <th className={`${TH} text-right`}>Last heard</th>
              </tr>
            </thead>
            <tbody>
              {VENUES.map((venue) => {
                const health = view.venues.find((v) => v.id === venue.id);
                const age = health ? view.ageOf(health.last_heard_at) : null;
                const tone = venueTone(health, age);
                const connected = CONNECTED_TEXT[tone];
                return (
                  <tr key={venue.id} className="h-7 border-t border-border">
                    <td className="px-2 font-medium">{venue.name}</td>
                    <td className="px-2">
                      <span className="inline-flex items-center gap-1.5">
                        <StatusDot tone={tone} />
                        <span className={connected.className}>{connected.word}</span>
                      </span>
                    </td>
                    <td className="num px-2 text-right">
                      {health?.latency_ms === null || health === undefined
                        ? DASH
                        : `${health.latency_ms} ms`}
                    </td>
                    <td className="num px-2 text-right">{age === null ? DASH : formatAgo(age)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      <div className="flex flex-col gap-1">
        <SectionLabel tip={MARKET_DATA_TIP}>Market data</SectionLabel>
        <MarketDataStatus now={now} />
      </div>

      {/* Phase 4 (§12.7): the paper venues' halts, the order budgets and the reconciliation
          log (the spec wants every mismatch surfaced in the UI). */}
      <PaperVenuesLine />
      <OrderBudgetsSection />
      <ReconciliationSection />

      <ComingInPhase phase={9}>
        Latency history, rate-limit usage charts and the error log.
      </ComingInPhase>
    </section>
  );
}
