import { useRef, useState, type ReactNode } from "react";
import { DASH, formatAgo, formatLatency } from "../../lib/format";
import { FEED_WORD, type FeedStatus } from "../../lib/feedStatus";
import { useEngineView } from "../../lib/useEngineView";
import { useHorizontalOverflow, type HorizontalOverflow } from "../../lib/useHorizontalOverflow";
import { useNow } from "../../lib/useNow";
import {
  CURRENT_CONTEXT,
  VENUES,
  VENUE_FRESH_MS,
  VENUE_WORD,
  splitVenueChips,
  type ConnectedVenueChip,
} from "../../lib/venues";
import { AddAccountModal } from "../AddAccountModal";
import { ApiKeysModal } from "../ApiKeysModal";
import { KillSwitchButton } from "../engine/KillSwitch";
import { ModeBadge } from "../ModeBadge";
import { Button } from "../ui/Button";
import { StatusDot, type DotTone } from "../ui/StatusDot";

const FEED_TONE: Record<FeedStatus, DotTone> = { green: "green", amber: "amber", red: "red" };
// "Feed connected", not "Live feed": LIVE is reserved for the trading mode (see FEED_WORD).
const FEED_TITLE: Record<FeedStatus, string> = {
  green: "Feed connected: heartbeat received in the last 3 s",
  amber: "Feed stale: connected but no recent heartbeat",
  red: "Feed offline: not connected to the engine",
};
// Colour of the visible state word. Green shows no word (just "● feed", like the reference);
// the two problem states spell it out so they never rely on the dot colour alone (WCAG 1.4.1:
// red/green colour-blind users see all three dots as the same olive).
const FEED_WORD_CLASS: Record<FeedStatus, string | null> = {
  green: null,
  amber: "text-warn",
  red: "text-danger",
};

const ACCOUNT_TITLE =
  "Account: grids use the engine's main account. Per-grid sub-accounts and switching arrive in Phase 5.";

// `relative` keeps a chip's sr-only text inside the chip; otherwise that absolutely positioned
// text can escape the scroller and give the whole page a horizontal scrollbar.
const CHIP_CLASSES =
  "relative inline-flex h-5 shrink-0 items-center gap-1 rounded-full border border-border bg-bg px-[5px] text-[11px] whitespace-nowrap";

function Chip({
  children,
  title,
  className = "",
}: {
  children: ReactNode;
  title?: string;
  className?: string;
}) {
  return (
    <span title={title} className={`${CHIP_CLASSES} ${className}`}>
      {children}
    </span>
  );
}

// A fade on the edge where chips are cut off, so it is visible that the row continues.
// (Full class strings, not built from pieces, so Tailwind can find them in the source.)
type Fade = "none" | "left" | "right" | "both";
const FADE_CLASSES: Record<Fade, string> = {
  none: "",
  left: "[mask-image:linear-gradient(to_right,transparent,black_16px)]",
  right: "[mask-image:linear-gradient(to_right,black_calc(100%-16px),transparent)]",
  both: "[mask-image:linear-gradient(to_right,transparent,black_16px,black_calc(100%-16px),transparent)]",
};

function fadeFor({ moreLeft, moreRight }: HorizontalOverflow): Fade {
  if (moreLeft && moreRight) return "both";
  if (moreLeft) return "left";
  return moreRight ? "right" : "none";
}

/** Chip title (also listed by the "+N" chip when the chip is scrolled out of view). */
function venueChipTitle({ venue, latencyMs, tone, ageMs }: ConnectedVenueChip): string {
  const latency = latencyMs === null ? DASH : formatLatency(latencyMs);
  if (tone === "green") return `${venue.name}: ${VENUE_WORD.green} · ${latency}`;
  const heard =
    ageMs === null
      ? "never heard from"
      : `last heard ${formatAgo(ageMs)} (over ${VENUE_FRESH_MS / 1000} s)`;
  return `${venue.name}: ${VENUE_WORD.amber} · connected, but ${heard} · last latency ${latency}`;
}

export function Header() {
  const now = useNow(1000);
  const view = useEngineView(now);
  const feedWordClass = FEED_WORD_CLASS[view.feed];
  const [modal, setModal] = useState<"keys" | "account" | null>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);

  const chips = splitVenueChips(VENUES, view.venues, view.ageOf);
  const notConnectedNames = chips.notConnected.map((v) => v.name).join(", ");
  const notConnectedCount = chips.notConnected.length;
  const notConnectedTitle = `Not connected: ${notConnectedNames}`;
  const connectedTitles = chips.connected.map(venueChipTitle);
  // Changes whenever a chip is added or removed (so the overflow hook observes the new chips)
  // and whenever a chip's title changes (latency, "last heard Ns ago"), so the "+N" list is
  // re-read and never shows an old value. Re-running the hook's effect is cheap (<= 8 chips).
  const chipsKey = [...connectedTitles, notConnectedCount > 0 ? notConnectedTitle : ""].join("|");
  const overflow = useHorizontalOverflow(scrollerRef, chipsKey);
  // Stale venues scrolled out of view: the "+N" chip turns amber so a narrow window cannot hide
  // a frozen feed behind a neutral count. (The hook's labels are the chips' current titles.)
  const hiddenStale = chips.connected.filter(
    (chip, i) => chip.tone === "amber" && overflow.hidden.includes(connectedTitles[i]!),
  ).length;

  // The "+N" chip jumps to whichever end of the row still hides chips.
  const revealHidden = () => {
    const el = scrollerRef.current;
    if (el) el.scrollTo({ left: overflow.moreRight ? el.scrollWidth : 0, behavior: "smooth" });
  };

  return (
    // Layout rule (D-029): the venue chip scroller is the ONLY item that may shrink. Every other
    // item is shrink-0 and they are all siblings in one flex row, so nothing can be drawn on top
    // of anything else; the feed chip and the mode badge stay visible down to the minimum
    // supported window width (640 px, enforced by AppShell's min-w-[640px]). To make room, the
    // right-hand items collapse in a fixed order (ARCHITECTURE §9.5):
    //   below `xl` (1280 px) the profile chip is hidden (a fixed "default" until profiles exist);
    //   below `lg` (1024 px) the account chip too (the sidebar repeats CURRENT_CONTEXT);
    //   below `md` (768 px) "+ Add account" shrinks to "+" (its accessible name stays).
    // The sidebar also narrows below `md`. The feed chip, the +N chip, the mode badge and
    // "API keys" never collapse. The kill switch (Phase 4, D-126) shows only its icon below `lg`
    // and never collapses further: it must be one click away on every page.
    <header className="flex h-8 shrink-0 items-center gap-1.5 border-b border-border bg-bg px-2">
      {/* Venue chips scroll sideways (scrollbar hidden to keep the bar 32px tall) instead of
          pushing the buttons off-screen. When chips are cut off, a fade and a "+N" chip say so. */}
      <div
        ref={scrollerRef}
        // A named generic <div> is ignored by screen readers; role="group" makes the name count.
        role="group"
        aria-label="Venue connections"
        className={`flex min-w-0 items-center gap-1 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden ${FADE_CLASSES[fadeFor(overflow)]}`}
      >
        {chips.connected.map((chip, i) => (
          <Chip key={chip.venue.id} title={connectedTitles[i]}>
            <StatusDot tone={chip.tone} />
            <span>{chip.venue.name}</span>
            {chip.tone === "green" ? (
              <span className="num text-[10px] text-muted">
                {chip.latencyMs === null ? DASH : formatLatency(chip.latencyMs)}
              </span>
            ) : (
              // A stale venue's latency is frozen at its last value, so it is not shown. The
              // word says what is wrong, so colour is not the only signal (WCAG 1.4.1).
              <span className="font-semibold text-warn">{VENUE_WORD.amber}</span>
            )}
          </Chip>
        ))}
        {notConnectedCount > 0 ? (
          <Chip title={notConnectedTitle}>
            <StatusDot tone="grey" />
            {/* Short visible text; screen readers get the full sentence instead. */}
            <span aria-hidden="true" className="inline-flex items-center gap-1">
              <span className="num">{notConnectedCount}</span>
              <span className="num text-[10px] text-muted">n/c</span>
            </span>
            <span className="sr-only">
              {notConnectedCount} {notConnectedCount === 1 ? "venue" : "venues"} not connected:{" "}
              {notConnectedNames}
            </span>
          </Chip>
        ) : null}
      </div>
      {overflow.hidden.length > 0 ? (
        <button
          type="button"
          onClick={revealHidden}
          title={`Out of view:\n${overflow.hidden.join("\n")}`}
          aria-label={`Scroll to ${overflow.hidden.length} hidden venue chips${
            hiddenStale > 0 ? ` (${hiddenStale} stale)` : ""
          }`}
          className={`${CHIP_CLASSES} num font-semibold hover:text-text ${
            hiddenStale > 0 ? "text-warn" : "text-muted"
          }`}
        >
          {hiddenStale > 0 ? <StatusDot tone="amber" /> : null}+{overflow.hidden.length}
        </button>
      ) : null}
      {/* Outside the scroller, so the most important dot is always visible. */}
      <Chip title={FEED_TITLE[view.feed]}>
        <StatusDot tone={FEED_TONE[view.feed]} label={FEED_TITLE[view.feed]} />
        <span>feed</span>
        {feedWordClass ? (
          // aria-hidden: the dot's aria-label already speaks the full sentence.
          <span aria-hidden="true" className={`font-semibold ${feedWordClass}`}>
            {FEED_WORD[view.feed]}
          </span>
        ) : null}
      </Chip>

      {/* ml-auto pushes this group to the right edge while there is room, and is 0 when not. */}
      <div className="ml-auto flex shrink-0 items-center gap-1.5">
        {/* Plain "profile" / "account" labels. The reference shows "arb" / "grid" here, but those
            were another system's own names (D-032); "arb" would also read as the Arbitrage
            strategy, which no account belongs to. */}
        <Chip title="Profile (switching profiles arrives later)" className="max-xl:hidden">
          <span className="text-muted">profile</span>
          <span className="font-semibold">{CURRENT_CONTEXT.profile}</span>
        </Chip>
        <Chip title={ACCOUNT_TITLE} className="max-lg:hidden">
          <span className="text-muted">account</span>
          <span className="font-semibold">{CURRENT_CONTEXT.account}</span>
        </Chip>
        <ModeBadge mode={view.tradingMode} />
        <KillSwitchButton />
        <Button onClick={() => setModal("keys")}>API keys</Button>
        <Button
          variant="primary"
          onClick={() => setModal("account")}
          // The words are hidden below `md`, so the name comes from aria-label (screen readers
          // always hear "Add account") and the title explains a bare "+" on hover.
          aria-label="Add account"
          title="Add account"
        >
          {/* The button's gap-1 puts the space between "+" and the words. */}
          <span>+</span>
          <span className="max-md:hidden">Add account</span>
        </Button>
      </div>

      {modal === "keys" ? <ApiKeysModal onClose={() => setModal(null)} /> : null}
      {modal === "account" ? <AddAccountModal onClose={() => setModal(null)} /> : null}
    </header>
  );
}
