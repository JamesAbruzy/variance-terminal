// Live Dashboard (Phase 4 §12.6): the paper accounts, their positions, the open orders and the
// recent fills. The full dashboard (equity across venues and accounts, PnL by strategy, alerts)
// arrives in Phase 9.

import { PageHeading } from "../components/PagePlaceholder";
import { PaperAccountsSection } from "../components/trading/PaperAccounts";
import {
  OpenOrdersSection,
  PositionsSection,
  RecentFillsSection,
} from "../components/trading/TradingTables";

export const DASHBOARD_NOTE =
  "Paper accounts in PAPER mode. The full dashboard arrives in Phase 9.";

export function LiveDashboardPage() {
  return (
    <div className="flex flex-col gap-2">
      <section className="flex flex-col gap-1 rounded border border-border bg-bg p-2">
        <PageHeading
          title="Live dashboard"
          tip="Everything at a glance: equity, PnL per strategy, positions, fills and alerts."
          description="The paper accounts' equity and PnL, their open positions, open orders and recent fills."
        />
        <p className="m-0 text-[12px] text-muted">{DASHBOARD_NOTE}</p>
      </section>
      <PaperAccountsSection />
      <PositionsSection />
      <OpenOrdersSection />
      <RecentFillsSection />
    </div>
  );
}
