import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { resetFeedStore } from "../store/feed";
import { LIGHTER_TIER_TIP } from "../components/market/MarketDataStatus";
import {
  P4_TIME,
  VENUE_IDS,
  VENUE_INFO,
  callsOf,
  engineRoutes,
  jsonResponse,
  makeEngineControl,
  makeMarketStatus,
  makeReconciliation,
  makeStatus,
  marketRoutes,
  mockFetch,
} from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { CONNECTIONS_TIP, SystemMonitoringPage } from "./SystemMonitoringPage";

const SERVER_TIME = makeStatus().server_time;
const serverTimeMinus = (ms: number) => new Date(Date.parse(SERVER_TIME) - ms).toISOString();

function renderPage(
  status = makeStatus(),
  marketStatus = makeMarketStatus(),
  venues = VENUE_INFO,
  overrides = {},
) {
  const fetchMock = mockFetch({
    "GET /api/system/status": () => jsonResponse(200, status),
    "GET /api/venues": () => jsonResponse(200, venues),
    ...marketRoutes(),
    ...engineRoutes(),
    "GET /api/market/status": () => jsonResponse(200, marketStatus),
    ...overrides,
  });
  return { fetchMock, ...renderWithProviders(<SystemMonitoringPage />, { route: "/system" }) };
}

/** The heartbeat table's row for one venue, found by its name cell. */
function row(name: string) {
  const table = screen.getAllByRole("table")[0]!;
  const tr = within(table).getByRole("cell", { name }).closest("tr");
  if (!tr) throw new Error(`no row for ${name}`);
  return tr;
}

/** A row's cell texts in one of the named market tables. */
function cells(tableName: string, rowIndex: number) {
  const table = screen.getByRole("table", { name: tableName });
  const tr = within(table).getAllByRole("row")[rowIndex + 1]!; // + 1: skip the header row
  // As seen on screen: without the hidden text of a cell's ⓘ tooltip.
  return within(tr)
    .getAllByRole("cell")
    .map((c) => {
      const clone = c.cloneNode(true) as Element;
      clone.querySelectorAll('[role="tooltip"]').forEach((tip) => tip.remove());
      return clone.textContent;
    });
}

describe("SystemMonitoringPage", () => {
  beforeEach(() => resetFeedStore());

  it("the reconciliation log is here now; only the charts and the error log wait for Phase 9", () => {
    renderPage();
    expect(screen.queryByText("Coming in Phase 4")).not.toBeInTheDocument();
    const phase9 = screen.getByText("Coming in Phase 9").parentElement!;
    expect(phase9).toHaveTextContent("Latency history, rate-limit usage charts and the error log.");
    expect(phase9).not.toHaveTextContent(/reconciliation/i);
  });

  it("order budgets: every window, used of the engine's share and the venue's limit, and what used it", async () => {
    renderPage();
    await screen.findAllByTestId("budget-row");
    expect(cells("Order budgets", 0)).toEqual([
      "Lighter",
      "main",
      "requests · min",
      "4/30 (venue 60)",
      "orders 2 · cancels 1 · reads 1",
      "0",
    ]);
    expect(cells("Order budgets", 1)).toEqual([
      "Lighter",
      "main",
      "single_cancels · min",
      "1/40 (venue 40)",
      "orders 0 · cancels 1 · reads 0",
      "0",
    ]);
    expect(screen.getByRole("button", { name: "About order budgets" })).toBeInTheDocument();
  });

  it("order budgets: a window with nothing left is flagged, and waiting requests are shown", async () => {
    const control = makeEngineControl();
    const gate = control.rate_budgets[0]!;
    control.rate_budgets = [
      {
        ...gate,
        waiting: 3,
        oldest_wait_s: 4.5,
        windows: [{ ...gate.windows[0]!, used: 30, remaining: 0 }],
      },
    ];
    renderPage(makeStatus(), makeMarketStatus(), VENUE_INFO, {
      "GET /api/engine": () => jsonResponse(200, control),
    });
    await screen.findAllByTestId("budget-row");
    expect(cells("Order budgets", 0)[3]).toBe("30/30 (venue 60)");
    expect(cells("Order budgets", 0)[5]).toBe("3 · oldest 4.5 s");
    const used = within(screen.getByRole("table", { name: "Order budgets" })).getByText(
      "30/30 (venue 60)",
    );
    expect(used).toHaveClass("text-warn");
  });

  it("reconciliation: the runs, then the mismatches with open ones first", async () => {
    renderPage();
    await screen.findAllByTestId("recon-run");
    expect(cells("Reconciliation runs", 0)).toEqual([
      "12:01:00",
      "Lighter main",
      "interval",
      "yes",
      "1",
    ]);
    expect(cells("Reconciliation runs", 1)).toEqual([
      "12:00:03",
      "Lighter main",
      "boot",
      "no: Lighter did not answer in time.",
      "0",
    ]);
    const items = within(screen.getByRole("list", { name: "Mismatches" })).getAllByTestId(
      "mismatch",
    );
    // The open error first, then the resolved warning.
    expect(items[0]).toHaveTextContent(
      "errorposition_mismatchLighter holds 0.790 SOL-PERP; the grids expect 0.395.12:01:00 · open",
    );
    expect(within(items[0]!).getByText("error")).toHaveClass("text-danger");
    expect(items[1]).toHaveTextContent("warningforeign_order");
    expect(items[1]).toHaveTextContent("resolved 12:00:30");
  });

  // Phase 4 review: an open mismatch can be days old; a clock time alone hid that.
  it("reconciliation: a run or mismatch from another day shows its date", async () => {
    const recon = makeReconciliation();
    recon.runs[1] = { ...recon.runs[1]!, started_at: "2026-10-09T08:00:03.000Z" };
    recon.mismatches[1] = { ...recon.mismatches[1]!, created_at: "2026-10-09T08:00:03.400Z" };
    renderPage(makeStatus(), makeMarketStatus(), VENUE_INFO, {
      "GET /api/reconciliation": () => jsonResponse(200, recon),
    });
    await screen.findAllByTestId("recon-run");
    expect(cells("Reconciliation runs", 0)[0]).toBe("12:01:00");
    expect(cells("Reconciliation runs", 1)[0]).toBe("10-09 08:00:03");
    const items = within(screen.getByRole("list", { name: "Mismatches" })).getAllByTestId(
      "mismatch",
    );
    expect(items[0]).toHaveTextContent("10-09 08:00:03 · open");
    expect(within(items[0]!).getByTitle("2026-10-09T08:00:03.400Z")).toBeInTheDocument();
  });

  it("reconciliation: Run now asks the engine to reconcile every account", async () => {
    const { fetchMock } = renderPage(makeStatus(), makeMarketStatus(), VENUE_INFO, {
      "POST /api/reconciliation/run": () => jsonResponse(202, { started: true }),
    });
    const user = userEvent.setup();
    await screen.findAllByTestId("recon-run");
    await user.click(screen.getByRole("button", { name: "Run now" }));
    await waitFor(() =>
      expect(callsOf(fetchMock, "POST", "/api/reconciliation/run")).toHaveLength(1),
    );
  });

  it("reconciliation: says when nothing has run yet, and when nothing is wrong", async () => {
    renderPage(makeStatus(), makeMarketStatus(), VENUE_INFO, {
      "GET /api/reconciliation": () =>
        jsonResponse(200, makeReconciliation({ runs: [], mismatches: [] })),
    });
    expect(await screen.findByText("No reconciliation has run yet.")).toBeVisible();
    expect(screen.getByText("No mismatches.")).toBeVisible();
  });

  it("paper venues: a halted one is named with its reason; none halted shows nothing", async () => {
    const control = makeEngineControl();
    control.paper.halted = [{ venue: "binance", reason: "disk full", since: P4_TIME }];
    renderPage(makeStatus(), makeMarketStatus(), VENUE_INFO, {
      "GET /api/engine": () => jsonResponse(200, control),
    });
    expect(
      await screen.findByText(
        "Paper Binance is halted: disk full. It reloads by itself; orders there are not matched meanwhile. Since 12:01:02 UTC.",
      ),
    ).toBeVisible();
  });

  it("paper venues: no line while every paper venue runs", async () => {
    renderPage();
    await screen.findAllByTestId("budget-row");
    expect(screen.queryByText(/Paper venues/i)).not.toBeInTheDocument();
  });

  it("uses the header's staleness rule in the Connected column: yes / stale / no", async () => {
    renderPage(
      makeStatus({
        venues: VENUE_IDS.map((id) => ({
          id,
          connected: id === "lighter" || id === "binance" || id === "okx",
          latency_ms: id === "lighter" ? 40 : null,
          last_heard_at:
            id === "lighter"
              ? serverTimeMinus(500) // fresh
              : id === "binance"
                ? serverTimeMinus(12_000) // socket open, silent for 12 s
                : null, // okx: connected, never heard; everything else: not connected
        })),
      }),
    );

    await within(row("Lighter")).findByText("yes");
    expect(row("Lighter").querySelector("[data-tone]")).toHaveAttribute("data-tone", "green");

    expect(within(row("Binance")).getByText("stale")).toHaveClass("text-warn");
    expect(row("Binance").querySelector("[data-tone]")).toHaveAttribute("data-tone", "amber");
    expect(row("Binance")).toHaveTextContent("12s ago");

    expect(within(row("OKX")).getByText("stale")).toBeVisible();
    expect(within(row("Hyperliquid")).getByText("no")).toBeVisible();
    expect(row("Hyperliquid").querySelector("[data-tone]")).toHaveAttribute("data-tone", "grey");
  });

  it("explains the Connected column for Phase 2: three venues stream, the rest arrive in Phase 6", () => {
    renderPage();
    expect(
      screen.getByRole("button", { name: "About venue connections" }),
    ).toHaveAccessibleDescription(CONNECTIONS_TIP);
    expect(CONNECTIONS_TIP).toBe(
      "yes = connected and heard from in the last 5 s; stale = connected but silent for longer, so its data may be frozen; no = not connected. Hyperliquid, Lighter and Binance stream market data since Phase 2; the other venues arrive in Phase 6.",
    );
  });

  it("market data: per-venue links, reconnects, subscriptions, markets, REST budget and last error", async () => {
    renderPage();
    await screen.findByRole("table", { name: "Market data venues" });

    expect(cells("Market data venues", 0)).toEqual([
      "Hyperliquid",
      "ready",
      "1/1 up",
      "2",
      "book 5 · trades 0 · candles 0",
      "6",
      "560/600 weight/min",
      "—",
    ]);
    expect(cells("Market data venues", 1)).toEqual([
      "Lighter",
      "loading",
      "—",
      "0",
      "book 0 · trades 0 · candles 0",
      "0",
      "—",
      "—",
    ]);
    // Binance: three links, one down; reconnects are summed over the links.
    expect(cells("Market data venues", 2)).toEqual([
      "Binance",
      "ready",
      "2/3 up",
      "4",
      "book 9 · trades 0 · candles 1",
      "11",
      "1135/1200 weight/min",
      "spot link: connection reset",
    ]);
    // Each link's own state is in the hover text.
    expect(screen.getByText("2/3 up")).toHaveAttribute(
      "title",
      "futures-public: up · 41 ms\nfutures-market: up · 44 ms\nspot: down · connection reset",
    );
  });

  it.each([
    ["standard", "28/30 requests/min · Standard", { limit: 30, unit: "requests" as const }],
    ["premium", "11700/12000 weight/min · Premium", { limit: 12000, unit: "weight" as const }],
  ])(
    "Lighter's REST budget names its unit and the %s account tier, with an explanation (D-078)",
    async (tier, text, budget) => {
      const status = makeMarketStatus();
      status.venues[1] = {
        ...status.venues[0]!,
        id: "lighter",
        rest_budget: {
          limit: budget.limit,
          remaining: budget.limit === 30 ? 28 : 11700,
          window_seconds: 60,
          unit: budget.unit,
        },
      };
      const venues = VENUE_INFO.map((v) =>
        v.id === "lighter" ? { ...v, account_tier: tier as "standard" | "premium" } : v,
      );
      renderPage(makeStatus(), status, venues);
      await screen.findByRole("table", { name: "Market data venues" });
      await waitFor(() => expect(cells("Market data venues", 1)[6]).toBe(text));
      expect(
        screen.getByRole("button", { name: "About the Lighter account tier" }),
      ).toHaveAccessibleDescription(LIGHTER_TIER_TIP);
      // Only Lighter has a tier: Binance's cell is the plain budget.
      expect(cells("Market data venues", 2)[6]).toBe("1135/1200 weight/min");
    },
  );

  it("order books: venue, symbol, resyncs and how long ago each book last updated", async () => {
    renderPage();
    await screen.findByRole("table", { name: "Order books" });
    // Ages are measured against the response's own server_time (12:38:18).
    expect(cells("Order books", 0)).toEqual(["Hyperliquid", "BTC-PERP", "0", "1s ago"]);
    expect(cells("Order books", 1)).toEqual(["Binance", "SOL-USDC-PERP", "1", "3s ago"]);
    expect(cells("Order books", 2)).toEqual(["Binance", "BTC-PERP", "0", "—"]);
    expect(screen.getByRole("button", { name: "About order books" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "About market data" })).toBeInTheDocument();
  });

  it("says when market data is switched off", async () => {
    renderPage(makeStatus(), makeMarketStatus({ enabled: false, venues: [] }));
    expect(
      await screen.findByText(/Market data is switched off \(MARKET_DATA_ENABLED=false\)/),
    ).toBeVisible();
    expect(screen.queryByRole("table", { name: "Order books" })).not.toBeInTheDocument();
  });
});
