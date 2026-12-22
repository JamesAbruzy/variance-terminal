import { FEED_WORD, type FeedStatus } from "../lib/feedStatus";
import { DASH, formatAgo } from "../lib/format";
import { useEngineView } from "../lib/useEngineView";
import { useNow } from "../lib/useNow";
import { InfoTip } from "./ui/InfoTip";
import type { DotTone } from "./ui/StatusDot";
import { StatusDot } from "./ui/StatusDot";

// The reference screenshot shows "LIVE" here, but LIVE means real-money trading everywhere else
// in this UI (MODE cell, LIVE TRADING badge). A green "LIVE" under "MODE PAPER" could be read as
// "this is live trading", so the connected state says CONNECTED instead (words in FEED_WORD).
const FEED_LABEL: Record<FeedStatus, { tone: DotTone; className: string }> = {
  green: { tone: "green", className: "text-ok" },
  amber: { tone: "amber", className: "text-warn" },
  red: { tone: "red", className: "text-danger" },
};

// The second sentence explains the dashes a beginner may see (venue read waits for the first
// market-data message), so "not yet" cannot be mistaken for "stuck". "A dash (—)", not a bare
// "—", so the sentence still reads right when the tooltip wraps just after the dash.
export const HEARTBEAT_TIP =
  "Connection to the engine: when its last heartbeat arrived, when the engine loop last ran (every second while the engine runs), and when a venue was last read. A dash (—) means it has not happened yet; venue read is the last market-data message from any venue.";

/** "● CONNECTED ⓘ  heard <1s ago · engine loop 2s ago · venue read 7s ago". */
export function HeartbeatLine() {
  const now = useNow(1000);
  const view = useEngineView(now);
  const label = FEED_LABEL[view.feed];
  // "heard" uses the browser's own receive time, so clock skew with the server cannot distort it.
  const heard = view.lastHeartbeatAt === null ? DASH : formatAgo(now - view.lastHeartbeatAt);
  const loop = view.lastLoopAgeMs === null ? DASH : formatAgo(view.lastLoopAgeMs);
  const venueRead = view.lastVenueReadAgeMs === null ? DASH : formatAgo(view.lastVenueReadAgeMs);

  return (
    // role="group" so screen readers announce the name (a named plain <div> is ignored). No
    // role="status" / aria-live on purpose: this re-renders every second, and a live region
    // would be read out constantly.
    <div
      role="group"
      aria-label="Engine heartbeat"
      className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded border border-border bg-panel px-2 py-1 text-[12px]"
    >
      <span className="inline-flex items-center gap-1.5">
        <StatusDot tone={label.tone} />
        <span className={`text-[11px] font-semibold tracking-[.06em] ${label.className}`}>
          {FEED_WORD[view.feed].toUpperCase()}
        </span>
        <InfoTip text={HEARTBEAT_TIP} label="About the engine heartbeat" />
      </span>
      <span className="text-muted">
        heard <span className="num font-semibold text-text">{heard}</span>
      </span>
      <span className="text-muted">
        engine loop <span className="num font-semibold text-text">{loop}</span>
      </span>
      <span className="text-muted">
        venue read <span className="num font-semibold text-text">{venueRead}</span>
      </span>
    </div>
  );
}
