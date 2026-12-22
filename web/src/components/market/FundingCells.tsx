import type { FundingInfo, VenueId } from "../../api/types";
import { fractionToPercent } from "../../lib/decimal";
import { DASH } from "../../lib/format";
import { unverifiedFundingTip } from "../../lib/markets";
import { venueName } from "../../lib/venues";
import { InfoTip } from "../ui/InfoTip";

/**
 * Funding per hour as a percent ("0.0013%"), plus a warning-coloured `unverified` tag when the
 * venue's funding unit is not confirmed. The percent shift is exact string maths (D-063).
 */
export function Funding1hCell({
  funding,
  venue,
  symbol,
}: {
  funding: FundingInfo | null;
  venue: VenueId;
  symbol: string;
}) {
  if (funding === null) return <>{DASH}</>;
  return (
    <span className="inline-flex items-center justify-end gap-1">
      <span>{fractionToPercent(funding.rate_1h, 4)}%</span>
      {funding.unit_confirmed ? null : (
        <span className="inline-flex items-center gap-0.5">
          <span className="font-sans text-[10px] font-semibold text-warn">unverified</span>
          {/* Its own name per row: a page of identical "More info" buttons cannot be told apart. */}
          <InfoTip
            text={unverifiedFundingTip(venue)}
            label={`About unverified funding: ${symbol} on ${venueName(venue)}`}
          />
        </span>
      )}
    </span>
  );
}

/** The venue's own rate for its funding interval: "0.0100% / 8h". */
export function FundingCell({ funding }: { funding: FundingInfo | null }) {
  if (funding === null) return <>{DASH}</>;
  return (
    <>
      {fractionToPercent(funding.rate, 4)}% / {funding.interval_hours}h
    </>
  );
}
