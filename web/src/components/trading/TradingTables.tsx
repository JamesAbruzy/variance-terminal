// The Live Dashboard's tables (Phase 4 §12.6): positions, open orders and recent fills of the
// paper accounts. Polled every 2 s. Display only: every number is the engine's string.
// Times are UTC, with the date whenever it is not the engine's today (orders can rest for days,
// and the fill list keeps fills across restarts); the full time is in each cell's title.

import type { ReactNode } from "react";
import { useFills, useOrders, usePositions } from "../../api/queries";
import { formatDateTimeUtc, fullTimeUtc } from "../../lib/format";
import {
  gridLabel,
  gridsLabel,
  orderTags,
  plain,
  purposeWord,
  stateWord,
  usd2,
} from "../../lib/trading";
import { venueName } from "../../lib/venues";
import { InfoTip } from "../ui/InfoTip";
import { SectionLabel } from "../ui/SectionLabel";

const TH =
  "h-7 px-2 text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted uppercase";
const TD = "px-2 whitespace-nowrap";

/** A titled table section with its loading, error and empty states. */
export function TableSection({
  label,
  tip,
  columns,
  rightAligned = [],
  state,
  emptyText,
  children,
}: {
  label: string;
  tip: string;
  columns: readonly string[];
  /** Column indexes holding numbers (right-aligned, monospace). */
  rightAligned?: readonly number[];
  state: { pending: boolean; error: Error | null; empty: boolean };
  emptyText: string;
  children: ReactNode;
}) {
  const message = state.pending
    ? "Loading…"
    : state.error
      ? `Could not load: ${state.error.message}`
      : state.empty
        ? emptyText
        : null;
  return (
    <section
      aria-label={label}
      className="flex flex-col gap-1 rounded border border-border bg-bg p-2"
    >
      <SectionLabel tip={tip}>{label}</SectionLabel>
      <div className="relative overflow-x-auto rounded border border-border">
        <table aria-label={label} className="w-full border-collapse text-[12px]">
          <thead className="bg-panel">
            <tr>
              {columns.map((col, i) => (
                <th
                  key={col}
                  scope="col"
                  className={`${TH} ${rightAligned.includes(i) ? "text-right" : "text-left"}`}
                >
                  {col}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {message !== null ? (
              <tr className="border-t border-border">
                <td
                  colSpan={columns.length}
                  className={`h-8 px-2 ${state.error ? "text-danger" : "text-muted"}`}
                >
                  <span role={state.error ? "alert" : undefined}>{message}</span>
                </td>
              </tr>
            ) : (
              children
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}

const SIDE_CLASS = { buy: "text-ok", sell: "text-danger" } as const;

/**
 * A Time cell: "14:02:05" today, "10-16 14:02:05" on another day ("today" by the engine's
 * `server_time` of the same answer; without one, the full date), the full UTC time as its title.
 */
function TimeCell({ iso, now }: { iso: string | null; now: string | undefined }) {
  return (
    <td className={`${TD} num`} title={fullTimeUtc(iso)}>
      {formatDateTimeUtc(iso, now)}
    </td>
  );
}

// ---------------------------------------------------------------------------------------------

const POSITION_COLUMNS = [
  "Venue",
  "Account",
  "Symbol",
  "Size",
  "Entry",
  "Mark",
  // The paper ledger's PnL, before fees (the grid list's REALISED is after fees).
  "Unrealised (before fees)",
  "Realised (before fees)",
  "Est. funding",
  "Grid",
] as const;

export function PositionsSection() {
  const positions = usePositions();
  const rows = (positions.data?.accounts ?? []).flatMap((account) =>
    account.positions.map((p) => ({ account, p })),
  );
  return (
    <TableSection
      label="Positions"
      tip="Every open paper position: size, average entry, the current mark, PnL before fees (fees are in each account's Fees) and which grid holds it."
      columns={POSITION_COLUMNS}
      rightAligned={[3, 4, 5, 6, 7, 8]}
      state={{
        pending: positions.isPending,
        error: positions.isError ? positions.error : null,
        empty: rows.length === 0,
      }}
      emptyText="No open positions."
    >
      {rows.map(({ account, p }) => (
        <tr
          key={`${account.venue}|${account.account}|${p.symbol}`}
          data-testid="position-row"
          className="h-7 border-t border-border"
        >
          <td className={TD}>{venueName(account.venue)}</td>
          <td className={TD}>{account.account}</td>
          <td className={`${TD} num font-semibold`}>{p.symbol}</td>
          <td className={`${TD} num text-right`}>{plain(p.size)}</td>
          <td className={`${TD} num text-right`}>{plain(p.entry_price)}</td>
          <td className={`${TD} num text-right`}>{plain(p.mark_price)}</td>
          <td className={`${TD} num text-right`}>{usd2(p.unrealised_pnl)}</td>
          <td className={`${TD} num text-right`}>{usd2(p.realised_pnl)}</td>
          <td className={`${TD} num text-right`}>
            <span className="inline-flex items-center gap-1">
              {usd2(p.funding_estimate_usd)}
              {p.funding_note ? (
                <>
                  <span className="text-[10px] text-muted">unverified</span>
                  <InfoTip
                    text={p.funding_note}
                    label={`About the funding of ${p.symbol} on ${venueName(account.venue)}`}
                  />
                </>
              ) : null}
            </span>
          </td>
          <td className={TD}>{gridsLabel(p.grid_ids)}</td>
        </tr>
      ))}
    </TableSection>
  );
}

// ---------------------------------------------------------------------------------------------

const ORDER_COLUMNS = [
  "Time",
  "Venue",
  "Symbol",
  "Grid",
  "Purpose",
  "Side",
  "Price",
  "Size",
  "Filled",
  "State",
] as const;

export function OpenOrdersSection() {
  const orders = useOrders({ state: "open" });
  const list = orders.data?.orders ?? [];
  return (
    <TableSection
      label="Open orders"
      tip="Every order that is still open or whose outcome is not known yet, newest first (times in UTC, with the date when it is not today)."
      columns={ORDER_COLUMNS}
      rightAligned={[6, 7, 8]}
      state={{
        pending: orders.isPending,
        error: orders.isError ? orders.error : null,
        empty: list.length === 0,
      }}
      emptyText="No open orders."
    >
      {list.map((o) => (
        <tr
          key={`${o.venue}|${o.account}|${o.client_id}`}
          data-testid="order-row"
          className="h-7 border-t border-border"
        >
          <TimeCell iso={o.created_at} now={orders.data?.server_time} />
          <td className={TD}>{venueName(o.venue)}</td>
          <td className={`${TD} num font-semibold`}>{o.symbol}</td>
          <td className={TD}>{gridLabel(o.grid_id)}</td>
          <td className={TD}>{purposeWord(o.purpose)}</td>
          <td className={`${TD} ${SIDE_CLASS[o.side]}`}>{o.side}</td>
          <td className={`${TD} num text-right`}>{plain(o.price)}</td>
          <td className={`${TD} num text-right`}>{plain(o.size)}</td>
          <td className={`${TD} num text-right`}>{plain(o.filled_size)}</td>
          <td className={TD}>
            <span className="inline-flex items-center gap-1">
              {stateWord(o.state)}
              {orderTags(o).map((tag) => (
                <span
                  key={tag}
                  className="rounded border border-warn/40 bg-warn/10 px-1 text-[10px] font-semibold text-warn"
                >
                  {tag}
                </span>
              ))}
            </span>
          </td>
        </tr>
      ))}
    </TableSection>
  );
}

// ---------------------------------------------------------------------------------------------

const FILL_COLUMNS = [
  "Time",
  "Venue",
  "Symbol",
  "Grid",
  "Purpose",
  "Side",
  "Price",
  "Size",
  "Fee",
  "Liquidity",
] as const;

export function RecentFillsSection() {
  const fills = useFills();
  const list = fills.data?.fills ?? [];
  return (
    <TableSection
      label="Recent fills"
      tip="The latest paper fills, newest first (times in UTC, with the date when it is not today). Paper fills are simulated from the venue's real trades."
      columns={FILL_COLUMNS}
      rightAligned={[6, 7, 8]}
      state={{
        pending: fills.isPending,
        error: fills.isError ? fills.error : null,
        empty: list.length === 0,
      }}
      emptyText="No fills yet."
    >
      {list.map((f) => (
        <tr
          key={`${f.venue}|${f.account}|${f.fill_id}`}
          data-testid="fill-row"
          className="h-7 border-t border-border"
        >
          <TimeCell iso={f.ts} now={fills.data?.server_time} />
          <td className={TD}>{venueName(f.venue)}</td>
          <td className={`${TD} num font-semibold`}>{f.symbol}</td>
          <td className={TD}>{gridLabel(f.grid_id)}</td>
          <td className={TD}>{purposeWord(f.purpose)}</td>
          <td className={`${TD} ${SIDE_CLASS[f.side]}`}>{f.side}</td>
          <td className={`${TD} num text-right`}>{plain(f.price)}</td>
          <td className={`${TD} num text-right`}>{plain(f.size)}</td>
          <td className={`${TD} num text-right`}>
            {plain(f.fee)} {f.fee_asset}
          </td>
          <td className={TD}>{f.liquidity}</td>
        </tr>
      ))}
    </TableSection>
  );
}
