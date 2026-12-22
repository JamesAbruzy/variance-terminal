import type { VenueId } from "../../api/types";
import { venueName } from "../../lib/venues";
import { InfoTip } from "../ui/InfoTip";

/**
 * The amber `different coin` tag next to a symbol whose ticker another venue uses for another
 * coin (Binance's PRL is not Lighter's PRL, D-069 / D-075). The ⓘ shows the engine's own note.
 */
export function DifferentCoinTag({
  note,
  venue,
  symbol,
}: {
  note: string;
  venue: VenueId;
  symbol: string;
}) {
  return (
    <span className="ml-1 inline-flex items-center gap-0.5">
      <span className="font-sans text-[10px] font-semibold text-warn">different coin</span>
      <InfoTip text={note} label={`About ${symbol} on ${venueName(venue)}: a different coin`} />
    </span>
  );
}
