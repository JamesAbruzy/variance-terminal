// The Live Dashboard's PAPER ACCOUNTS section (Phase 4 §12.6): per paper account its equity,
// PnL, funding, fees, balances and order budget; the paper fee table; and the paper reset.
//
// Display only: every amount is the engine's decimal string, formatted, never added up here.
// The reset needs RESET typed here and at the engine, which also requires a DISARMED engine,
// every grid off and no live order (D-123); its refusals are shown with every reason.

import { useState } from "react";
import { useEngineControl, usePaperReset, usePositions } from "../../api/queries";
import type { PaperAccountOut, PaperFeeRow, VenueId } from "../../api/types";
import { accountLabel, noPaperAccountsText } from "../../lib/engineUi";
import { budgetText, plain, usd2 } from "../../lib/trading";
import { venueName } from "../../lib/venues";
import { RefusalText } from "../engine/RefusalText";
import { Button } from "../ui/Button";
import { InfoTip } from "../ui/InfoTip";
import { Modal } from "../ui/Modal";
import { SectionLabel } from "../ui/SectionLabel";

export const BELOW_DEFAULT_WARNING =
  "Paper fees below the venue's base tier make paper PnL look better than live.";
/** PAPER_LATENCY_MS below its 50 ms default (the engine's own flag decides). */
export const LOW_LATENCY_WARNING =
  "PAPER_LATENCY_MS is below its 50 ms default: paper cancels and maker activations look faster than live. Set it to at least half the venue ping measured from the VPS.";
export const EST_FUNDING_ACCOUNT_TIP =
  "Hyperliquid and Lighter funding is estimated from the displayed rate, whose unit is not confirmed yet: it is not in the balance or the equity.";
/**
 * The paper ledger's PnL is before fees (fees are their own figure), while a grid's REALISED on
 * the grid list is after its buy and sell fees: the labels and these tips say so, so the two
 * numbers for the same trades are not read as a contradiction.
 */
export const REALISED_BEFORE_FEES_TIP =
  "Trading gains before fees; fees are shown separately. The grid list's REALISED is after fees.";
export const UNREALISED_BEFORE_FEES_TIP =
  "Open positions at the current price, before fees: the buy fees already paid are in Fees.";

export const RESET_TEXT =
  "Puts the chosen paper accounts back to their starting balances and clears their positions, and the grids' inventory, cycles and PnL on those venues. The order and fill history is kept. The engine must be DISARMED with every grid switched off.";

const LABEL = "text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted uppercase";

/** One figure of an account card: a small label (with an ⓘ when it needs one) and its value. */
function Figure({
  label,
  value,
  note,
  tip,
}: {
  label: string;
  value: string;
  note?: string | null;
  tip?: { text: string; label: string };
}) {
  return (
    <div className="flex min-w-[6rem] flex-col">
      {tip ? (
        <span className="inline-flex items-center gap-1">
          <span className={LABEL}>{label}</span>
          <InfoTip text={tip.text} label={tip.label} />
        </span>
      ) : (
        <span className={LABEL}>{label}</span>
      )}
      <span className="num text-[12px] font-semibold">{value}</span>
      {note ? <span className="text-[11px] text-muted">{note}</span> : null}
    </div>
  );
}

/** One paper account: equity first, then PnL, funding, fees, balances and the order budget. */
function AccountCard({ account }: { account: PaperAccountOut }) {
  const name = accountLabel(account.venue, account.account);
  return (
    <article
      aria-label={`Paper account ${name}`}
      data-testid="paper-account"
      className="flex flex-col gap-1.5 rounded border border-border bg-panel p-2"
    >
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="m-0 text-[12px] font-semibold">{name}</h3>
        {account.halted ? (
          <span role="alert" className="text-[12px] font-semibold text-danger">
            halted: {account.halted}
          </span>
        ) : null}
        <span className="ml-auto text-[11px] text-muted">
          order budget <span className="num text-text">{budgetText(account.rate_budget)}</span>
        </span>
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        <Figure label="Equity" value={usd2(account.equity_usd)} note={account.equity_note} />
        <Figure
          label="Realised (before fees)"
          value={usd2(account.realised_pnl_usd)}
          tip={{ text: REALISED_BEFORE_FEES_TIP, label: `About ${name}'s realised PnL` }}
        />
        <Figure
          label="Unrealised (before fees)"
          value={usd2(account.unrealised_pnl_usd)}
          tip={{ text: UNREALISED_BEFORE_FEES_TIP, label: `About ${name}'s unrealised PnL` }}
        />
        <Figure label="Funding" value={usd2(account.funding_pnl_usd)} />
        <div className="flex min-w-[6rem] flex-col">
          <span className="inline-flex items-center gap-1">
            <span className={LABEL}>Est. funding</span>
            <InfoTip text={EST_FUNDING_ACCOUNT_TIP} label={`About ${name}'s estimated funding`} />
          </span>
          <span className="num text-[12px] font-semibold">
            {usd2(account.funding_estimate_usd)}{" "}
            <span className="text-[10px] font-normal text-muted">unverified</span>
          </span>
        </div>
        <Figure label="Fees" value={usd2(account.fees_usd)} />
      </div>
      <table
        aria-label={`${name} balances`}
        className="w-full max-w-md border-collapse text-[12px]"
      >
        <thead>
          <tr>
            <th scope="col" className={`${LABEL} text-left`}>
              Asset
            </th>
            <th scope="col" className={`${LABEL} text-right`}>
              Total
            </th>
            <th scope="col" className={`${LABEL} text-right`}>
              Available
            </th>
          </tr>
        </thead>
        <tbody>
          {account.balances.map((b) => (
            <tr key={b.asset} data-testid="balance-row">
              <td className="num pr-2">{b.asset}</td>
              <td className="num pr-2 text-right">{plain(b.total)}</td>
              <td className="num text-right">{plain(b.available)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </article>
  );
}

/** The paper fee table: every venue and market type, overrides tagged, low ones warned about. */
function PaperFeeTable({
  fees,
  latencyMs,
  latencyLow,
}: {
  fees: readonly PaperFeeRow[];
  latencyMs: number | null;
  latencyLow: boolean;
}) {
  const below = fees.some((f) => f.below_default);
  return (
    <div className="flex flex-col gap-1">
      {latencyMs !== null ? (
        <p className="m-0 text-[12px]" data-testid="paper-latency">
          <span className="text-muted">Paper latency </span>
          <span className="num">{latencyMs} ms</span>
          <InfoTip
            text="PAPER_LATENCY_MS on the server: the one-way delay of every paper order action, with each venue's documented delays on top."
            label="About the paper latency"
          />
        </p>
      ) : null}
      {latencyLow ? (
        <p role="alert" className="m-0 text-[12px] font-medium text-warn">
          {LOW_LATENCY_WARNING}
        </p>
      ) : null}
      <SectionLabel
        as="h3"
        tip="The fees paper fills are charged: each venue's base tier unless PAPER_FEES on the server overrides them."
      >
        Paper fees
      </SectionLabel>
      <table aria-label="Paper fees" className="w-full max-w-xl border-collapse text-[12px]">
        <thead>
          <tr>
            {["Venue", "Market", "Maker", "Taker", ""].map((col, i) => (
              <th
                key={col || "tag"}
                scope="col"
                className={`${LABEL} ${i >= 2 && i <= 3 ? "text-right" : "text-left"}`}
              >
                {col === "" ? <span className="sr-only">Override</span> : col}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {fees.map((f) => (
            <tr key={`${f.venue}|${f.market_type}`} data-testid="fee-row">
              <td className="pr-2">{venueName(f.venue)}</td>
              <td className="pr-2">{f.market_type}</td>
              <td className="num pr-2 text-right">{f.maker_bps} bps</td>
              <td className="num pr-2 text-right">{f.taker_bps} bps</td>
              <td>
                {f.overridden ? (
                  <span
                    className={`rounded border px-1 text-[10px] font-semibold ${
                      f.below_default
                        ? "border-danger/40 bg-danger/10 text-danger"
                        : "border-border text-muted"
                    }`}
                  >
                    {f.below_default ? "override · below base tier" : "override"}
                  </span>
                ) : null}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {below ? (
        <p role="alert" className="m-0 text-[12px] font-medium text-warn">
          {BELOW_DEFAULT_WARNING}
        </p>
      ) : null}
    </div>
  );
}

/** "Reset paper accounts": type RESET, pick all venues or one; refusals list every reason. */
function PaperResetDialog({ venues, onClose }: { venues: VenueId[]; onClose: () => void }) {
  const reset = usePaperReset();
  const [text, setText] = useState("");
  const [venue, setVenue] = useState<VenueId | "all">("all");
  const canReset = text === "RESET" && !reset.isPending;
  const onReset = () => {
    if (!canReset) return;
    reset.mutate({ confirm: text, venue: venue === "all" ? null : venue }, { onSuccess: onClose });
  };
  return (
    <Modal title="Reset paper accounts?" onClose={onClose} widthClass="max-w-md">
      <p className="m-0 text-[12px]">{RESET_TEXT}</p>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <label className="inline-flex items-center gap-1 text-[12px]">
          <span className={LABEL}>Venue</span>
          <select
            value={venue}
            onChange={(e) => setVenue(e.target.value as VenueId | "all")}
            className="h-6 rounded border border-input-border bg-bg px-1 text-[12px]"
          >
            <option value="all">All venues</option>
            {venues.map((id) => (
              <option key={id} value={id}>
                {venueName(id)}
              </option>
            ))}
          </select>
        </label>
        <input
          type="text"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") onReset();
          }}
          placeholder="type RESET"
          aria-label="Type RESET to reset the paper accounts"
          autoComplete="off"
          spellCheck={false}
          className="num h-6 min-w-[10rem] flex-1 rounded border border-input-border bg-bg px-1.5 text-[12px]"
        />
      </div>
      <RefusalText error={reset.error} className="mt-2" />
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={onClose}>Keep them</Button>
        <Button variant="danger" disabled={!canReset} onClick={onReset}>
          {reset.isPending ? "Resetting…" : "Reset"}
        </Button>
      </div>
    </Modal>
  );
}

export function PaperAccountsSection() {
  const positions = usePositions();
  const control = useEngineControl();
  const [resetOpen, setResetOpen] = useState(false);
  const accounts = positions.data?.accounts ?? [];
  const venues = [...new Set(accounts.map((a) => a.venue))];
  const fees = control.isError ? null : (control.data?.paper.fees ?? null);
  const latency = control.isError ? undefined : control.data?.paper.latency_ms;
  const latencyMs = typeof latency === "number" ? latency : null;
  const latencyLow = !control.isError && control.data?.paper.latency_below_default === true;
  return (
    <section
      aria-label="Paper accounts"
      className="flex flex-col gap-2 rounded border border-border bg-bg p-2"
    >
      <div className="flex flex-wrap items-center gap-2">
        <SectionLabel tip="Each simulated account: its equity (collateral plus open positions at the current price), realised and unrealised PnL, funding, fees and balances.">
          Paper accounts
        </SectionLabel>
        <Button className="ml-auto" onClick={() => setResetOpen(true)}>
          Reset paper accounts…
        </Button>
      </div>
      {positions.isPending ? (
        <p className="m-0 text-[12px] text-muted">Loading…</p>
      ) : positions.isError ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          Could not load the paper accounts: {positions.error.message}
        </p>
      ) : accounts.length === 0 ? (
        // The engine answers an empty list for every cause (live mode, no trading lease, market
        // data off, paper venues that did not start): GET /api/engine says which (Phase 4 review).
        <p data-testid="no-paper-accounts" className="m-0 text-[12px] text-muted">
          {noPaperAccountsText(control.data, control.isError)}
        </p>
      ) : (
        <div className="grid gap-2 xl:grid-cols-2">
          {accounts.map((a) => (
            <AccountCard key={`${a.venue}|${a.account}`} account={a} />
          ))}
        </div>
      )}
      {fees ? <PaperFeeTable fees={fees} latencyMs={latencyMs} latencyLow={latencyLow} /> : null}
      {resetOpen ? <PaperResetDialog venues={venues} onClose={() => setResetOpen(false)} /> : null}
    </section>
  );
}
