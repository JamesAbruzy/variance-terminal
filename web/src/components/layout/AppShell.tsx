import { Outlet, useLocation } from "react-router";
import { useMarketListRefresh } from "../../hooks/useMarketListRefresh";
import { useFeedStore } from "../../store/feed";
import { useFeed } from "../../ws/useFeed";
import { LeaseBanner } from "../engine/EngineBanners";
import { KillBanner } from "../engine/KillSwitch";
import { LeaveGuardDialog } from "../LeaveGuardDialog";
import { PageErrorBoundary } from "../PageErrorBoundary";
import { Header } from "./Header";
import { Sidebar } from "./Sidebar";

/**
 * Sidebar + header around every signed-in page. Also owns the live WebSocket feed, and refetches
 * the market list when the feed reconnects or a venue comes back (useMarketListRefresh).
 */
export function AppShell() {
  useFeed();
  useMarketListRefresh();
  const fatalError = useFeedStore((s) => s.fatalError);
  const { pathname } = useLocation();

  return (
    // min-w-[640px]: the minimum supported window width (D-029). Narrower windows scroll the
    // page sideways instead of squeezing the header until its items overlap.
    <div className="flex h-full min-h-0 min-w-[640px]">
      <Sidebar />
      <div className="flex min-w-0 flex-1 flex-col">
        <Header />
        {/* While the kill switch runs, every page says so (D-126). */}
        <KillBanner />
        {/* So does an engine without the trading lease: it trades nothing (Phase 4 review). */}
        <LeaseBanner />
        {fatalError ? (
          <div
            role="alert"
            className="border-b border-danger/40 bg-danger/10 px-3 py-1 text-[12px] text-danger"
          >
            {fatalError}
          </div>
        ) : null}
        <main className="min-h-0 flex-1 overflow-auto bg-panel p-2">
          {/* A crash while drawing one page replaces only that page; moving to another resets it. */}
          <PageErrorBoundary resetKey={pathname}>
            <Outlet />
          </PageErrorBoundary>
        </main>
        {/* "Leave without saving?" for the sidebar and the editor's Back (D-090). */}
        <LeaveGuardDialog />
      </div>
    </div>
  );
}
