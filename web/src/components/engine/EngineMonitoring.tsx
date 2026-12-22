// System Monitoring's Phase 4 sections (§12.7): the order budgets (the rate gates, D-119), the
// reconciliation log (D-117) and the paper venues' halts (D-109).

import { useEngineControl, useReconciliation, useRunReconciliation } from "../../api/queries";
import type { MismatchOut } from "../../api/types";
import { clockUtc, haltedText, usedByText, windowLabel } from "../../lib/engineUi";
import { DASH, formatDateTimeUtc, fullTimeUtc } from "../../lib/format";
import { sortMismatches } from "../../lib/trading";
import { venueName } from "../../lib/venues";
import { Button } from "../ui/Button";
import { SectionLabel } from "../ui/SectionLabel";
import { RefusalText } from "./RefusalText";

const TH =
  "px-2 py-1.5 text-[11px] font-semibold tracking-[.06em] whitespace-nowrap text-muted uppercase";
const TD = "px-2 whitespace-nowrap";

export const ORDER_BUDGETS_TIP =
  "Each venue's order rate limits, per account and window: what the engine used of its share (limit), the venue's own limit, what used it, and how many requests wait for budget. Bids and take-profits never go past the engine's share; cancels may use the venue's reserve.";
export const RECONCILIATION_TIP =
  "Every few seconds the engine reads each account's orders, positions and fills back from the venue and corrects its records; the venue is the truth. Each difference it found is listed here, open ones first.";

export function OrderBudgetsSection() {
  const control = useEngineControl();
  const gates = control.isError ? [] : (control.data?.rate_budgets ?? []);
  const rows = gates.flatMap((gate) => gate.windows.map((w) => ({ gate, w })));
  return (
    <div className="flex flex-col gap-1">
      <SectionLabel tip={ORDER_BUDGETS_TIP}>Order budgets</SectionLabel>
      <div className="overflow-x-auto rounded border border-border">
        <table aria-label="Order budgets" className="w-full border-collapse text-left text-[12px]">
          <thead className="bg-panel">
            <tr>
              <th className={TH}>Venue</th>
              <th className={TH}>Account</th>
              <th className={TH}>Window</th>
              <th className={`${TH} text-right`}>Used / limit</th>
              <th className={TH}>Used by</th>
              <th className={`${TH} text-right`}>Waiting</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr className="border-t border-border">
                <td colSpan={6} className={`${TD} h-7 text-muted`}>
                  {control.isPending
                    ? "Loading…"
                    : control.isError
                      ? `Could not load: ${control.error.message}`
                      : "No trading accounts."}
                </td>
              </tr>
            ) : (
              rows.map(({ gate, w }) => (
                <tr
                  key={`${gate.venue}|${gate.account}|${w.name}`}
                  data-testid="budget-row"
                  className="h-7 border-t border-border"
                >
                  <td className={TD}>{venueName(gate.venue)}</td>
                  <td className={TD}>{gate.account}</td>
                  <td className={`${TD} num`}>
                    {w.name} · {windowLabel(w.window_seconds)}
                  </td>
                  <td
                    className={`${TD} num text-right ${w.remaining === 0 ? "font-semibold text-warn" : ""}`}
                  >
                    {w.used}/{w.limit} (venue {w.venue_limit})
                  </td>
                  <td className={`${TD} num`}>{usedByText(w)}</td>
                  <td className={`${TD} num text-right`}>
                    {gate.waiting}
                    {gate.oldest_wait_s !== null ? ` · oldest ${gate.oldest_wait_s} s` : ""}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

const SEVERITY_CLASS: Record<MismatchOut["severity"], string> = {
  error: "font-semibold text-danger",
  warning: "font-semibold text-warn",
  info: "text-muted",
};

export function ReconciliationSection() {
  const recon = useReconciliation();
  const run = useRunReconciliation();
  const runs = recon.data?.runs ?? [];
  const mismatches = sortMismatches(recon.data?.mismatches ?? []);
  // "12:01:00" today, "10-16 12:01:00" on another day (by the engine's server_time; without
  // one, the full date): an open mismatch can be days old.
  const now = recon.data?.server_time;
  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center gap-2">
        <SectionLabel tip={RECONCILIATION_TIP}>Reconciliation</SectionLabel>
        <Button className="ml-auto" disabled={run.isPending} onClick={() => run.mutate()}>
          {run.isPending ? "Starting…" : "Run now"}
        </Button>
      </div>
      <RefusalText error={run.error} />
      {recon.isError ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          Could not load the reconciliation log: {recon.error.message}
        </p>
      ) : null}
      <div className="overflow-x-auto rounded border border-border">
        <table
          aria-label="Reconciliation runs"
          className="w-full border-collapse text-left text-[12px]"
        >
          <thead className="bg-panel">
            <tr>
              <th className={TH}>Time</th>
              <th className={TH}>Venue</th>
              <th className={TH}>Trigger</th>
              <th className={TH}>OK</th>
              <th className={`${TH} text-right`}>Mismatches</th>
            </tr>
          </thead>
          <tbody>
            {runs.length === 0 ? (
              <tr className="border-t border-border">
                <td colSpan={5} className={`${TD} h-7 text-muted`}>
                  {recon.isPending ? "Loading…" : "No reconciliation has run yet."}
                </td>
              </tr>
            ) : (
              runs.map((r) => (
                <tr key={r.id} data-testid="recon-run" className="h-7 border-t border-border">
                  <td className={`${TD} num`} title={fullTimeUtc(r.started_at)}>
                    {formatDateTimeUtc(r.started_at, now)}
                  </td>
                  <td className={TD}>
                    {venueName(r.venue)} {r.account}
                  </td>
                  <td className={TD}>{r.trigger}</td>
                  <td
                    className={`${TD} ${r.ok === false ? "font-semibold text-danger" : ""}`}
                    title={r.error ?? undefined}
                  >
                    {r.ok === null ? DASH : r.ok ? "yes" : `no${r.error ? `: ${r.error}` : ""}`}
                  </td>
                  <td className={`${TD} num text-right`}>{r.mismatch_count}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      {mismatches.length > 0 ? (
        <ul aria-label="Mismatches" className="m-0 flex list-none flex-col gap-0.5 p-0 text-[12px]">
          {mismatches.map((m) => (
            <li key={m.id} data-testid="mismatch" className="flex flex-wrap items-baseline gap-2">
              <span className={`w-16 shrink-0 ${SEVERITY_CLASS[m.severity]}`}>{m.severity}</span>
              <span className="num shrink-0 text-muted">{m.kind}</span>
              <span className={m.resolved_at ? "text-muted" : ""}>{m.message}</span>
              <span className="num text-[11px] text-muted" title={fullTimeUtc(m.created_at)}>
                {formatDateTimeUtc(m.created_at, now)}
                {m.resolved_at ? ` · resolved ${formatDateTimeUtc(m.resolved_at, now)}` : " · open"}
              </span>
            </li>
          ))}
        </ul>
      ) : recon.data ? (
        <p className="m-0 text-[12px] text-muted">No mismatches.</p>
      ) : null}
    </div>
  );
}

/** "PAPER VENUES": shown only while a paper venue is halted. */
export function PaperVenuesLine() {
  const control = useEngineControl();
  const halted = control.isError ? [] : (control.data?.paper.halted ?? []);
  if (halted.length === 0) return null;
  return (
    <div className="flex flex-col gap-1">
      <SectionLabel tip="A paper venue halts when it cannot save its state; it reloads by itself and its orders are not matched meanwhile.">
        Paper venues
      </SectionLabel>
      {halted.map((h) => (
        <p key={h.venue} role="alert" className="m-0 text-[12px] text-danger">
          {haltedText(h.venue, h.reason)} Since {clockUtc(h.since)}.
        </p>
      ))}
    </div>
  );
}
