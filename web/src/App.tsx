import { QueryClientProvider, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { Suspense, lazy, useEffect } from "react";
import { BrowserRouter, Navigate, Route, Routes, useNavigate } from "react-router";
import { setUnauthorizedHandler } from "./api/client";
import { queryKeys } from "./api/queries";
import { AppShell } from "./components/layout/AppShell";
import { RequireAuth } from "./components/RequireAuth";
import { SESSION_ENDED_STATE, loginPathFor } from "./lib/redirect";
import { AccountsPage } from "./pages/AccountsPage";
import { ArbitragePage } from "./pages/ArbitragePage";
import { GridTradingPage } from "./pages/GridTradingPage";
import { LatencyArbPage } from "./pages/LatencyArbPage";
import { LoginPage } from "./pages/LoginPage";
import { MarketOverviewPage } from "./pages/MarketOverviewPage";
import { NotFoundPage } from "./pages/NotFoundPage";
import { getFeedClient } from "./ws/feed";

// The chart page pulls in the chart library (lightweight-charts), so it loads on first use
// instead of making every page's first load bigger.
const MarketChartPage = lazy(() =>
  import("./pages/MarketChartPage").then((m) => ({ default: m.MarketChartPage })),
);
// The grid editor draws the same chart (and the grid maths with decimal.js): loaded on first use.
const GridEditorPage = lazy(() =>
  import("./pages/GridEditorPage").then((m) => ({ default: m.GridEditorPage })),
);

const editorFallback = <div className="p-2 text-[12px] text-muted">Loading the grid editor…</div>;

// The Live Dashboard's paper views (Phase 4) are only needed when opened: loaded on first use, so
// every other page's first load stays small.
const LiveDashboardPage = lazy(() =>
  import("./pages/LiveDashboardPage").then((m) => ({ default: m.LiveDashboardPage })),
);

// System Monitoring (Phase 4 grew it: order budgets, reconciliation runs) is loaded on first use
// too, which keeps the main bundle under Vite's 500 kB warning.
const SystemMonitoringPage = lazy(() =>
  import("./pages/SystemMonitoringPage").then((m) => ({ default: m.SystemMonitoringPage })),
);

/** Every page of the app. Everything except /login sits behind RequireAuth inside the shell. */
export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/" element={<Navigate to="/grids" replace />} />
      <Route
        element={
          <RequireAuth>
            <AppShell />
          </RequireAuth>
        }
      >
        <Route path="/market" element={<MarketOverviewPage />} />
        <Route
          path="/market/chart"
          element={
            <Suspense fallback={<div className="p-2 text-[12px] text-muted">Loading chart…</div>}>
              <MarketChartPage />
            </Suspense>
          }
        />
        <Route path="/grids" element={<GridTradingPage />} />
        {/* /grids/new?venue=<id>&symbol=<sym>, or a market picker without them; /grids/<id>. */}
        <Route
          path="/grids/new"
          element={
            <Suspense fallback={editorFallback}>
              <GridEditorPage />
            </Suspense>
          }
        />
        <Route
          path="/grids/:gridId"
          element={
            <Suspense fallback={editorFallback}>
              <GridEditorPage />
            </Suspense>
          }
        />
        <Route path="/arbitrage" element={<ArbitragePage />} />
        <Route path="/latency" element={<LatencyArbPage />} />
        <Route
          path="/dashboard"
          element={
            <Suspense
              fallback={<div className="p-2 text-[12px] text-muted">Loading the dashboard…</div>}
            >
              <LiveDashboardPage />
            </Suspense>
          }
        />
        <Route
          path="/system"
          element={
            <Suspense
              fallback={
                <div className="p-2 text-[12px] text-muted">Loading system monitoring…</div>
              }
            >
              <SystemMonitoringPage />
            </Suspense>
          }
        />
        <Route path="/accounts" element={<AccountsPage />} />
        <Route path="*" element={<NotFoundPage />} />
      </Route>
    </Routes>
  );
}

/**
 * Connects the API client's "signed out" hook (any 401, or WS close 4401) to the app: stop the
 * live feed, forget all cached data from the old session, and go to the login page, remembering
 * where the user was so they come back there after signing in.
 */
function UnauthorizedBridge() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  useEffect(() => {
    setUnauthorizedHandler(() => {
      // This also runs for a visitor who never signed in (their GET /api/auth/me is a 401 too).
      // Only a session that really existed (the operator is cached) gets the "your session
      // ended" notice on the login page. Read it before clear() wipes the cache.
      const wasSignedIn = queryClient.getQueryData(queryKeys.me) !== undefined;
      getFeedClient().stop();
      queryClient.clear();
      const { pathname, search } = window.location;
      if (!pathname.startsWith("/login")) {
        navigate(loginPathFor(pathname + search), {
          replace: true,
          state: wasSignedIn ? SESSION_ENDED_STATE : undefined,
        });
      }
    });
    return () => setUnauthorizedHandler(null);
  }, [navigate, queryClient]);

  return null;
}

export function App({ queryClient }: { queryClient: QueryClient }) {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <UnauthorizedBridge />
        <AppRoutes />
      </BrowserRouter>
    </QueryClientProvider>
  );
}
