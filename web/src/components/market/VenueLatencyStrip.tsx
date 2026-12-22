import type { VenueId, VenueMarketsState } from "../../api/types";
import { MARKET_DATA_VENUE_IDS } from "../../lib/markets";
import type { EngineView } from "../../lib/useEngineView";
import { VENUE_WORD, venueName, venueTone, type VenueTone } from "../../lib/venues";
import { StatusDot } from "../ui/StatusDot";

const CHIP =
  "relative inline-flex h-5 shrink-0 items-center gap-1 rounded-full border border-border bg-bg px-[6px] text-[11px] whitespace-nowrap";

/** What the chip says about the venue's market list, beyond its connection. */
function marketsNote(state: VenueMarketsState | undefined): {
  word: string;
  className: string;
  title: string;
} | null {
  if (!state) return null;
  switch (state.state) {
    case "loading":
      return { word: "loading", className: "text-muted", title: "Loading its market list" };
    case "error":
      return {
        word: "error",
        className: "font-semibold text-danger",
        title: `Market list failed: ${state.error ?? "unknown error"}`,
      };
    case "disabled":
      return {
        word: "off",
        className: "text-muted",
        title: state.error
          ? `Not streaming market data: ${state.error}`
          : "Switched off on the engine (MARKET_DATA_ENABLED / MARKET_DATA_VENUES)",
      };
    case "ready":
      return null;
  }
}

/**
 * One chip per market-data venue: connection dot (the same rule as the header chips), name,
 * ping latency in ms (or `stale` / `n/c`), and the market list's state while it is not ready.
 */
export function VenueLatencyStrip({
  venues,
  view,
}: {
  /** From useMarkets(); undefined while it loads (the chips then show connection only). */
  venues: readonly VenueMarketsState[] | undefined;
  view: EngineView;
}) {
  const ids: readonly VenueId[] = venues?.map((v) => v.id) ?? MARKET_DATA_VENUE_IDS;
  return (
    <div role="group" aria-label="Venue latency" className="flex flex-wrap items-center gap-1">
      {ids.map((id) => {
        const health = view.venues.find((v) => v.id === id);
        const tone: VenueTone = venueTone(health, health ? view.ageOf(health.last_heard_at) : null);
        const latency =
          tone === "green"
            ? health?.latency_ms === null || health?.latency_ms === undefined
              ? "—"
              : `${health.latency_ms} ms`
            : tone === "amber"
              ? "stale"
              : "n/c";
        const note = marketsNote(venues?.find((v) => v.id === id));
        const title = [`${venueName(id)}: ${VENUE_WORD[tone]}`, note?.title]
          .filter(Boolean)
          .join(" · ");
        return (
          <span key={id} className={CHIP} title={title} data-testid={`venue-chip-${id}`}>
            <StatusDot tone={tone} />
            <span>{venueName(id)}</span>
            <span
              className={`num text-[10px] ${tone === "amber" ? "font-semibold text-warn" : "text-muted"}`}
            >
              {latency}
            </span>
            {note ? <span className={`text-[10px] ${note.className}`}>{note.word}</span> : null}
          </span>
        );
      })}
    </div>
  );
}
