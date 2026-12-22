import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { queryKeys } from "../api/queries";
import type { GridOut } from "../api/types";
import {
  ARM_LIVE_REFUSED,
  ARM_SELLS_UNKNOWN,
  ARM_TEXT,
  DISARM_TEXT,
  DISCORD_TIP,
  PARK_TEXT,
  REARM_TEXT,
} from "../components/engine/EnginePanels";
import { SETTINGS_NEED_LEASE } from "../lib/engineUi";
import { EST_FUNDING_TIP } from "../lib/gridRuntime";
import { applyGridsRuntime, resetEngineStore } from "../store/engine";
import { resetFeedStore, useFeedStore } from "../store/feed";
import { GRID_STATUSES } from "../lib/gridUi";
import { MAX_MARKET_ROWS } from "../lib/markets";
import {
  BTC_DYNAMIC_CONFIG,
  LIT_BIN_CONFIG,
  MARKET_LISTINGS,
  P4_TIME,
  SAVED_GRIDS,
  SOL_GRID_CONFIG,
  callsOf,
  clashNote,
  engineRoutes,
  errorResponse,
  gridRoutes,
  jsonResponse,
  makeEngineControl,
  makeGridOut,
  makeGridsRuntimeMessage,
  makeHeartbeat,
  makeMarketTicker,
  makeMarkets,
  makeRunningRuntime,
  makeRuntime,
  makeStatus,
  marketRoutes,
  mockFetch,
  noContent,
  sentJson,
} from "../test/fixtures";
import { LocationProbe } from "../test/LocationProbe";
import { renderWithProviders } from "../test/render";
import {
  ADOPT_TIP,
  CANCEL_TIP,
  DELETE_BLOCKED_TIP,
  EDIT_RUNNING_TITLE,
  GridTradingPage,
  ON_TIP,
  RUNNING_EMPTY,
} from "./GridTradingPage";

const STATUS_LABELS = [
  "ENGINE",
  "MODE",
  "GRIDS",
  "OPEN ORDERS",
  "RATE BUDGET",
  "PARKED EXITS",
  "AUTO-RESUME",
];

const COLUMNS = [
  "ON",
  "SYMBOL",
  "VENUE",
  "ACCOUNT",
  "TYPE",
  "LEV",
  "GRID",
  "MID",
  "24H VOL",
  "RANGE",
  "LEVELS",
  "OPEN",
  "INVENTORY",
  "CYCLES",
  "REALISED",
  "REGIME",
  "SIGNAL",
  "STATUS",
];

/** The engine's routes for this page; `grids` are the saved grids (none by default). */
function routes(grids = [] as readonly GridOut[], overrides = {}) {
  return {
    "GET /api/system/status": () => jsonResponse(200, makeStatus()),
    ...marketRoutes(),
    ...engineRoutes(),
    ...gridRoutes(grids),
    ...overrides,
  };
}

/** A cell's text as seen on screen: without the hidden text of its ⓘ tooltips and sr-only hints. */
function visibleText(el: Element): string {
  const clone = el.cloneNode(true) as Element;
  clone.querySelectorAll('[role="tooltip"], .sr-only').forEach((n) => n.remove());
  return clone.textContent ?? "";
}

describe("GridTradingPage", () => {
  beforeEach(() => {
    resetFeedStore();
    mockFetch(routes());
  });

  it("renders the 7 engine status cells with their values", async () => {
    renderWithProviders(<GridTradingPage />, { route: "/grids" });

    const cells = screen.getAllByTestId("status-cell");
    expect(cells).toHaveLength(7);
    cells.forEach((cell, i) => {
      expect(cell).toHaveTextContent(STATUS_LABELS[i]!);
      // Every cell has its own ⓘ explanation, named after the cell ("About open orders").
      expect(
        within(cell).getByRole("button", { name: `About ${STATUS_LABELS[i]!.toLowerCase()}` }),
      ).toBeInTheDocument();
    });

    // Values arrive from /api/system/status (feed is offline in this test).
    expect(await screen.findByText("DISARMED")).toBeInTheDocument();
    const values = cells.map((cell) => cell.lastElementChild?.textContent);
    expect(values).toEqual(["DISARMED", "PAPER", "0/0", "0", "—", "0", "OFF"]);
  });

  it("renders every grid table column header, in order, plus an actions column", async () => {
    renderWithProviders(<GridTradingPage />, { route: "/grids" });

    const headers = screen.getAllByRole("columnheader");
    expect(headers.map((h) => h.textContent)).toEqual([...COLUMNS, "Actions"]);
    const empty = await screen.findByText(RUNNING_EMPTY);
    expect(RUNNING_EMPTY).toBe("No grids yet. Pick a market under All markets, or press New grid.");
    // Sticky at the left edge, so it stays readable while the wide table scrolls sideways.
    expect(empty).toHaveClass("sticky", "left-2", "inline-block");
    expect(empty.closest("td")).toHaveClass("text-left");
    expect(empty.closest("td")).not.toHaveClass("text-center");
  });

  it("gives every ⓘ on the page its own name (screen readers list buttons by name)", () => {
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const names = screen
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? "")
      .filter((name) => name.startsWith("About "));
    // Page heading + 7 status cells + heartbeat line + "Markets & grids" + the 4 engine panels.
    expect(names).toHaveLength(14);
    expect(new Set(names).size).toBe(names.length);
    expect(names).toContain("About grid trading");
    expect(names).toContain("About markets & grids");
    expect(names).toContain("About the engine heartbeat");
    for (const panel of [
      "arm the grid engine",
      "re-arm after a restart",
      "discord webhook",
      "park far exits",
    ]) {
      expect(names).toContain(`About ${panel}`);
    }
    expect(screen.queryByRole("button", { name: "More info" })).not.toBeInTheDocument();
  });

  it("has the tabs, venue filter, search box and a New grid link to the editor", async () => {
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });

    const running = await screen.findByRole("tab", { name: "Running grids (0)" });
    expect(running).toHaveAttribute("aria-selected", "true");
    await user.click(await screen.findByRole("tab", { name: "Perpetual (20)" }));
    expect(screen.getByRole("tab", { name: "Perpetual (20)" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(running).toHaveAttribute("aria-selected", "false");

    const filter = screen.getByRole("group", { name: "Venue filter" });
    expect(within(filter).getAllByRole("button")).toHaveLength(8); // All + 7 venues
    await user.click(within(filter).getByRole("button", { name: "Lighter" }));
    expect(within(filter).getByRole("button", { name: "Lighter" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    const search = screen.getByPlaceholderText("search symbol…");
    // The input itself has outline-none, so its pill must show keyboard focus (WCAG 2.4.7),
    // and its resting border must be a visible 3:1 edge (WCAG 1.4.11).
    expect(search.closest("label")).toHaveClass(
      "border-input-border",
      "focus-within:border-primary",
      "focus-within:ring-1",
      "focus-within:ring-primary",
    );
    // Phase 3: the editor exists, so "New grid" is a working link (it opens the market picker).
    expect(screen.getByRole("link", { name: "New grid" })).toHaveAttribute("href", "/grids/new");
  });

  it("shows unknown values, not stale ones, once the latest status poll fails", async () => {
    const { queryClient } = renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await screen.findByText("DISARMED")).toBeInTheDocument();

    // The engine goes away: the proxy answers 502 without the engine's error envelope.
    mockFetch({ "GET /api/system/status": () => errorResponse(502, "http_error", "Bad Gateway") });
    await act(() => queryClient.refetchQueries());

    await waitFor(() => expect(screen.queryByText("DISARMED")).not.toBeInTheDocument());
    const values = screen.getAllByTestId("status-cell").map((c) => c.lastElementChild?.textContent);
    expect(values).toEqual(["—", "—", "—", "—", "—", "—", "—"]);
  });

  it("shows the heartbeat line as OFFLINE while the feed is not connected", () => {
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    // role="group" makes the aria-label count (a named plain <div> is ignored by screen readers).
    const heartbeat = screen.getByRole("group", { name: "Engine heartbeat" });
    expect(within(heartbeat).getByText("OFFLINE")).toBeInTheDocument();
  });

  it("shows the heartbeat line as CONNECTED (never 'LIVE') once heartbeats arrive", () => {
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      }),
    );
    const heartbeat = screen.getByRole("group", { name: "Engine heartbeat" });
    expect(within(heartbeat).getByText("CONNECTED")).toHaveClass("text-ok");
    // LIVE is reserved for the trading mode; this paper-mode page must not show it anywhere.
    expect(screen.queryByText("LIVE")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "About the engine heartbeat" })).toBeInTheDocument();
  });

  it("tabs follow the ARIA tabs pattern: arrow keys, Home/End, one Tab stop, a labelled panel", async () => {
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const tab = (name: string) => screen.getByRole("tab", { name });
    const expectSelected = (name: string) => {
      expect(tab(name)).toHaveAttribute("aria-selected", "true");
      expect(tab(name)).toHaveFocus();
      // Roving tabindex: only the selected tab is reachable with Tab.
      const stops = screen.getAllByRole("tab").filter((t) => t.tabIndex === 0);
      expect(stops).toEqual([tab(name)]);
      // The panel is labelled by the selected tab and is the one every tab controls.
      const panel = screen.getByRole("tabpanel", { name });
      for (const t of screen.getAllByRole("tab")) {
        expect(t).toHaveAttribute("aria-controls", panel.id);
      }
      expect(within(panel).getByRole("table")).toBeInTheDocument();
    };

    await screen.findByRole("tab", { name: "All markets (24)" }); // the counts have loaded
    await screen.findByRole("tab", { name: "Running grids (0)" });
    tab("Running grids (0)").focus();
    await user.keyboard("{ArrowRight}");
    expectSelected("All markets (24)");
    expect(await screen.findByRole("link", { name: "HYPE/USDC" })).toBeVisible();

    await user.keyboard("{End}");
    expectSelected("Perpetual (20)");
    await user.keyboard("{Home}");
    expectSelected("Running grids (0)");
    await user.keyboard("{ArrowLeft}"); // wraps from the first tab to the last
    expectSelected("Perpetual (20)");
    await user.keyboard("{ArrowRight}"); // and from the last back to the first
    expectSelected("Running grids (0)");

    // Tab leaves the tab list (it does not walk through every tab).
    await user.tab();
    expect(screen.getAllByRole("tab").some((t) => t === document.activeElement)).toBe(false);
  });

  it("counts the markets on each tab, with the reference's 'N perp · M spot' summary", async () => {
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    // Before the list arrives: no number at all, rather than a misleading "(0)".
    expect(screen.getByRole("tab", { name: "All markets" })).toBeInTheDocument();
    expect(screen.queryByTestId("market-counts")).not.toBeInTheDocument();

    // The fixtures: 24 markets, 20 perps and 4 spot, on 3 venues.
    expect(await screen.findByRole("tab", { name: "All markets (24)" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Spot (4)" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Perpetual (20)" })).toBeInTheDocument();
    expect(await screen.findByRole("tab", { name: "Running grids (0)" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    const summary = screen.getByTestId("market-counts");
    // Lower case in the DOM (screen readers), upper case on screen like the reference.
    expect(summary).toHaveTextContent("20 perp · 4 spot across 3 venues");
    expect(summary).toHaveClass("uppercase");
  });

  it("shows no counts when the market list cannot load", async () => {
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      "GET /api/market/markets": () =>
        errorResponse(503, "database_unavailable", "The database is not reachable."),
    });
    const { queryClient } = renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() =>
      expect(queryClient.getQueryState(["market", "markets"])?.status).toBe("error"),
    );
    expect(screen.getByRole("tab", { name: "Spot" })).toBeInTheDocument();
    expect(screen.queryByTestId("market-counts")).not.toBeInTheDocument();
  });

  it("shows each MID at its market's precision: padded to the tick, never rounded", async () => {
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...marketRoutes(),
      "GET /api/market/tickers": () =>
        jsonResponse(200, {
          tickers: [
            // Binance spot sends 8 decimals; SOL/USDT ticks 0.01.
            makeMarketTicker("binance", "SOL/USDT", { mid: "83034.33500000" }),
            makeMarketTicker("binance", "SOL/USDC", { mid: "83034.33000000" }),
            // Hyperliquid spot: 3 decimals at ~86 (5 significant figures).
            makeMarketTicker("hyperliquid", "HYPE/USDC", { mid: "86.2" }),
          ],
          server_time: "2026-10-10T12:38:18.000Z",
        }),
    });
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.click(await screen.findByRole("tab", { name: "Spot (4)" }));
    const panel = screen.getByRole("tabpanel");
    const midOf = async (symbol: string) => {
      const row = (await within(panel).findByRole("link", { name: symbol })).closest("tr")!;
      return within(row).getAllByRole("cell")[7]!.textContent;
    };
    await waitFor(async () => expect(await midOf("SOL/USDT")).toBe("83,034.335"));
    expect(await midOf("SOL/USDC")).toBe("83,034.33");
    expect(await midOf("HYPE/USDC")).toBe("86.200");
    expect(await midOf("LIT/USDC")).toBe("—"); // no ticker
  });

  it("All markets: the engine's markets, highest volume first, market columns filled, the rest —", async () => {
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.click(await screen.findByRole("tab", { name: "All markets (24)" }));

    const panel = screen.getByRole("tabpanel", { name: "All markets (24)" });
    await within(panel).findByRole("link", { name: "HYPE/USDC" });
    const rows = within(panel).getAllByRole("row").slice(1); // skip the header row
    expect(rows).toHaveLength(MARKET_LISTINGS.length);

    // Binance BTC-PERP has the highest 24h volume in the fixtures.
    const first = within(rows[0]!)
      .getAllByRole("cell")
      .map((c) => c.textContent);
    expect(first).toEqual([
      "—", // ON
      "BTC-PERP",
      "Binance",
      "—", // ACCOUNT
      "Perp · USDT",
      "—", // LEV
      "—", // GRID
      "109.675", // MID: at least the tick's decimals (0.10 -> 1), never rounded
      "$9B", // 24H VOL, compact
      ...Array<string>(9).fill("—"), // RANGE ... STATUS
      "New grid", // actions: a link to the editor on this market
    ]);
    expect(
      within(rows[0]!).getByRole("link", { name: "New grid on BTC-PERP, Binance" }),
    ).toHaveAttribute("href", "/grids/new?venue=binance&symbol=BTC-PERP");
    // A Binance USDC-margined perp says so in TYPE.
    const usdc = within(panel).getByRole("link", { name: "SOL-USDC-PERP" }).closest("tr")!;
    expect(usdc).toHaveTextContent("Perp · USDC");
    // Markets without a volume come last.
    expect(within(rows[rows.length - 1]!).getAllByRole("cell")[8]).toHaveTextContent("—");
    // "Market data arrives in Phase 2" is gone everywhere.
    expect(screen.queryByText(/arrives in Phase 2/)).not.toBeInTheDocument();
  });

  it("Spot and Perpetual tabs filter by type; the venue filter and the search apply", async () => {
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    // The symbol links (each market row also has a "New grid on …" link).
    const marketLinks = () =>
      within(screen.getByRole("tabpanel"))
        .queryAllByRole("link")
        .filter((a) => !a.getAttribute("aria-label")?.startsWith("New grid"))
        .map((a) => a.textContent);

    await user.click(await screen.findByRole("tab", { name: "Spot (4)" }));
    await screen.findByRole("link", { name: "HYPE/USDC" });
    // Highest volume first (HYPE/USDC has one), then the rest by symbol.
    expect(marketLinks()).toEqual(["HYPE/USDC", "LIT/USDC", "SOL/USDC", "SOL/USDT"]);

    await user.click(screen.getByRole("tab", { name: "Perpetual (20)" }));
    await user.click(
      within(screen.getByRole("group", { name: "Venue filter" })).getByRole("button", {
        name: "Lighter",
      }),
    );
    expect(marketLinks()).toHaveLength(6);
    expect(marketLinks()).not.toContain("LIT/USDC");

    await user.type(screen.getByPlaceholderText("search symbol…"), "prl");
    expect(marketLinks()).toEqual(["PRL-PERP"]);

    await user.clear(screen.getByPlaceholderText("search symbol…"));
    await user.type(screen.getByPlaceholderText("search symbol…"), "nothing-like-this");
    expect(screen.getByText("No market matches these filters.")).toBeVisible();
  });

  it("a symbol opens its chart", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <>
        <GridTradingPage />
        <LocationProbe />
      </>,
      { route: "/grids" },
    );
    await user.click(screen.getByRole("tab", { name: /^Spot/ }));
    await user.click(await screen.findByRole("link", { name: "SOL/USDT" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/market/chart?venue=binance&symbol=SOL%2FUSDT",
    );
  });

  // getAllByText with an `a` selector checks the same 200 links as getAllByRole("link") at a
  // fraction of the cost (role queries walk the accessibility tree: ~550 ms against 3-4 ms), and
  // the explicit timeout is a backstop for a loaded machine (Phase 4 review: it timed out once).
  it("renders at most 200 rows and says how many there are", { timeout: 15_000 }, async () => {
    const many = Array.from({ length: 230 }, (_, i) => ({
      ...MARKET_LISTINGS[0]!,
      venue: "binance" as const,
      symbol: `C${i}-PERP`,
      venue_symbol: `C${i}USDT`,
      base: `C${i}`,
    }));
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...marketRoutes(),
      "GET /api/market/markets": () => jsonResponse(200, makeMarkets({ markets: many })),
      "GET /api/market/tickers": () =>
        jsonResponse(200, {
          tickers: [makeMarketTicker("hyperliquid", "BTC-PERP")],
          server_time: "2026-10-10T12:38:18.000Z",
        }),
    });
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.click(screen.getByRole("tab", { name: /^All markets/ }));

    expect(
      await screen.findByText(
        `Showing ${MAX_MARKET_ROWS} of 230 markets. Narrow the search to see more.`,
      ),
    ).toBeVisible();
    expect(screen.getAllByText(/^C\d+-PERP$/, { selector: "a" })).toHaveLength(MAX_MARKET_ROWS);
  });

  it("says so when market data is switched off on the engine", async () => {
    const off = makeMarkets({ markets: [] });
    off.venues = off.venues.map((v) => ({ ...v, state: "disabled" as const, market_count: 0 }));
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...marketRoutes(),
      "GET /api/market/markets": () => jsonResponse(200, off),
    });
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.click(screen.getByRole("tab", { name: /^All markets/ }));
    expect(
      await screen.findByText(
        "Market data is switched off on the engine (MARKET_DATA_ENABLED=false).",
      ),
    ).toBeVisible();
  });

  it("shows the engine's error when the market list cannot load", async () => {
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      "GET /api/market/markets": () =>
        errorResponse(503, "database_unavailable", "The database is not reachable."),
      "GET /api/market/tickers": () =>
        jsonResponse(200, { tickers: [], server_time: "2026-10-10T12:38:18.000Z" }),
    });
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.click(screen.getByRole("tab", { name: /^Perpetual/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load markets: The database is not reachable.",
    );
  });
});

describe("GridTradingPage: grid rows (Phase 4)", () => {
  beforeEach(() => {
    resetFeedStore();
    resetEngineStore();
  });

  const gridRows = () => within(screen.getByRole("tabpanel")).queryAllByTestId("grid-row");
  const cellsOf = (row: HTMLElement) => within(row).getAllByRole("cell").map(visibleText);
  const rowOf = (id: number) =>
    within(screen.getByRole("tabpanel"))
      .getAllByTestId("grid-row")
      .find((r) => r.getAttribute("data-grid-id") === String(id))!;

  /** Grid 1 (SOL) running with the contract's example figures; grid 2 never ran; grid 3 bin. */
  const RUNNING: GridOut[] = [
    makeGridOut(1, SOL_GRID_CONFIG, {
      enabled: true,
      status: "running",
      runtime: makeRunningRuntime(),
    }),
    makeGridOut(2, BTC_DYNAMIC_CONFIG, { revision: 3 }),
    makeGridOut(3, LIT_BIN_CONFIG),
  ];

  it("Running grids shows every column from each grid's runtime", async () => {
    mockFetch(routes(RUNNING));
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    await waitFor(() => expect(cellsOf(rowOf(1))[7]).toBe("109.675"));

    // The contract's running example: 5 of 8 orders open, $42 of SOL held, 14 cycles, $3.21.
    expect(cellsOf(rowOf(1))).toEqual([
      "", // ON: a switch and its ⓘ
      "SOL-PERP",
      "Lighter",
      "main",
      "perp",
      "1x",
      "static",
      "109.675",
      "$88M",
      "104.150–117.776", // the runtime range, padded to the tick (0.001)
      "12",
      "5/8", // OPEN: open orders / the grid's order cap
      "$42", // INVENTORY: what the position is worth now
      "14", // CYCLES
      "$3.21est. funding -$0.01", // REALISED, and the unverified funding estimate under it
      "—", // REGIME (Phase 9)
      "off", // SIGNAL: no indicators
      "running",
      "EditCancelDelete",
    ]);
    // A grid that never ran: no cap, nothing held, no fill yet ("—", not "$0.00").
    const btc = cellsOf(rowOf(2));
    expect(btc.slice(6, 7)).toEqual(["dynamic · trailing ↻0"]);
    expect(btc.slice(9, 18)).toEqual([
      "60,581.0–82,342.0",
      "66",
      "0/—",
      "—",
      "0",
      "—",
      "—",
      "—",
      "stopped",
    ]);
    // The bin grid keeps its range and levels from the grid maths until it runs.
    expect(cellsOf(rowOf(3)).slice(9, 11)).toEqual(["3.9782–4.1608", "10"]);
  });

  it("a dynamic grid's GRID column counts its range moves, and RANGE follows the moved range", async () => {
    mockFetch(
      routes([
        makeGridOut(2, BTC_DYNAMIC_CONFIG, {
          enabled: true,
          status: "rebalancing",
          runtime: makeRunningRuntime({
            status: "rebalancing",
            rebalance_count: 23,
            range_min: "61200",
            range_max: "83100.5",
            status_reason: "Moving the range to follow the price.",
          }),
        }),
      ]),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(1));
    const cells = cellsOf(rowOf(2));
    expect(cells[6]).toBe("dynamic · trailing ↻23");
    expect(cells[9]).toBe("61,200.0–83,100.5");
    // The status pill, with the engine's one-sentence reason in an ⓘ next to it: reachable by
    // keyboard and touch, not only as a mouse-hover title.
    expect(within(rowOf(2)).getByText("rebalancing")).toBeVisible();
    expect(
      within(rowOf(2)).getByRole("button", { name: "Why grid 2 is rebalancing" }),
    ).toHaveAccessibleDescription("Moving the range to follow the price.");
  });

  it("a status without a reason has no ⓘ", async () => {
    mockFetch(routes(RUNNING));
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    expect(within(rowOf(1)).queryByRole("button", { name: /^Why grid 1/ })).not.toBeInTheDocument();
  });

  it("explains the estimated funding: not in the balance or in realised PnL", async () => {
    mockFetch(routes(RUNNING));
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    expect(
      within(rowOf(1)).getByRole("button", { name: "About grid 1's estimated funding" }),
    ).toHaveAccessibleDescription(EST_FUNDING_TIP);
    // No estimate, no line.
    expect(within(rowOf(2)).queryByText(/est\. funding/)).not.toBeInTheDocument();
  });

  it("prefers the pushed grids_runtime figures while the feed is green", async () => {
    mockFetch(routes(RUNNING));
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    expect(cellsOf(rowOf(1))[13]).toBe("14");

    // A newer summary arrives over the WebSocket: 15 cycles, 6 orders open.
    act(() => {
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      });
      applyGridsRuntime(
        makeGridsRuntimeMessage([
          {
            id: 1,
            enabled: true,
            runtime: makeRunningRuntime({
              cycles: 15,
              open_orders: 6,
              updated_at: "2026-10-11T12:01:05.000Z",
            }),
          },
        ]),
        Date.now(),
      );
    });
    expect(cellsOf(rowOf(1))[13]).toBe("15");
    expect(cellsOf(rowOf(1))[11]).toBe("6/8");

    // The feed goes offline: the polled grid list applies again.
    act(() => useFeedStore.setState({ wsState: "closed" }));
    expect(cellsOf(rowOf(1))[13]).toBe("14");
  });

  it("the ON switch switches a grid on, and says why when the engine refuses", async () => {
    let refuse = true;
    const fetchMock = mockFetch(
      routes(RUNNING, {
        "POST /api/grids/2/enable": () =>
          refuse
            ? jsonResponse(409, {
                error: {
                  code: "grid_cannot_start",
                  message: "Grid 2 cannot start.",
                  reasons: [
                    "Grid 4 already trades BTC-PERP on Hyperliquid with account main: one switched-on grid per market and account until per-grid sub-accounts (Phase 5).",
                  ],
                  issues: [
                    {
                      code: "take_profit_below_fees",
                      severity: "error",
                      message: "A 1 bps take-profit does not cover the maker fee on BTC-PERP.",
                      rung: null,
                    },
                  ],
                },
              })
            : jsonResponse(200, { ...RUNNING[1]!, enabled: true, status: "disarmed" }),
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    const on = within(rowOf(2)).getByRole("switch", {
      name: "Switch on the BTC-PERP grid on Hyperliquid",
    });
    expect(on).toBeEnabled();
    expect(on).toHaveAttribute("aria-checked", "false");

    await user.click(on);
    // The refusal sits in a line right under the row, with every reason and issue.
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Grid 2 cannot start.");
    expect(alert).toHaveTextContent("Grid 4 already trades BTC-PERP on Hyperliquid");
    expect(alert).toHaveTextContent("A 1 bps take-profit does not cover the maker fee");
    expect(alert.closest("tr")).toHaveAttribute("data-testid", "grid-row-refusal");
    expect(callsOf(fetchMock, "POST", "/api/grids/2/enable")).toHaveLength(1);

    refuse = false;
    await user.click(on);
    await waitFor(() => expect(screen.queryByTestId("grid-row-refusal")).not.toBeInTheDocument());
    expect(callsOf(fetchMock, "POST", "/api/grids/2/enable")).toHaveLength(2);
  });

  it("switching on settings that would fire the stop asks; only Switch on anyway confirms", async () => {
    const message =
      "Switching grid 2 on applies its saved settings. Grid 2: with these settings the stop loss would be 61000, at or above the price 60950: it would fire at once and sell the 0.01 BTC the grid holds. Move the range or the stop loss below the price, or switch it on with confirm_stop=true to accept that.";
    const fetchMock = mockFetch(
      routes(RUNNING, {
        "POST /api/grids/2/enable": () => errorResponse(409, "grid_stop_would_fire", message),
        "POST /api/grids/2/enable?confirm_stop=true": () =>
          jsonResponse(200, { ...RUNNING[1]!, enabled: true, status: "disarmed", warnings: [] }),
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    const on = within(rowOf(2)).getByRole("switch", {
      name: "Switch on the BTC-PERP grid on Hyperliquid",
    });

    await user.click(on);
    // The engine's question sits under the row; it is not shown as a plain refusal.
    let ask = await screen.findByTestId("grid-row-stop-ask");
    expect(within(ask).getByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByTestId("grid-row-refusal")).not.toBeInTheDocument();
    // Keep it off sends nothing more.
    await user.click(within(ask).getByRole("button", { name: "Keep it off" }));
    expect(screen.queryByTestId("grid-row-stop-ask")).not.toBeInTheDocument();
    expect(callsOf(fetchMock, "POST", "/api/grids/2/enable")).toHaveLength(1);

    await user.click(on);
    ask = await screen.findByTestId("grid-row-stop-ask");
    await user.click(
      within(ask).getByRole("button", {
        name: "Switch on the BTC-PERP grid on Hyperliquid anyway: its stop loss fires at once",
      }),
    );
    await waitFor(() => expect(screen.queryByTestId("grid-row-stop-ask")).not.toBeInTheDocument());
    const calls = callsOf(fetchMock, "POST", "/api/grids/2/enable").map(([input]) => String(input));
    expect(calls).toEqual([
      "/api/grids/2/enable",
      "/api/grids/2/enable",
      "/api/grids/2/enable?confirm_stop=true",
    ]);
    expect(screen.queryByTestId("grid-row-refusal")).not.toBeInTheDocument();
  });

  it("switching off a grid with orders or a position asks first; Keep it on sends nothing", async () => {
    const fetchMock = mockFetch(routes(RUNNING));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    const on = within(rowOf(1)).getByRole("switch", {
      name: "Switch on the SOL-PERP grid on Lighter",
    });
    expect(on).toHaveAttribute("aria-checked", "true");

    await user.click(on);
    let dialog = screen.getByRole("dialog", { name: "Switch the grid off?" });
    expect(dialog).toHaveTextContent(
      "Switch the SOL-PERP grid off? Its 5 open orders are cancelled; its 0.395 SOL position stays.",
    );
    await user.click(within(dialog).getByRole("button", { name: "Keep it on" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(callsOf(fetchMock, "POST", "/api/grids/1/disable")).toHaveLength(0);

    await user.click(on);
    dialog = screen.getByRole("dialog", { name: "Switch the grid off?" });
    await user.click(within(dialog).getByRole("button", { name: "Switch off" }));
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/grids/1/disable")).toHaveLength(1));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("switching off a grid with no orders and no position needs no confirm", async () => {
    const idle = makeGridOut(3, LIT_BIN_CONFIG, {
      enabled: true,
      status: "disarmed",
      runtime: makeRuntime({ status: "disarmed", mode: "observe" }),
    });
    const fetchMock = mockFetch(routes([idle]));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(1));
    await user.click(within(rowOf(3)).getByRole("switch"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/grids/3/disable")).toHaveLength(1));
  });

  /** The feed is green, with a grids_runtime push for the given grids (arrived "now"). */
  const push = (grids: Parameters<typeof makeGridsRuntimeMessage>[0]) =>
    act(() => {
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      });
      applyGridsRuntime(makeGridsRuntimeMessage(grids), Date.now());
    });

  // The review's repro: switching on or off leaves runtime.updated_at unchanged, and the pushes
  // that follow still carry the old `enabled` for 1-2 s. The switch must follow the answer.
  it("the ON switch follows a switch ON at once; a later push that still says off cannot flip it back", async () => {
    const at = "2026-10-11T14:08:31.726Z";
    const off = makeGridOut(2, BTC_DYNAMIC_CONFIG, {
      runtime: makeRuntime({ updated_at: at }),
    });
    // The fixture's engine answers like a DISARMED engine: enabled, status disarmed, and the
    // same runtime updated_at.
    mockFetch(routes([off]));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(1));
    push([{ id: 2, enabled: false, runtime: makeRuntime({ updated_at: at }) }]);
    const on = within(rowOf(2)).getByRole("switch");
    expect(on).toHaveAttribute("aria-checked", "false");

    await user.click(on);
    await waitFor(() => expect(on).toHaveAttribute("aria-checked", "true"));
    expect(cellsOf(rowOf(2))[17]).toBe("disarmed");
    // The stale pushes after the answer: same updated_at, still enabled=false. Neither the
    // switch nor the STATUS pill goes back ("ON" next to the push's old "stopped").
    push([{ id: 2, enabled: false, runtime: makeRuntime({ updated_at: at }) }]);
    expect(on).toHaveAttribute("aria-checked", "true");
    expect(cellsOf(rowOf(2))[17]).toBe("disarmed");
    push([{ id: 2, enabled: false, runtime: makeRuntime({ status: "disarmed", updated_at: at }) }]);
    expect(on).toHaveAttribute("aria-checked", "true");
    expect(cellsOf(rowOf(2))[17]).toBe("disarmed");
    expect(on).toBeEnabled();
    // A push that has caught up is shown again (its runtime moved on: the engine started it).
    push([
      {
        id: 2,
        enabled: true,
        runtime: makeRuntime({ status: "max_position", updated_at: "2026-10-11T14:08:33.000Z" }),
      },
    ]);
    expect(cellsOf(rowOf(2))[17]).toBe("max_position");
  });

  it("the ON switch follows a switch OFF at once; a later push that still says on cannot flip it back", async () => {
    const at = "2026-10-11T14:08:31.726Z";
    const idleOn = makeGridOut(3, LIT_BIN_CONFIG, {
      enabled: true,
      status: "disarmed",
      runtime: makeRuntime({ status: "disarmed", mode: "observe", updated_at: at }),
    });
    const fetchMock = mockFetch(routes([idleOn]));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(1));
    const stale = { id: 3, enabled: true, runtime: { ...idleOn.runtime } };
    push([stale]);
    const on = within(rowOf(3)).getByRole("switch");
    expect(on).toHaveAttribute("aria-checked", "true");

    // No orders and no position: switched off without a confirm.
    await user.click(on);
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/grids/3/disable")).toHaveLength(1));
    await waitFor(() => expect(on).toHaveAttribute("aria-checked", "false"));
    expect(cellsOf(rowOf(3))[17]).toBe("stopped");
    push([stale]);
    expect(on).toHaveAttribute("aria-checked", "false");
    // The pill stays the answer's too: "OFF" with "stopped", not the old push's "disarmed".
    expect(cellsOf(rowOf(3))[17]).toBe("stopped");
    // Still nothing to cancel, and Delete is offered again: the row reads as switched off.
    expect(
      within(rowOf(3)).getByRole("button", { name: "Delete the LIT/USDC grid on Lighter" }),
    ).toBeEnabled();
  });

  it("the STATUS pill shows the pushed runtime's status, not the push's trailing stored status", async () => {
    mockFetch(routes(RUNNING));
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    act(() => {
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      });
      applyGridsRuntime(
        {
          type: "grids_runtime",
          server_time: P4_TIME,
          grids: [
            {
              id: 1,
              enabled: true,
              status: "running", // the stored status, a second behind
              runtime: makeRunningRuntime({
                status: "max_position",
                updated_at: "2026-10-11T12:01:09.000Z",
              }),
            },
          ],
        },
        Date.now(),
      );
    });
    expect(cellsOf(rowOf(1))[17]).toBe("max_position");
  });

  it.each([
    [
      "a 5x perp grid",
      "Paper reserves margin at 1x and never liquidates: the 5x leverage is stored but not simulated.",
    ],
    [
      "a paper fee below the base tier",
      "PAPER_FEES sets Hyperliquid perp below its base tier (1/4 bps against 1.5/4.5 bps): paper PnL will look better than live.",
    ],
  ])("switching on shows the engine's warnings under the row (%s)", async (_case, warning) => {
    // The fixture engine switches the grid on (so the polled list says on, as the engine's
    // would), and its answer also carries the arm check's warnings.
    const base = gridRoutes(RUNNING);
    const fetchMock = mockFetch(
      routes(RUNNING, {
        ...base,
        "POST /api/grids/2/enable": async (init: RequestInit | undefined) => {
          const answer = (await (await base["POST /api/grids/2/enable"]!(init)).json()) as GridOut;
          return jsonResponse(200, { ...answer, warnings: [warning] });
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    await user.click(within(rowOf(2)).getByRole("switch"));
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/grids/2/enable")).toHaveLength(1));
    const line = await screen.findByTestId("grid-row-warnings");
    expect(line.previousElementSibling).toBe(rowOf(2));
    const status = within(line).getByRole("status");
    expect(status).toHaveTextContent("Grid 2 is on, with warnings:");
    expect(status).toHaveTextContent(warning);
    expect(status).toHaveClass("text-warn");
    // Not a refusal: the grid is on.
    expect(screen.queryByTestId("grid-row-refusal")).not.toBeInTheDocument();
    await user.click(within(line).getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByTestId("grid-row-warnings")).not.toBeInTheDocument();
  });

  it("an enable answer without warnings shows no warnings line", async () => {
    const fetchMock = mockFetch(routes(RUNNING));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    await user.click(within(rowOf(2)).getByRole("switch"));
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/grids/2/enable")).toHaveLength(1));
    await waitFor(() =>
      expect(within(rowOf(2)).getByRole("switch")).toHaveAttribute("aria-checked", "true"),
    );
    expect(screen.queryByTestId("grid-row-warnings")).not.toBeInTheDocument();
  });

  it("the ON switch is disabled while this engine does not hold the trading lease", async () => {
    mockFetch(
      routes(RUNNING, {
        "GET /api/system/status": () =>
          jsonResponse(200, makeStatus({ engine: { ...makeStatus().engine, lease_held: false } })),
      }),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    await waitFor(() => expect(within(rowOf(2)).getByRole("switch")).toBeDisabled());
    expect(within(rowOf(1)).getByRole("switch")).toBeDisabled();
  });

  it("Cancel is enabled for a grid that is on or has orders, and asks before cancelling", async () => {
    const fetchMock = mockFetch(routes(RUNNING));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    // A switched-off grid with no orders has nothing to cancel.
    const idleCancel = within(rowOf(2)).getByRole("button", {
      name: "Cancel the BTC-PERP grid on Hyperliquid's orders",
    });
    expect(idleCancel).toBeDisabled();
    expect(idleCancel).toHaveAccessibleDescription(CANCEL_TIP);

    await user.click(
      within(rowOf(1)).getByRole("button", {
        name: "Cancel the SOL-PERP grid on Lighter's orders",
      }),
    );
    const dialog = screen.getByRole("dialog", { name: "Cancel the grid's orders?" });
    expect(dialog).toHaveTextContent(
      "Cancel the SOL-PERP grid's orders? It is switched off and its 5 open orders are cancelled; its position stays.",
    );
    await user.click(within(dialog).getByRole("button", { name: "Cancel orders" }));
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/grids/1/cancel")).toHaveLength(1));
  });

  it("Delete is disabled while a grid is on or has open orders, and says why", async () => {
    const stopping = makeGridOut(2, BTC_DYNAMIC_CONFIG, {
      status: "stopping",
      runtime: makeRuntime({ status: "stopping", mode: "stopping", open_orders: 2 }),
    });
    mockFetch(routes([RUNNING[0]!, stopping, RUNNING[2]!]));
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    for (const [id, name] of [
      [1, "Delete the SOL-PERP grid on Lighter"], // on
      [2, "Delete the BTC-PERP grid on Hyperliquid"], // off, but 2 orders still open
    ] as const) {
      const del = within(rowOf(id)).getByRole("button", { name });
      expect(del).toBeDisabled();
      expect(del).toHaveAccessibleDescription(DELETE_BLOCKED_TIP);
      expect(del.parentElement).toHaveAttribute("title", DELETE_BLOCKED_TIP);
    }
    expect(
      within(rowOf(3)).getByRole("button", { name: "Delete the LIT/USDC grid on Lighter" }),
    ).toBeEnabled();
  });

  it("Delete asks first; a grid that still holds a position asks a second time", async () => {
    let inventory = true;
    const holding = makeGridOut(3, LIT_BIN_CONFIG, {
      runtime: makeRuntime({ inventory_size: "12.5", inventory_cost_usd: "49.75" }),
    });
    const fetchMock = mockFetch(
      routes([holding], {
        "DELETE /api/grids/3": () =>
          inventory
            ? errorResponse(
                409,
                "grid_has_inventory",
                "Grid 3 still holds 12.5 LIT: deleting it leaves that position unmanaged on the paper account.",
              )
            : noContent(),
        "DELETE /api/grids/3?confirm_inventory=true": () => noContent(),
      }),
    );
    window.sessionStorage.setItem("tt.gridDraft.v1:3", "{}");
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(1));
    const deletes = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE");

    await user.click(screen.getByRole("button", { name: "Delete the LIT/USDC grid on Lighter" }));
    let dialog = screen.getByRole("dialog", { name: "Delete grid?" });
    expect(dialog).toHaveTextContent(
      "Delete the LIT/USDC grid on Lighter? Its saved settings are removed; its order and fill history is kept.",
    );
    await user.click(within(dialog).getByRole("button", { name: "Keep it" }));
    expect(deletes()).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Delete the LIT/USDC grid on Lighter" }));
    dialog = screen.getByRole("dialog", { name: "Delete grid?" });
    await user.click(within(dialog).getByRole("button", { name: "Delete grid" }));
    // The engine says it still holds a position: the dialog asks again, nothing is deleted yet.
    expect(
      await within(dialog).findByText(
        "Grid 3 still holds 12.5 LIT: deleting it leaves that position unmanaged on the paper account.",
      ),
    ).toBeVisible();
    expect(String(deletes()[0]![0])).toBe("/api/grids/3");
    expect(within(dialog).queryByRole("button", { name: "Delete grid" })).not.toBeInTheDocument();

    inventory = false;
    await user.click(within(dialog).getByRole("button", { name: "Delete anyway" }));
    await waitFor(() => expect(deletes()).toHaveLength(2));
    expect(String(deletes()[1]![0])).toBe("/api/grids/3?confirm_inventory=true");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    // The deleted grid's draft goes with it.
    expect(window.sessionStorage.getItem("tt.gridDraft.v1:3")).toBeNull();
  });

  it("a grid paused by a position mismatch offers Adopt; the engine's refusal lists why", async () => {
    let refuse = true;
    const paused = makeGridOut(1, SOL_GRID_CONFIG, {
      enabled: true,
      status: "reconcile_mismatch",
      runtime: makeRunningRuntime({
        status: "reconcile_mismatch",
        status_reason: "Lighter holds 0.790 SOL-PERP; the grids expect 0.395.",
      }),
    });
    const fetchMock = mockFetch(
      routes([paused, RUNNING[1]!], {
        "POST /api/grids/1/adopt-position": () =>
          refuse
            ? jsonResponse(409, {
                error: {
                  code: "adopt_refused",
                  message: "Grid 1 cannot adopt the position now.",
                  reasons: ["Fills are still being applied; try again in a few seconds."],
                },
              })
            : jsonResponse(200, { ...paused, status: "running" }),
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(2));
    // Only the paused grid offers it.
    expect(within(rowOf(2)).queryByRole("button", { name: /^Adopt/ })).not.toBeInTheDocument();
    const adopt = within(rowOf(1)).getByRole("button", {
      name: "Adopt the account's position into the SOL-PERP grid on Lighter",
    });
    expect(adopt).toHaveAttribute("title", ADOPT_TIP);

    await user.click(adopt);
    const dialog = screen.getByRole("dialog", { name: "Adopt the account's position?" });
    await user.click(within(dialog).getByRole("button", { name: "Adopt position" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Grid 1 cannot adopt the position now.");
    expect(alert).toHaveTextContent("Fills are still being applied; try again in a few seconds.");

    refuse = false;
    await user.click(within(dialog).getByRole("button", { name: "Adopt position" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(callsOf(fetchMock, "POST", "/api/grids/1/adopt-position")).toHaveLength(2);
  });

  it("Edit warns that saving a running grid applies at once", async () => {
    mockFetch(routes(RUNNING));
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    expect(
      within(rowOf(1)).getByRole("link", { name: "Edit the SOL-PERP grid on Lighter" }),
    ).toHaveAttribute("title", EDIT_RUNNING_TITLE);
    expect(
      within(rowOf(2)).getByRole("link", { name: "Edit the BTC-PERP grid on Hyperliquid" }),
    ).not.toHaveAttribute("title");
    expect(EDIT_RUNNING_TITLE).toBe("Running: saving applies the changes at once.");
    expect(
      within(rowOf(1)).getByRole("button", { name: "About switching on grid 1" }),
    ).toHaveAccessibleDescription(ON_TIP);
  });

  it("explains the 13 statuses, most serious first, in a collapsed legend", async () => {
    mockFetch(routes());
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });

    const summary = screen.getByText("What the status column means");
    const details = summary.closest("details")!;
    expect(details).not.toHaveAttribute("open");
    expect(details).toHaveTextContent("13 states · most serious first");
    await user.click(summary);
    const items = within(screen.getByTestId("status-legend")).getAllByRole("listitem");
    expect(items.map((li) => li.firstElementChild?.textContent)).toEqual([
      "error",
      "stop_loss_hit",
      "reconcile_mismatch",
      "venue_down",
      "rate_limited",
      "stopping",
      "max_position",
      "out_of_range",
      "paused_by_signal",
      "rebalancing",
      "running",
      "disarmed",
      "stopped",
    ]);
    // Phase 4 (§9.11): grids run now, so "stopped" just says what it is.
    expect(items[12]).toHaveTextContent(/^stoppedSwitched off: no orders\.$/);
    expect(GRID_STATUSES).toHaveLength(13);
    // Danger for the worst three, warning for the middle, ok for running, muted for the rest.
    const tone = (status: string) =>
      within(items[GRID_STATUSES.findIndex((g) => g.status === status)]!).getByText(status)
        .className;
    expect(tone("error")).toContain("text-danger");
    expect(tone("reconcile_mismatch")).toContain("text-danger");
    expect(tone("venue_down")).toContain("text-warn");
    expect(tone("paused_by_signal")).toContain("text-warn");
    expect(tone("rebalancing")).toContain("text-ok");
    expect(tone("running")).toContain("text-ok");
    expect(tone("disarmed")).toContain("text-muted");
  });

  it("the venue filter and the search apply to grid rows", async () => {
    mockFetch(routes(SAVED_GRIDS));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    const symbols = () => gridRows().map((r) => cellsOf(r)[1]);

    await user.click(
      within(screen.getByRole("group", { name: "Venue filter" })).getByRole("button", {
        name: "Lighter",
      }),
    );
    expect(symbols()).toEqual(["SOL-PERP", "LIT/USDC"]);
    await user.type(screen.getByPlaceholderText("search symbol…"), "lit");
    expect(symbols()).toEqual(["LIT/USDC"]);
    await user.clear(screen.getByPlaceholderText("search symbol…"));
    await user.type(screen.getByPlaceholderText("search symbol…"), "zzz");
    expect(screen.getByText("No grid matches these filters.")).toBeVisible();
  });

  it("market tabs show a market's grids instead of its bare row", async () => {
    mockFetch(routes(SAVED_GRIDS));
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.click(await screen.findByRole("tab", { name: "Perpetual (20)" }));
    await waitFor(() => expect(gridRows()).toHaveLength(2)); // SOL and BTC (LIT/USDC is spot)
    const panel = screen.getByRole("tabpanel");
    // Lighter SOL-PERP has a grid: its grid row replaces the market row and its "New grid" link.
    expect(
      within(panel).queryByRole("link", { name: "New grid on SOL-PERP, Lighter" }),
    ).not.toBeInTheDocument();
    // Markets without a grid keep their bare row and its link.
    expect(
      within(panel).getByRole("link", { name: "New grid on SOL-PERP, Binance" }),
    ).toBeVisible();

    await user.click(screen.getByRole("tab", { name: "Spot (4)" }));
    await waitFor(() => expect(gridRows()).toHaveLength(1));
    expect(cellsOf(gridRows()[0]!)[1]).toBe("LIT/USDC");
  });

  it("tags a grid on Binance's PRL as a different coin", async () => {
    mockFetch(
      routes([
        makeGridOut(9, {
          ...SAVED_GRIDS[0]!.config,
          venue: "binance",
          symbol: "PRL-PERP",
          range: { min_price: "0.1", max_price: "0.12" },
        }),
      ]),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(gridRows()).toHaveLength(1));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "About PRL-PERP on Binance: a different coin" }),
      ).toHaveAccessibleDescription(clashNote("binance", "PRL")),
    );
  });

  it("says why when the grids cannot load", async () => {
    mockFetch(
      routes([], {
        "GET /api/grids": () =>
          errorResponse(503, "database_unavailable", "The database is not reachable."),
      }),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await screen.findByText(/Could not load grids/)).toHaveTextContent(
      "Could not load grids: The database is not reachable.",
    );
    expect(screen.getByRole("tab", { name: "Running grids" })).toBeInTheDocument();
  });

  it("Edit opens the grid's editor", async () => {
    mockFetch(routes(SAVED_GRIDS));
    const user = userEvent.setup();
    renderWithProviders(
      <>
        <GridTradingPage />
        <LocationProbe />
      </>,
      { route: "/grids" },
    );
    await waitFor(() => expect(gridRows()).toHaveLength(3));
    await user.click(screen.getByRole("link", { name: "Edit the BTC-PERP grid on Hyperliquid" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/grids/2");
  });
});

describe("GridTradingPage: banners (Phase 4)", () => {
  beforeEach(() => resetFeedStore());

  it("leaves the trading lease banner to the app shell (every page shows it, once)", async () => {
    // The lease banner moved to the app shell (LeaseBanner, tested in EngineBanners.test.tsx and
    // App.test.tsx): the page itself does not draw a second one.
    const message =
      "This engine does not hold the trading lease: another engine is running on this database.";
    const fetchMock = mockFetch(
      routes([], {
        "GET /api/system/status": () =>
          jsonResponse(200, makeStatus({ engine: { ...makeStatus().engine, lease_held: false } })),
        "GET /api/engine": () =>
          jsonResponse(
            200,
            makeEngineControl({ lease: { held: false, kind: "sqlite_file", message } }),
          ),
      }),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(callsOf(fetchMock, "GET", "/api/engine").length).toBeGreaterThan(0));
    await screen.findByTestId("arm-state");
    expect(screen.queryByTestId("lease-banner")).not.toBeInTheDocument();
  });

  it("says when a paper venue is halted", async () => {
    mockFetch(
      routes([], {
        "GET /api/engine": () =>
          jsonResponse(
            200,
            makeEngineControl({
              paper: {
                ...makeEngineControl().paper,
                halted: [{ venue: "lighter", reason: "database is locked", since: P4_TIME }],
              },
            }),
          ),
      }),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await screen.findByTestId("halted-banner")).toHaveTextContent(
      "Paper Lighter is halted: database is locked. It reloads by itself; orders there are not matched meanwhile.",
    );
  });

  it("says when orders from before a restart still rest while DISARMED", async () => {
    mockFetch(
      routes([], {
        "GET /api/engine": () =>
          jsonResponse(
            200,
            makeEngineControl({
              open_orders: 3,
              boot: { ...makeEngineControl().boot, orders_from_previous_run: 3 },
            }),
          ),
      }),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    // They can still fill while DISARMED (the paper venue keeps matching them), and nothing sells
    // what they buy until the engine is armed: the banner says so.
    expect(await screen.findByTestId("resting-banner")).toHaveTextContent(
      "3 orders are still resting from before the restart and can still fill. While DISARMED the engine places no take-profits or new bids; a stop loss only cancels the grid's orders, and selling waits until you arm. Arm to resume, or switch the grids off (or use the kill switch) to cancel them.",
    );
  });

  it("shows no banner for a healthy, freshly started engine", async () => {
    const fetchMock = mockFetch(routes());
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await waitFor(() => expect(callsOf(fetchMock, "GET", "/api/engine").length).toBeGreaterThan(0));
    await screen.findByTestId("arm-state");
    expect(screen.queryByTestId("lease-banner")).not.toBeInTheDocument();
    expect(screen.queryByTestId("halted-banner")).not.toBeInTheDocument();
    expect(screen.queryByTestId("resting-banner")).not.toBeInTheDocument();
  });
});

describe("GridTradingPage: engine panels (Phase 4)", () => {
  beforeEach(() => resetFeedStore());

  const panel = (testId: string) => screen.getByTestId(testId);

  /** Routes with a mutable engine state: each POST / PUT answers like the engine would. */
  function engine(initial = makeEngineControl()) {
    const state = { control: initial };
    return {
      state,
      routes: (overrides = {}) =>
        routes([], {
          "GET /api/engine": () => jsonResponse(200, state.control),
          ...overrides,
        }),
    };
  }

  it("Arm is enabled only for exactly ARM, posts it, and shows what each grid did", async () => {
    const e = engine();
    const fetchMock = mockFetch(
      e.routes({
        "POST /api/engine/arm": () => {
          e.state.control = makeEngineControl({
            arm_state: "armed",
            armed_since: "2026-10-11T12:05:00.000Z",
          });
          return jsonResponse(200, {
            ...e.state.control,
            arm_report: [
              { grid_id: 1, started: true, mode: "active", reasons: [], warnings: [] },
              {
                grid_id: 2,
                started: false,
                mode: "error",
                reasons: ["Hyperliquid BTC-PERP has no live order book."],
                warnings: [
                  "Paper reserves margin at 1x and never liquidates: the 5x leverage is stored but not simulated.",
                ],
              },
            ],
          });
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await within(panel("arm-panel")).findByText("Disarmed")).toBeVisible();
    expect(panel("arm-panel")).toHaveTextContent(ARM_TEXT);
    const input = screen.getByRole("textbox", { name: "Type ARM to arm the engine" });
    expect(input).toHaveAttribute("placeholder", "type ARM");
    const arm = within(panel("arm-panel")).getByRole("button", { name: "Arm" });
    expect(arm).toBeDisabled();

    // Only the exact capital letters count: no trimming, no lower case.
    for (const text of ["arm", "Arm", " ARM", "ARM ", "ARMED"]) {
      await user.clear(input);
      await user.type(input, text);
      expect(arm).toBeDisabled();
    }
    await user.clear(input);
    await user.type(input, "ARM");
    expect(arm).toBeEnabled();
    await user.click(arm);

    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/engine/arm")).toHaveLength(1));
    expect(sentJson(callsOf(fetchMock, "POST", "/api/engine/arm")[0])).toEqual({ confirm: "ARM" });
    const report = await screen.findByTestId("arm-report");
    expect(report).toHaveTextContent("Grid 1: started (active).");
    expect(report).toHaveTextContent(
      "Grid 2 did not start: Hyperliquid BTC-PERP has no live order book.",
    );
    expect(report).toHaveTextContent("the 5x leverage is stored but not simulated");
    // Armed now: the state, its time, and Disarm instead of the ARM input.
    expect(await screen.findByText("Armed since 12:05:00 UTC")).toBeVisible();
    expect(
      screen.queryByRole("textbox", { name: "Type ARM to arm the engine" }),
    ).not.toBeInTheDocument();
    expect(
      within(panel("arm-panel")).getByRole("switch", { name: "Engine armed" }),
    ).toHaveAttribute("aria-checked", "true");
  });

  it.each([
    [
      "no_trading_lease",
      "This engine does not hold the trading lease: another engine is running on this database. Stop it first.",
      [],
    ],
    [
      "unknown_own_orders",
      "2 open orders carry this engine's client IDs but have no record (a restored database?). Cancel them with the kill switch, then arm.",
      ["Lighter main: order 4711 on SOL-PERP", "Lighter main: order 4712 on SOL-PERP"],
    ],
  ])("shows a refused arm's message and reasons (%s)", async (code, message, reasons) => {
    const e = engine();
    mockFetch(
      e.routes({
        "POST /api/engine/arm": () => jsonResponse(409, { error: { code, message, reasons } }),
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const input = await screen.findByRole("textbox", { name: "Type ARM to arm the engine" });
    await user.type(input, "ARM");
    await user.click(within(panel("arm-panel")).getByRole("button", { name: "Arm" }));
    const alert = await within(panel("arm-panel")).findByRole("alert");
    expect(alert).toHaveTextContent(message);
    for (const reason of reasons) expect(alert).toHaveTextContent(reason);
    // Still disarmed, and the typed ARM stays for another try.
    expect(within(panel("arm-panel")).getByTestId("arm-state")).toHaveTextContent("Disarmed");
  });

  it("the arm report is history once that arm ends: the kill switch, a disarm, a later re-arm", async () => {
    const e = engine();
    mockFetch(
      e.routes({
        "POST /api/engine/arm": () => {
          e.state.control = makeEngineControl({
            arm_state: "armed",
            armed_since: "2026-10-11T12:05:00.000Z",
          });
          return jsonResponse(200, {
            ...e.state.control,
            arm_report: [{ grid_id: 1, started: true, mode: "active", reasons: [], warnings: [] }],
          });
        },
      }),
    );
    const user = userEvent.setup();
    const { queryClient } = renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const refetch = () =>
      act(() => queryClient.invalidateQueries({ queryKey: queryKeys.engineControl }));
    await user.type(
      await screen.findByRole("textbox", { name: "Type ARM to arm the engine" }),
      "ARM",
    );
    await user.click(within(panel("arm-panel")).getByRole("button", { name: "Arm" }));
    expect(await screen.findByTestId("arm-report")).toHaveTextContent("Grid 1: started (active).");
    // Still the same arm on the next poll: the report stays.
    await refetch();
    expect(screen.getByTestId("arm-report")).toBeInTheDocument();

    // The header's kill switch disarmed the engine.
    e.state.control = makeEngineControl({
      disarm_reason: "Kill switch: done. Positions were NOT closed.",
      kill: {
        state: "done",
        started_at: "2026-10-11T12:06:00.000Z",
        finished_at: "2026-10-11T12:06:01.000Z",
        accounts: [],
      },
    });
    await refetch();
    await waitFor(() =>
      expect(within(panel("arm-panel")).getByTestId("arm-state")).toHaveTextContent("Disarmed"),
    );
    expect(panel("arm-panel")).toHaveTextContent(
      "Last disarm: Kill switch: done. Positions were NOT closed.",
    );
    expect(screen.queryByTestId("arm-report")).not.toBeInTheDocument();

    // Armed again later (re-arm after a restart, another tab): not the arm the report described.
    e.state.control = makeEngineControl({
      arm_state: "armed",
      armed_since: "2026-10-11T12:30:00.000Z",
    });
    await refetch();
    expect(await screen.findByText("Armed since 12:30:00 UTC")).toBeVisible();
    expect(screen.queryByTestId("arm-report")).not.toBeInTheDocument();
  });

  it("the arm report goes when the engine is disarmed from this panel", async () => {
    const e = engine();
    mockFetch(
      e.routes({
        "POST /api/engine/arm": () => {
          e.state.control = makeEngineControl({
            arm_state: "armed",
            armed_since: "2026-10-11T12:05:00.000Z",
          });
          return jsonResponse(200, {
            ...e.state.control,
            arm_report: [{ grid_id: 1, started: true, mode: "active", reasons: [], warnings: [] }],
          });
        },
        "POST /api/engine/disarm": () => {
          e.state.control = makeEngineControl({ disarm_reason: "Disarmed by the operator." });
          return jsonResponse(200, e.state.control);
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.type(
      await screen.findByRole("textbox", { name: "Type ARM to arm the engine" }),
      "ARM",
    );
    await user.click(within(panel("arm-panel")).getByRole("button", { name: "Arm" }));
    await screen.findByTestId("arm-report");
    await user.click(within(panel("arm-panel")).getByRole("button", { name: "Disarm" }));
    const dialog = screen.getByRole("dialog", { name: "Disarm the engine?" });
    await user.click(within(dialog).getByRole("button", { name: "Disarm" }));
    expect(await within(panel("arm-panel")).findByText("Disarmed")).toBeVisible();
    expect(screen.queryByTestId("arm-report")).not.toBeInTheDocument();
  });

  it("a refused arm's message goes once the engine's state moves on, and does not come back", async () => {
    const e = engine();
    const message = "Grid 1 is still reading its orders back from Lighter; arm again in a moment.";
    mockFetch(
      e.routes({
        "POST /api/engine/arm": () =>
          jsonResponse(409, { error: { code: "reconciliation_pending", message } }),
      }),
    );
    const user = userEvent.setup();
    const { queryClient } = renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const refetch = () =>
      act(() => queryClient.invalidateQueries({ queryKey: queryKeys.engineControl }));
    await user.type(
      await screen.findByRole("textbox", { name: "Type ARM to arm the engine" }),
      "ARM",
    );
    await user.click(within(panel("arm-panel")).getByRole("button", { name: "Arm" }));
    expect(await within(panel("arm-panel")).findByRole("alert")).toHaveTextContent(message);
    // The same state on the next poll: the message stays for another try.
    await refetch();
    expect(within(panel("arm-panel")).getByRole("alert")).toHaveTextContent(message);

    // Re-arm after a restart armed it meanwhile: the refusal is history.
    e.state.control = makeEngineControl({
      arm_state: "armed",
      armed_since: "2026-10-11T12:05:00.000Z",
    });
    await refetch();
    expect(await screen.findByText("Armed since 12:05:00 UTC")).toBeVisible();
    expect(within(panel("arm-panel")).queryByRole("alert")).not.toBeInTheDocument();

    // Disarmed again: the same state as when it was refused, and still no stale message.
    e.state.control = makeEngineControl();
    await refetch();
    await waitFor(() =>
      expect(within(panel("arm-panel")).getByTestId("arm-state")).toHaveTextContent("Disarmed"),
    );
    expect(within(panel("arm-panel")).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("Disarm asks first and says positions stay", async () => {
    const e = engine(
      makeEngineControl({ arm_state: "armed", armed_since: "2026-10-11T12:05:00.000Z" }),
    );
    const fetchMock = mockFetch(
      e.routes({
        "POST /api/engine/disarm": () => {
          e.state.control = makeEngineControl({ disarm_reason: "Disarmed by the operator." });
          return jsonResponse(200, e.state.control);
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    await user.click(await within(panel("arm-panel")).findByRole("button", { name: "Disarm" }));
    let dialog = screen.getByRole("dialog", { name: "Disarm the engine?" });
    expect(dialog).toHaveTextContent(DISARM_TEXT);
    expect(DISARM_TEXT).toBe(
      "Disarm the engine? Every open grid order is cancelled; positions stay.",
    );
    await user.click(within(dialog).getByRole("button", { name: "Keep it armed" }));
    expect(callsOf(fetchMock, "POST", "/api/engine/disarm")).toHaveLength(0);

    await user.click(within(panel("arm-panel")).getByRole("button", { name: "Disarm" }));
    dialog = screen.getByRole("dialog", { name: "Disarm the engine?" });
    await user.click(within(dialog).getByRole("button", { name: "Disarm" }));
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/engine/disarm")).toHaveLength(1));
    expect(await within(panel("arm-panel")).findByText("Disarmed")).toBeVisible();
    expect(panel("arm-panel")).toHaveTextContent("Last disarm: Disarmed by the operator.");
  });

  it("live mode: the ARM input and button are disabled, and it says why", async () => {
    mockFetch(engine(makeEngineControl({ trading_mode: "live" })).routes());
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await within(panel("arm-panel")).findByText(ARM_LIVE_REFUSED)).toBeVisible();
    expect(ARM_LIVE_REFUSED).toBe(
      "Arming is refused while TRADING_MODE=live (live trading arrives in Phase 5).",
    );
    const input = screen.getByRole("textbox", { name: "Type ARM to arm the engine" });
    expect(input).toBeDisabled();
    expect(input).toHaveAccessibleDescription(ARM_LIVE_REFUSED);
    expect(within(panel("arm-panel")).getByRole("button", { name: "Arm" })).toBeDisabled();
  });

  it("no trading lease: arming is disabled with the lease message", async () => {
    const message =
      "This engine does not hold the trading lease: another engine is running on this database.";
    mockFetch(
      engine(
        makeEngineControl({ lease: { held: false, kind: "postgres_advisory", message } }),
      ).routes(),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await within(panel("arm-panel")).findByText(message)).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Type ARM to arm the engine" })).toBeDisabled();
    expect(within(panel("arm-panel")).getByRole("button", { name: "Arm" })).toBeDisabled();
  });

  // Phase 4 review: a stop that fired while DISARMED leaves the grid ON with its whole position
  // and no orders; typing ARM sells it at once. The panel says so before ARM is typed.
  describe("a stop loss that fired while the engine could not trade", () => {
    const exitingRuntime = makeRuntime({
      status: "stop_loss_hit",
      status_reason: "The stop loss fired: the inventory is being sold.",
      mode: "observe",
      stop_state: "exiting",
      inventory_size: "3.062",
      inventory_cost_usd: "322.49",
      updated_at: P4_TIME,
    });
    const SELLS =
      "Arming sells grid 1's inventory at once (3.062 SOL, SOL-PERP on Lighter): its stop loss fired and the sale is waiting for the arm. To keep the position, switch grid 1 off before arming.";

    it("names the grid whose inventory arming sells, before ARM is typed", async () => {
      const exiting = makeGridOut(1, SOL_GRID_CONFIG, {
        enabled: true,
        status: "stop_loss_hit",
        runtime: exitingRuntime,
      });
      // Grid 2's stop fired too, but it is switched off: that aborted the exit, nothing sells.
      const off = makeGridOut(2, BTC_DYNAMIC_CONFIG, {
        enabled: false,
        status: "stop_loss_hit",
        runtime: { ...exitingRuntime, stop_state: "hit" },
      });
      const fetchMock = mockFetch(
        routes([exiting, off], {
          "POST /api/engine/arm": () => jsonResponse(200, makeEngineControl()),
        }),
      );
      const user = userEvent.setup();
      renderWithProviders(<GridTradingPage />, { route: "/grids" });
      const sells = await within(panel("arm-panel")).findByTestId("arm-sells");
      expect(sells).toHaveTextContent(SELLS);
      expect(within(sells).getAllByRole("listitem")).toHaveLength(1);
      expect(sells).toHaveClass("text-danger");
      // Read out with the ARM input, so a screen reader hears it before typing ARM.
      const input = screen.getByRole("textbox", { name: "Type ARM to arm the engine" });
      expect(input).toHaveAccessibleDescription(SELLS);
      // It warns; it does not block: ARM still arms, and the engine sells.
      await user.type(input, "ARM");
      await user.click(within(panel("arm-panel")).getByRole("button", { name: "Arm" }));
      await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/engine/arm")).toHaveLength(1));
    });

    it("says nothing while armed (the stop exit sells at once there)", async () => {
      const exiting = makeGridOut(1, SOL_GRID_CONFIG, {
        enabled: true,
        status: "stop_loss_hit",
        runtime: exitingRuntime,
      });
      mockFetch(
        routes([exiting], {
          "GET /api/engine": () =>
            jsonResponse(
              200,
              makeEngineControl({ arm_state: "armed", armed_since: "2026-10-11T12:05:00.000Z" }),
            ),
        }),
      );
      renderWithProviders(<GridTradingPage />, { route: "/grids" });
      expect(await within(panel("arm-panel")).findByText(/^Armed since/)).toBeVisible();
      expect(screen.queryByTestId("arm-sells")).not.toBeInTheDocument();
    });

    it("no warning for grids without a pending stop exit", async () => {
      const fetchMock = mockFetch(routes(SAVED_GRIDS));
      renderWithProviders(<GridTradingPage />, { route: "/grids" });
      await within(panel("arm-panel")).findByText("Disarmed");
      await waitFor(() =>
        expect(callsOf(fetchMock, "GET", "/api/grids").length).toBeGreaterThan(0),
      );
      expect(screen.queryByTestId("arm-sells")).not.toBeInTheDocument();
    });

    it("when the grid list cannot be read, it says it cannot rule one out", async () => {
      mockFetch(
        routes([], {
          "GET /api/grids": () => errorResponse(503, "database_unavailable", "Database down."),
        }),
      );
      renderWithProviders(<GridTradingPage />, { route: "/grids" });
      expect(
        await within(panel("arm-panel")).findByText(ARM_SELLS_UNKNOWN, {}, { timeout: 5000 }),
      ).toBeVisible();
    });
  });

  // Phase 4 review: on an engine without the trading lease, settings were stored in the shared
  // database but the engine that trades kept its own copy, so they looked applied and did nothing.
  it("no trading lease: re-arm, Discord and park far exits are disabled, and say why", async () => {
    const message =
      "This engine does not hold the trading lease: another engine is running on this database.";
    const fetchMock = mockFetch(
      engine(
        makeEngineControl({
          lease: { held: false, kind: "postgres_advisory", message },
          discord: {
            configured: true,
            source: "settings",
            hint: "…k9Zq",
            failing: false,
            last_test: null,
          },
        }),
      ).routes(),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const note = `${message} ${SETTINGS_NEED_LEASE}`;
    for (const id of ["rearm-panel", "discord-panel", "park-panel"]) {
      expect(await within(panel(id)).findByTestId("settings-lease-note")).toHaveTextContent(note);
    }
    expect(SETTINGS_NEED_LEASE).toBe("Settings changed here do not reach the engine that trades.");

    const toggle = within(panel("rearm-panel")).getByRole("switch", {
      name: "Re-arm after a restart",
    });
    expect(toggle).toBeDisabled();
    await user.click(toggle);

    const discord = panel("discord-panel");
    expect(within(discord).getByRole("textbox", { name: "Discord webhook URL" })).toBeDisabled();
    for (const name of ["Save", "Test", "Remove"]) {
      expect(within(discord).getByRole("button", { name })).toBeDisabled();
    }

    const park = within(panel("park-panel")).getByRole("textbox", { name: "Park far exits (bps)" });
    expect(park).toBeDisabled();
    expect(within(panel("park-panel")).getByRole("button", { name: "Save" })).toBeDisabled();

    // Nothing was sent.
    expect(callsOf(fetchMock, "PUT", "/api/engine/settings")).toHaveLength(0);
    expect(callsOf(fetchMock, "PUT", "/api/engine/discord")).toHaveLength(0);
    expect(callsOf(fetchMock, "POST", "/api/engine/discord/test")).toHaveLength(0);
    expect(callsOf(fetchMock, "DELETE", "/api/engine/discord")).toHaveLength(0);
  });

  it("with the trading lease, the settings panels carry no lease note", async () => {
    mockFetch(engine().routes());
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const toggle = await within(panel("rearm-panel")).findByRole("switch", {
      name: "Re-arm after a restart",
    });
    await waitFor(() => expect(toggle).toBeEnabled());
    expect(screen.queryByTestId("settings-lease-note")).not.toBeInTheDocument();
  });

  it("while the engine's state cannot be read, nothing can be armed", async () => {
    mockFetch(
      routes([], {
        "GET /api/engine": () => errorResponse(503, "database_unavailable", "Database down."),
      }),
    );
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(
      await within(panel("arm-panel")).findByText("Cannot read the engine's state: Database down."),
    ).toBeVisible();
    expect(
      screen.queryByRole("textbox", { name: "Type ARM to arm the engine" }),
    ).not.toBeInTheDocument();
    expect(
      within(panel("arm-panel")).queryByRole("button", { name: "Arm" }),
    ).not.toBeInTheDocument();
  });

  it("re-arm after a restart: the switch saves the setting; This start says what happened", async () => {
    const e = engine();
    const fetchMock = mockFetch(
      e.routes({
        "PUT /api/engine/settings": () => {
          e.state.control = makeEngineControl({
            auto_rearm: { ...e.state.control.auto_rearm, enabled: true },
          });
          return jsonResponse(200, e.state.control);
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await within(panel("rearm-panel")).findByText("This start: off")).toBeVisible();
    expect(panel("rearm-panel")).toHaveTextContent(REARM_TEXT);
    const toggle = within(panel("rearm-panel")).getByRole("switch", {
      name: "Re-arm after a restart",
    });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    await user.click(toggle);
    await waitFor(() => expect(callsOf(fetchMock, "PUT", "/api/engine/settings")).toHaveLength(1));
    expect(sentJson(callsOf(fetchMock, "PUT", "/api/engine/settings")[0])).toEqual({
      auto_rearm: true,
    });
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
  });

  it.each([
    [
      {
        result: "rearmed" as const,
        decided_at: "2026-10-11T12:00:41.000Z",
        reasons: [],
        checks: [{ name: "setting", ok: true, detail: "Re-arm after a restart is on." }],
      },
      "This start: re-armed at 12:00:41 UTC",
    ],
    [
      {
        result: "stayed_disarmed" as const,
        decided_at: "2026-10-11T12:00:41.000Z",
        reasons: ["The engine was stopped by the kill switch.", "It was down 42 min (at most 30)."],
        checks: [
          { name: "setting", ok: true, detail: "Re-arm after a restart is on." },
          { name: "clean_stop", ok: false, detail: "The engine was stopped by the kill switch." },
          { name: "downtime", ok: false, detail: "It was down 42 min (at most 30)." },
        ],
      },
      "This start: stayed disarmed: The engine was stopped by the kill switch.; It was down 42 min (at most 30).",
    ],
  ])("re-arm's This start line: %#", async (thisStart, text) => {
    mockFetch(
      engine(makeEngineControl({ auto_rearm: { enabled: true, this_start: thisStart } })).routes(),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    expect(await within(panel("rearm-panel")).findByTestId("rearm-this-start")).toHaveTextContent(
      text,
    );
    // Every check, passed or failed, behind a disclosure.
    await user.click(within(panel("rearm-panel")).getByText("The restart checks"));
    const checks = within(panel("rearm-panel")).getAllByRole("listitem");
    expect(checks).toHaveLength(thisStart.checks.length);
    for (const [i, check] of thisStart.checks.entries()) {
      expect(checks[i]).toHaveTextContent(`${check.name}: ${check.detail}`);
      expect(checks[i]).toHaveClass(check.ok ? "text-ok" : "text-danger");
    }
  });

  it("Discord: saves a webhook, never shows it back, and shows only its last 4 characters", async () => {
    const url =
      "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwxyzk9Zq";
    const e = engine();
    const fetchMock = mockFetch(
      e.routes({
        "PUT /api/engine/discord": () => {
          e.state.control = makeEngineControl({
            discord: {
              configured: true,
              source: "settings",
              hint: "…k9Zq",
              failing: false,
              last_test: null,
            },
          });
          return jsonResponse(200, e.state.control);
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const input = await within(panel("discord-panel")).findByRole("textbox", {
      name: "Discord webhook URL",
    });
    expect(input).toHaveAttribute("placeholder", "Paste a Discord webhook URL");
    expect(within(panel("discord-panel")).getByRole("button", { name: "Test" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "About discord webhook" }),
    ).toHaveAccessibleDescription(DISCORD_TIP);

    await waitFor(() => expect(input).toBeEnabled()); // once the engine's state is read
    await user.click(input);
    await user.paste(url);
    await user.click(within(panel("discord-panel")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(callsOf(fetchMock, "PUT", "/api/engine/discord")).toHaveLength(1));
    expect(sentJson(callsOf(fetchMock, "PUT", "/api/engine/discord")[0])).toEqual({ url });

    // Saved: the field is emptied and the placeholder names only the last 4 characters.
    await waitFor(() =>
      expect(input).toHaveAttribute(
        "placeholder",
        "Discord webhook set (…k9Zq) — paste a new one to replace",
      ),
    );
    expect(input).toHaveValue("");
    expect(document.body.innerHTML).not.toContain("abcdefghijklmnop");
    expect(document.body.innerHTML).not.toContain("123456789012345678");
    expect(within(panel("discord-panel")).getByTestId("discord-status")).toHaveTextContent(
      "Webhook set (…k9Zq), from this page.",
    );
  });

  it("Discord: an invalid URL shows the engine's message", async () => {
    mockFetch(
      engine().routes({
        "PUT /api/engine/discord": () =>
          errorResponse(
            422,
            "discord_url_invalid",
            "Paste a Discord webhook URL (https://discord.com/api/webhooks/…).",
          ),
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const input = await within(panel("discord-panel")).findByRole("textbox", {
      name: "Discord webhook URL",
    });
    await waitFor(() => expect(input).toBeEnabled()); // once the engine's state is read
    await user.type(input, "https://example.com/hook");
    await user.click(within(panel("discord-panel")).getByRole("button", { name: "Save" }));
    expect(await within(panel("discord-panel")).findByRole("alert")).toHaveTextContent(
      "Paste a Discord webhook URL (https://discord.com/api/webhooks/…).",
    );
  });

  it.each([
    [{ ok: true, message: "Test message sent." }, "text-ok"],
    [{ ok: false, message: "Discord answered 404: the webhook was deleted." }, "text-danger"],
  ])("Discord Test shows how Discord answered (%#)", async (answer, colour) => {
    const configured = makeEngineControl({
      discord: { configured: true, source: "env", hint: "…ab12", failing: false, last_test: null },
    });
    const fetchMock = mockFetch(
      engine(configured).routes({
        "POST /api/engine/discord/test": () => jsonResponse(200, answer),
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const test = await within(panel("discord-panel")).findByRole("button", { name: "Test" });
    await waitFor(() => expect(test).toBeEnabled());
    // Set from the server's .env: there is nothing to remove from this page.
    expect(
      within(panel("discord-panel")).queryByRole("button", { name: "Remove" }),
    ).not.toBeInTheDocument();
    await user.click(test);
    await waitFor(() =>
      expect(callsOf(fetchMock, "POST", "/api/engine/discord/test")).toHaveLength(1),
    );
    const result = await within(panel("discord-panel")).findByTestId("discord-test");
    expect(result).toHaveTextContent(answer.message);
    expect(result).toHaveClass(colour);
  });

  it("Discord: a failing webhook is flagged, and Remove deletes the saved one", async () => {
    const e = engine(
      makeEngineControl({
        discord: {
          configured: true,
          source: "settings",
          hint: "…k9Zq",
          failing: true,
          last_test: {
            ok: false,
            at: P4_TIME,
            message: "Discord answered 404: the webhook was deleted.",
          },
        },
      }),
    );
    const fetchMock = mockFetch(
      e.routes({
        "DELETE /api/engine/discord": () => {
          e.state.control = makeEngineControl();
          return jsonResponse(200, e.state.control);
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const status = await within(panel("discord-panel")).findByTestId("discord-status");
    expect(within(status).getByText(/failing/)).toHaveClass("text-danger");
    expect(within(panel("discord-panel")).getByTestId("discord-test")).toHaveTextContent(
      "Discord answered 404: the webhook was deleted.",
    );
    await user.click(within(panel("discord-panel")).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(callsOf(fetchMock, "DELETE", "/api/engine/discord")).toHaveLength(1),
    );
    await waitFor(() =>
      expect(within(panel("discord-panel")).getByTestId("discord-status")).toHaveTextContent(
        "No webhook: alerts go to the event log only.",
      ),
    );
  });

  it("park far exits: shows the engine's value, checks the input, and saves bps", async () => {
    const e = engine();
    const fetchMock = mockFetch(
      e.routes({
        "PUT /api/engine/settings": () => {
          e.state.control = makeEngineControl({ park_far_exits_bps: "800" });
          return jsonResponse(200, e.state.control);
        },
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const input = await within(panel("park-panel")).findByRole("textbox", {
      name: "Park far exits (bps)",
    });
    await waitFor(() => expect(input).toHaveValue("0"));
    expect(panel("park-panel")).toHaveTextContent(PARK_TEXT);
    const save = within(panel("park-panel")).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled(); // nothing changed yet

    for (const [text, message] of [
      ["", "Enter a number of bps (0 turns parking off)."],
      ["12.345", "Use a number of bps with at most 2 decimals, e.g. 800."],
      ["-5", "Use a number of bps with at most 2 decimals, e.g. 800."],
      ["1e3", "Use a number of bps with at most 2 decimals, e.g. 800."],
      ["10000.01", "At most 10000 bps."],
    ] as const) {
      await user.clear(input);
      if (text !== "") await user.type(input, text);
      expect(input).toHaveAttribute("aria-invalid", "true");
      expect(input).toHaveAccessibleDescription(message);
      expect(save).toBeDisabled();
    }

    await user.clear(input);
    await user.type(input, "800");
    expect(input).not.toHaveAttribute("aria-invalid");
    await user.click(save);
    await waitFor(() => expect(callsOf(fetchMock, "PUT", "/api/engine/settings")).toHaveLength(1));
    expect(sentJson(callsOf(fetchMock, "PUT", "/api/engine/settings")[0])).toEqual({
      park_far_exits_bps: "800",
    });
    await waitFor(() => expect(input).toHaveValue("800"));
    expect(save).toBeDisabled();
  });

  it("park far exits: the engine's own refusal is shown", async () => {
    mockFetch(
      engine().routes({
        "PUT /api/engine/settings": () =>
          errorResponse(422, "validation_error", "park_far_exits_bps must be 0 to 10000."),
      }),
    );
    const user = userEvent.setup();
    renderWithProviders(<GridTradingPage />, { route: "/grids" });
    const input = await within(panel("park-panel")).findByRole("textbox", {
      name: "Park far exits (bps)",
    });
    await waitFor(() => expect(input).toHaveValue("0"));
    await user.clear(input);
    await user.type(input, "9999");
    await user.click(within(panel("park-panel")).getByRole("button", { name: "Save" }));
    expect(await within(panel("park-panel")).findByRole("alert")).toHaveTextContent(
      "park_far_exits_bps must be 0 to 10000.",
    );
  });
});
