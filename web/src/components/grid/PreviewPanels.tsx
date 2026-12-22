// The grid editor's read-outs of the preview: the capital split bar, the stats grid, the issues
// list, the summary chip line and the engine-check chip (Phase 3 §11.4, §11.8).
//
// Display only. Every number is a string from the grid maths, shown by the editor's display
// rules (D-079): prices padded to the tick, USD amounts as whole dollars, sizes, bps and percents
// as the maths' canonical strings. Number() appears once, for the split bar's pixel width.

import type { ReactNode } from "react";
import type { GridConfig, Issue, MarketListing, PreviewResult } from "../../api/types";
import { DASH } from "../../lib/format";
import { runtimeSplitLegend } from "../../lib/gridRuntime";
import { GRID_TIPS } from "../../lib/gridTips";
import {
  capitalSplitLegend,
  displayPrice,
  displayUsd,
  displayUsdCents,
  groupIssues,
  summaryHeadline,
  summaryTags,
  withUnit,
  type Difference,
} from "../../lib/gridUi";
import { venueName } from "../../lib/venues";
import { InfoTip } from "../ui/InfoTip";

const LABEL = "text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted uppercase";
/** The tooltip of anything showing the last valid preview while the draft has a field error. */
export const STALE_TITLE = "The last valid preview: fix the highlighted fields to update it.";

// ---------------------------------------------------------------------------------------------
// Capital split bar
// ---------------------------------------------------------------------------------------------

/**
 * "● resting now $208 · ● waiting $292 · total $500" over a blue / green bar. All three amounts
 * must come from the same preview (its resting and waiting, and the total of the settings it was
 * built from), so the bar and the legend always describe one grid. `dimmed` while that preview
 * is the last valid one, not the draft on screen.
 */
export function CapitalSplitBar({
  restingUsd,
  waitingUsd,
  totalUsd,
  holdingUsd,
  dimmed = false,
}: {
  restingUsd: string | null;
  waitingUsd: string | null;
  totalUsd: string | null;
  /**
   * Phase 4, a running grid only: the inventory's cost, drawn in amber between resting and
   * waiting ("resting now $x · holding $y · waiting $z · total $t"). Absent for a preview.
   */
  holdingUsd?: string | null;
  dimmed?: boolean;
}) {
  const running = holdingUsd !== undefined;
  // Pixel widths only (contract rule 4): the shares of the bar that are blue and amber.
  const total = totalUsd === null ? NaN : Number(totalUsd);
  const share = (amount: string | null | undefined) => {
    const n = amount === null || amount === undefined ? 0 : Number(amount);
    return Number.isFinite(total) && total > 0 && Number.isFinite(n)
      ? Math.min(1, Math.max(0, n / total))
      : 0;
  };
  const restingShare = share(restingUsd);
  const holdingShare = Math.min(1 - restingShare, share(holdingUsd));
  const legend = running
    ? runtimeSplitLegend(restingUsd, holdingUsd ?? null, totalUsd)
    : { ...capitalSplitLegend(restingUsd, waitingUsd, totalUsd), holding: null };
  const label = running
    ? `Resting now ${legend.resting}, holding ${legend.holding}, waiting ${legend.waiting}, total ${legend.total}`
    : `Resting now ${legend.resting}, waiting ${legend.waiting}, total ${legend.total}`;
  return (
    <div
      data-testid="capital-split-panel"
      aria-busy={dimmed || undefined}
      title={dimmed ? STALE_TITLE : undefined}
      className={`flex flex-col gap-0.5 ${dimmed ? "opacity-50" : ""}`}
    >
      <div
        data-testid="capital-split"
        role="img"
        aria-label={label}
        className="flex h-1.5 w-full overflow-hidden rounded-full bg-waiting"
      >
        <div
          data-testid="capital-split-resting"
          className="h-full bg-resting"
          style={{ width: `${restingShare * 100}%` }}
        />
        {running ? (
          <div
            data-testid="capital-split-holding"
            className="h-full bg-holding"
            style={{ width: `${holdingShare * 100}%` }}
          />
        ) : null}
      </div>
      <div className="num flex flex-wrap items-center gap-x-2 text-[11px] text-muted">
        <span>
          <span aria-hidden="true" className="text-resting">
            ●
          </span>{" "}
          resting now <span className="font-semibold text-text">{legend.resting}</span>
        </span>
        {running ? (
          <>
            <span aria-hidden="true">·</span>
            <span>
              {/* The amber dot is a colour key only; the word "holding" carries the meaning. */}
              <span aria-hidden="true" className="text-holding">
                ●
              </span>{" "}
              holding <span className="font-semibold text-text">{legend.holding}</span>
            </span>
          </>
        ) : null}
        <span aria-hidden="true">·</span>
        <span>
          <span aria-hidden="true" className="text-waiting">
            ●
          </span>{" "}
          waiting <span className="font-semibold text-text">{legend.waiting}</span>
        </span>
        <InfoTip text={GRID_TIPS.capitalSplit} label="About resting and waiting capital" />
        <span className="ml-auto">
          total <span className="font-semibold text-text">{legend.total}</span>
        </span>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------------------------
// Stats grid
// ---------------------------------------------------------------------------------------------

interface Stat {
  label: string;
  tip: string;
  /** Its own ⓘ name where the label is shared with a setting (RUNGS). */
  tipLabel?: string;
  value: ReactNode;
}

function StatCell({ stat, className = "" }: { stat: Stat; className?: string }) {
  return (
    <div data-testid="stat" className={`flex min-w-0 flex-col ${className}`}>
      <div className="flex items-center gap-1">
        <span className={LABEL}>{stat.label}</span>
        <InfoTip text={stat.tip} label={stat.tipLabel ?? `About ${stat.label.toLowerCase()}`} />
      </div>
      <div className="num text-[12px] font-semibold whitespace-nowrap">{stat.value}</div>
    </div>
  );
}

/**
 * The two stat rows under the chart, like the reference. `dimmed` while the draft has field
 * errors: the numbers are the last valid preview's, kept on screen but marked as not current.
 */
export function PreviewStats({
  preview,
  meta,
  dimmed,
}: {
  preview: PreviewResult | null;
  meta: MarketListing;
  dimmed: boolean;
}) {
  const s = preview?.stats;
  const l = preview?.ladder;
  const tick = meta.tick_size;
  const gapTip =
    l?.gap_min_bps && l.gap_max_bps && l.gap_min_bps !== l.gap_max_bps
      ? `${GRID_TIPS.gap} (actual ${l.gap_min_bps}–${l.gap_max_bps} bps)`
      : GRID_TIPS.gap;
  const sizeRange =
    s?.per_rung_size_min && s.per_rung_size_max
      ? ` Sizes ${s.per_rung_size_min}–${s.per_rung_size_max} ${meta.base}.`
      : "";
  // When the visible bids cannot take the whole position, the exit price and slippage are those
  // of the part they do take: bounds for a full exit (at most this price, at least this
  // slippage), and the book_too_thin warning says so.
  const partial = s?.book_fully_absorbs === false;
  const slippage =
    s?.exit_slippage_bps === null || s?.exit_slippage_bps === undefined
      ? DASH
      : `${partial ? "≥" : ""}${s.exit_slippage_bps} bps`;
  const exitPrice = displayPrice(s?.exit_price, tick);
  // A rung below the venue's minimum order value: whole dollars could show $9.99 as "$10" next to
  // a $10 minimum, so the range is shown with cents (the minimum is already rounded down).
  const belowMinimum =
    preview?.rungs.some((r) => r.below_min_notional || r.below_min_size) ?? false;
  const usd = belowMinimum ? displayUsdCents : displayUsd;
  // The maker fees of a cycle and what the take-profit keeps: "unknown" when the venue publishes
  // the account's fee only to API keys (the fees_unknown warning), never shown as zero.
  const feesUnknown = preview?.issues.some((i) => i.code === "fees_unknown") ?? false;
  const feeStat = (value: string | null | undefined) =>
    feesUnknown ? "unknown" : withUnit(value, " bps");

  const row1: Stat[] = [
    {
      label: "Avg cost if filled",
      tip: GRID_TIPS.avgCost,
      value: displayPrice(s?.avg_cost_if_filled, tick),
    },
    {
      label: "Avg to current price",
      tip: GRID_TIPS.avgToCurrent,
      value: displayPrice(s?.avg_to_current_price, tick),
    },
    {
      label: "Committed now",
      tip: GRID_TIPS.committedNow,
      value: displayUsd(s?.committed_now_usd),
    },
    {
      label: "Rungs",
      tip: GRID_TIPS.rungsStat,
      tipLabel: "About the rung count",
      value: l ? String(l.rungs) : DASH,
    },
    { label: "Gap", tip: gapTip, value: withUnit(l?.gap_bps, " bps") },
    {
      label: "Can rest now",
      tip: GRID_TIPS.canRestNow,
      value: s && l ? `${s.can_rest_now} of ${l.rungs}` : DASH,
    },
    {
      label: "Per rung",
      tip: `${GRID_TIPS.perRung}${sizeRange}`,
      value:
        s?.per_rung_usd_min && s.per_rung_usd_max
          ? `${usd(s.per_rung_usd_min)}–${usd(s.per_rung_usd_max)}`
          : DASH,
    },
  ];
  const row2: Stat[] = [
    { label: "Exit slippage", tip: GRID_TIPS.exitSlippage, value: slippage },
    {
      label: "Engine assumes",
      tip: GRID_TIPS.engineAssumes,
      value: withUnit(s?.engine_assumed_slippage_bps, " bps"),
    },
    {
      label: "Exit price",
      tip: GRID_TIPS.exitPrice,
      value: partial && exitPrice !== DASH ? `≤${exitPrice}` : exitPrice,
    },
    { label: "Avg entry", tip: GRID_TIPS.avgEntry, value: displayPrice(s?.avg_entry, tick) },
    {
      label: "Position if filled",
      tip: GRID_TIPS.positionIfFilled,
      value: s?.position_if_filled ?? DASH,
    },
    {
      label: "Book can absorb",
      tip: GRID_TIPS.bookCanAbsorb,
      value: withUnit(s?.book_can_absorb_pct, "%"),
    },
    { label: "Fees per cycle", tip: GRID_TIPS.feesPerCycle, value: feeStat(s?.round_trip_fee_bps) },
    {
      label: "Net take-profit",
      tip: GRID_TIPS.netTakeProfit,
      value: feeStat(s?.net_take_profit_bps),
    },
  ];
  // "no book" only when the maths says there is none (its no_book warning). book_levels is also
  // null when there is nothing to sell (every rung sized 0) or the ladder stopped: "—" then, so
  // nobody goes looking for a feed problem that does not exist.
  const noBook = preview?.issues.some((i) => i.code === "no_book") ?? false;
  const source: Stat = {
    label: "Source",
    tip: GRID_TIPS.source,
    value: noBook
      ? "no book"
      : s?.book_levels === null || s?.book_levels === undefined
        ? DASH
        : `${venueName(meta.venue)} · top ${s.book_levels}`,
  };

  return (
    <section
      aria-label="Preview"
      aria-busy={dimmed || undefined}
      className={`flex flex-col gap-1 ${dimmed ? "opacity-50" : ""}`}
      title={dimmed ? STALE_TITLE : undefined}
    >
      <div className="flex flex-wrap gap-x-3 gap-y-1 rounded border border-border bg-panel px-2 py-1">
        {row1.map((stat) => (
          <StatCell key={stat.label} stat={stat} />
        ))}
      </div>
      <div className="flex flex-wrap gap-x-3 gap-y-1 rounded border border-border bg-panel px-2 py-1">
        {row2.map((stat) => (
          <StatCell key={stat.label} stat={stat} />
        ))}
        <StatCell stat={source} className="ml-auto items-end" />
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------------------------
// Issues list
// ---------------------------------------------------------------------------------------------

const SEVERITY_CLASS: Record<Issue["severity"], string> = {
  error: "text-danger",
  warning: "text-warn",
};

/**
 * Every error and warning, errors first. Several rungs with the same problem show as one line
 * ("12 rungs are below the minimum order value") with the rungs behind a disclosure. `extra` are
 * messages that belong to no issue (a field the editor shows nowhere else). `dimmed` fades the
 * issues (they are the last valid preview's) but never the `extra` lines, which are about the
 * draft on screen.
 */
export function IssuesList({
  issues,
  extra = [],
  dimmed = false,
}: {
  issues: readonly Issue[];
  extra?: string[];
  dimmed?: boolean;
}) {
  const items = groupIssues(issues);
  if (items.length === 0 && extra.length === 0) return null;
  const fade = dimmed ? " opacity-50" : "";
  const fadeTitle = dimmed ? STALE_TITLE : undefined;
  return (
    <section
      aria-label="Issues"
      className="flex flex-col gap-1 rounded border border-border bg-bg p-2"
    >
      <div className="flex items-center gap-1">
        <span className={LABEL}>Issues</span>
        <InfoTip text={GRID_TIPS.issues} label="About issues" />
      </div>
      <ul className="m-0 flex list-none flex-col gap-0.5 p-0 text-[12px]">
        {extra.map((message) => (
          <li key={message} className="text-danger">
            {message}
          </li>
        ))}
        {items.map((item) =>
          item.kind === "single" ? (
            <li
              key={`${item.issue.code}|${item.issue.rung ?? ""}`}
              data-severity={item.issue.severity}
              title={fadeTitle}
              className={`${SEVERITY_CLASS[item.issue.severity]}${fade}`}
            >
              {item.issue.message}
            </li>
          ) : (
            <li
              key={item.code}
              data-severity={item.severity}
              title={fadeTitle}
              className={`${SEVERITY_CLASS[item.severity]}${fade}`}
            >
              <details>
                <summary className="cursor-pointer">{item.summary}</summary>
                <ul className="m-0 list-none py-0.5 pl-4">
                  {item.issues.map((issue) => (
                    <li key={issue.rung ?? issue.message}>{issue.message}</li>
                  ))}
                </ul>
              </details>
            </li>
          ),
        )}
      </ul>
    </section>
  );
}

// ---------------------------------------------------------------------------------------------
// Summary chip line
// ---------------------------------------------------------------------------------------------

/** "12 rungs $500 · 10 bps · Static" and its tags (SIGNALS OFF, 8 OF 12 ORDERS, …). */
export function SummaryChips({
  draft,
  preview,
}: {
  draft: GridConfig;
  preview: PreviewResult | null;
}) {
  const rungs = preview?.ladder.rungs ?? draft.ladder.rungs;
  return (
    <section
      aria-label="Summary"
      className="flex flex-col gap-1 rounded border border-border bg-bg px-2 py-1.5"
    >
      <div data-testid="summary-headline" className="num text-[13px] font-semibold">
        {summaryHeadline(draft, typeof rungs === "number" ? rungs : null)}
      </div>
      <ul className="m-0 flex list-none flex-wrap gap-1 p-0">
        {summaryTags(draft, preview).map((tag) => (
          <li
            key={tag}
            data-testid="summary-tag"
            className="num rounded border border-warn/40 bg-warn/10 px-1.5 text-[10px] font-semibold tracking-[.04em] text-warn"
          >
            {tag}
          </li>
        ))}
      </ul>
    </section>
  );
}

// ---------------------------------------------------------------------------------------------
// Engine check chip
// ---------------------------------------------------------------------------------------------

export type EngineCheckState =
  | { state: "idle" }
  | { state: "checking" }
  | { state: "ok" }
  | { state: "differs"; diff: Difference }
  | { state: "unavailable"; message: string };

const CHIP =
  "num inline-flex h-5 items-center rounded-full border px-2 text-[11px] whitespace-nowrap";

/** Whether the engine's own maths gave the same preview as the browser's (§11.8). */
export function EngineCheckChip({ check }: { check: EngineCheckState }) {
  let text: string;
  let className: string;
  let title: string = GRID_TIPS.engineCheck;
  switch (check.state) {
    case "idle":
      text = `Engine check ${DASH}`;
      className = "border-border text-muted";
      title = "Checked once the settings have no errors.";
      break;
    case "checking":
      text = "Engine check…";
      className = "border-border text-muted";
      break;
    case "ok":
      text = "Engine check ✓";
      className = "border-ok/40 bg-ok/10 text-ok";
      break;
    case "differs":
      text = `Engine check: differs (${check.diff.path})`;
      className = "border-danger/40 bg-danger/10 text-danger";
      title = `browser: ${JSON.stringify(check.diff.browser)}\nengine: ${JSON.stringify(check.diff.engine)}`;
      break;
    case "unavailable":
      text = `Engine check unavailable: ${check.message}`;
      className = "border-border text-muted";
      break;
  }
  return (
    <span data-testid="engine-check" role="status" title={title} className={`${CHIP} ${className}`}>
      {text}
    </span>
  );
}
