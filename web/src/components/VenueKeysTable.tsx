import { useVenues } from "../api/queries";
import type { VenueInfo } from "../api/types";
import { StatusDot, type DotTone } from "./ui/StatusDot";

const KIND_LABEL: Record<VenueInfo["kind"], string> = {
  perp_dex: "Perp DEX",
  cex: "CEX",
};

interface KeysStatus {
  text: string;
  tone: DotTone;
  /** Green text for keys that are in use; everything else stays muted. */
  ok: boolean;
}

/**
 * Key status for one venue. Amber ("needs attention") only where a missing key really blocks
 * something: a venue whose adapter can trade. For an adapter that cannot trade yet the key would
 * only sit unused on the VPS for phases (docs/SECURITY.md: keys only where needed; .env.example:
 * leave blank until the adapter exists), so the row is grey and says so instead of nudging a
 * beginner to paste one in now.
 */
function keysStatus(v: VenueInfo): KeysStatus {
  if (!v.keys_required) return { text: "Not needed (no trading API)", tone: "grey", ok: false };
  if (v.adapter === "trading") {
    return v.keys_configured
      ? { text: "Configured", tone: "green", ok: true }
      : { text: "Not configured", tone: "amber", ok: false };
  }
  // A venue that needs keys always has a trading phase (only Variational has none, and it needs
  // no keys), but never print "Phase null" if the engine ever sends one.
  const phase = v.trading_phase === null ? null : `Phase ${v.trading_phase}`;
  return v.keys_configured
    ? {
        text: phase ? `Configured (unused until ${phase})` : "Configured (unused)",
        tone: "grey",
        ok: false,
      }
    : {
        text: phase ? `Not needed yet (trading in ${phase})` : "Not needed yet",
        tone: "grey",
        ok: false,
      };
}

function adapterText(v: VenueInfo): string {
  switch (v.adapter) {
    case "not_implemented":
      return `Not implemented · market data Phase ${v.market_data_phase}`;
    case "read_only":
      // trading_phase is null for a venue with no public trading API (Variational): say so
      // rather than "trading Phase null".
      return v.trading_phase === null
        ? "Read-only · no trading API"
        : `Read-only · trading Phase ${v.trading_phase}`;
    case "trading":
      return "Trading";
  }
}

/**
 * Venue list with "are keys configured?" (a yes/no from the engine, read together with the
 * adapter state: see keysStatus). The engine only ever tells the browser this boolean; key
 * values never leave the server.
 */
export function VenueKeysTable() {
  const venues = useVenues();

  if (venues.isPending) return <div className="py-2 text-muted">Loading venues…</div>;
  if (venues.isError) {
    return (
      <div className="py-2 text-danger" role="alert">
        Could not load venues: {venues.error.message}
      </div>
    );
  }

  return (
    <div className="overflow-x-auto rounded border border-border">
      <table className="w-full border-collapse text-left">
        <thead className="bg-panel text-[11px] font-semibold tracking-[.06em] text-muted uppercase">
          <tr>
            <th className="px-2 py-1.5 font-semibold">Venue</th>
            <th className="px-2 py-1.5 font-semibold">Kind</th>
            <th className="px-2 py-1.5 font-semibold">Keys</th>
            <th className="px-2 py-1.5 font-semibold">Adapter</th>
          </tr>
        </thead>
        <tbody>
          {venues.data.map((v) => {
            const keys = keysStatus(v);
            return (
              <tr key={v.id} className="h-7 border-t border-border">
                <td className="px-2 font-medium whitespace-nowrap">{v.name}</td>
                <td className="px-2 whitespace-nowrap text-muted">{KIND_LABEL[v.kind]}</td>
                <td className="px-2 whitespace-nowrap">
                  <span className="inline-flex items-center gap-1.5">
                    <StatusDot tone={keys.tone} />
                    <span className={keys.ok ? "text-ok" : "text-muted"}>{keys.text}</span>
                  </span>
                </td>
                <td className="px-2 whitespace-nowrap text-muted">{adapterText(v)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
