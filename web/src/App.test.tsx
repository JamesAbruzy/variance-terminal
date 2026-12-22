// Whole-app tests: real routes, real BrowserRouter, the real feed client — with fetch and
// WebSocket replaced by fakes, so nothing touches the network.

import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { CURRENT_CONTEXT } from "./lib/venues";
import { SESSION_ENDED_NOTICE } from "./pages/LoginPage";
import { resetFeedStore } from "./store/feed";
import { applyTheme, useUiStore } from "./store/ui";
import {
  FakeSocket,
  ME,
  createTestQueryClient,
  SAVED_GRIDS,
  errorResponse,
  gridRoutes,
  heartbeatEngine,
  jsonResponse,
  makeEngineControl,
  makeHeartbeat,
  makeStatus,
  mockFetch,
  noContent,
  signedInRoutes,
} from "./test/fixtures";
import { lastFakeChart, resetFakeCharts } from "./test/lightweightChartsMock";

// The chart page draws on a canvas, which jsdom does not have: use the recording stand-in.
vi.mock("lightweight-charts", () => import("./test/lightweightChartsMock"));

function renderAppAt(path: string) {
  window.history.replaceState(null, "", path);
  return render(<App queryClient={createTestQueryClient()} />);
}

const currentUrl = () => window.location.pathname + window.location.search;

describe("App", () => {
  // Like index.html: a static fallback <title> that each page's own title must win over.
  let staticTitle: HTMLTitleElement;

  beforeEach(() => {
    FakeSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeSocket);
    resetFeedStore();
    window.localStorage.clear();
    applyTheme("light");
    useUiStore.setState({ theme: "light" });
    staticTitle = document.createElement("title");
    staticTitle.textContent = "Terminal";
    document.head.append(staticTitle);
  });

  afterEach(() => staticTitle.remove());

  it("sends a signed-out visitor to /login?next=<page>", async () => {
    mockFetch({
      "GET /api/auth/me": () =>
        errorResponse(401, "not_authenticated", "Not signed in or session expired."),
    });
    renderAppAt("/system");

    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(currentUrl()).toBe("/login?next=%2Fsystem");
    expect(FakeSocket.instances).toHaveLength(0); // no feed before signing in
    // A first visit is not an "ended session": no notice.
    expect(screen.queryByText(SESSION_ENDED_NOTICE)).not.toBeInTheDocument();
    expect(document.title).toBe("Sign in · Terminal");
  });

  it("names the browser tab after the page (WCAG 2.4.2)", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/system");
    expect(await screen.findByRole("heading", { name: "System monitoring" })).toBeInTheDocument();
    expect(document.title).toBe("System monitoring · Terminal");

    // Client-side navigation: the title follows the page.
    await userEvent.setup().click(screen.getByRole("link", { name: "Grid Trading" }));
    expect(await screen.findByRole("heading", { name: "Grid trading" })).toBeInTheDocument();
    expect(document.title).toBe("Grid trading · Terminal");
  });

  it("puts LIVE in front of the tab title in live mode", async () => {
    mockFetch({
      ...signedInRoutes(),
      "GET /api/system/status": () => jsonResponse(200, makeStatus({ trading_mode: "live" })),
    });
    renderAppAt("/grids");
    const header = await screen.findByRole("banner");
    expect(await within(header).findByText("LIVE TRADING")).toBeVisible();
    expect(document.title).toBe("LIVE · Grid trading · Terminal");
  });

  it("redirects / to /grids", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/");
    expect(await screen.findByRole("heading", { name: "Grid trading" })).toBeInTheDocument();
    expect(currentUrl()).toBe("/grids");
  });

  it("shows the header: one '7 n/c' venue chip, feed chip, PAPER badge and buttons", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/grids");

    const header = await screen.findByRole("banner");
    // getByRole (not getByLabelText): the name only counts because the element has a role.
    const chips = within(header).getByRole("group", { name: "Venue connections" });
    // No venue is connected in Phase 1, so they collapse into one chip that names all 7.
    expect(chips.children).toHaveLength(1);
    expect(within(chips).getByText("n/c")).toBeInTheDocument();
    expect(
      within(chips).getByTitle(
        "Not connected: Hyperliquid, Lighter, Variational, RISEx, Binance, OKX, Bybit",
      ),
    ).toBeInTheDocument();
    expect(within(header).getByText("feed")).toBeInTheDocument(); // outside the scroller
    expect(await within(header).findByText("PAPER")).toBeInTheDocument();
    expect(within(header).getByRole("button", { name: "API keys" })).toBeInTheDocument();
    expect(within(header).getByRole("button", { name: "Add account" })).toBeInTheDocument();
  });

  it("keeps the shell at least 640 px wide, the minimum supported window width (D-029)", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/grids");
    const header = await screen.findByRole("banner");
    // The shell's outer row holds the sidebar and the column with the header. Below 640 px the
    // page scrolls sideways instead of squeezing the header until its items overlap.
    const shell = screen.getByRole("complementary").parentElement!;
    expect(shell).toContainElement(header);
    expect(shell).toHaveClass("min-w-[640px]");
  });

  it("header and sidebar show the same current account: the engine's real 'main'", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/grids");

    const header = await screen.findByRole("banner");
    const sidebar = screen.getByRole("complementary");
    expect(within(header).getByText(CURRENT_CONTEXT.account)).toBeInTheDocument();
    // Top and bottom of the sidebar.
    expect(within(sidebar).getAllByText(CURRENT_CONTEXT.account)).toHaveLength(2);
    expect(CURRENT_CONTEXT.account).toBe("main"); // MAIN_ACCOUNT in the engine (D-025)
    // No made-up "current" sub-account or venue anywhere.
    expect(screen.queryByText("grid_trading")).not.toBeInTheDocument();
    expect(within(sidebar).getAllByText("No venue selected")).toHaveLength(2);
  });

  it("opens the WS feed to /ws on this host and turns the feed dot green on a heartbeat", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/grids");
    await screen.findByRole("banner");

    expect(FakeSocket.instances).toHaveLength(1);
    const socket = FakeSocket.instances[0]!;
    expect(socket.url).toBe(`ws://${window.location.host}/ws`);
    expect(screen.getByRole("img", { name: /Feed offline/ })).toBeInTheDocument();

    act(() => {
      socket.open();
      socket.receive(makeHeartbeat(1));
    });
    expect(screen.getByRole("img", { name: /Feed connected/ })).toBeInTheDocument();
    const heartbeat = screen.getByRole("group", { name: "Engine heartbeat" });
    expect(within(heartbeat).getByText("CONNECTED")).toBeInTheDocument();
    // PAPER mode: "LIVE" is reserved for real-money trading and must not appear anywhere.
    expect(screen.queryByText("LIVE")).not.toBeInTheDocument();
  });

  it("loads the Live Dashboard on first use, with the paper accounts", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/dashboard");
    expect(await screen.findByRole("heading", { name: "Live dashboard" })).toBeInTheDocument();
    expect(
      await screen.findByRole("article", { name: "Paper account Lighter main" }),
    ).toBeInTheDocument();
    expect(document.title).toBe("Live dashboard · Terminal");
  });

  it("shows the kill switch's progress on every page while it runs (D-126)", async () => {
    const control = makeEngineControl();
    control.kill = {
      state: "running",
      started_at: "2026-10-11T12:01:00.000Z",
      finished_at: null,
      accounts: [
        {
          venue: "lighter",
          account: "main",
          state: "cancelling",
          open_orders: 1,
          in_flight: 0,
          unresolved: 0,
          last_error: null,
          reason: "1 order(s) still open at the venue",
        },
      ],
    };
    mockFetch({ ...signedInRoutes(), "GET /api/engine": () => jsonResponse(200, control) });
    renderAppAt("/accounts");
    await screen.findByRole("banner");
    const socket = FakeSocket.instances[0]!;
    act(() => {
      socket.open();
      socket.receive(makeHeartbeat(1, { engine: heartbeatEngine({ kill_state: "running" }) }));
    });
    // At once "cancelling…", then each account's reason once the engine's progress is read.
    await waitFor(() =>
      expect(screen.getByTestId("kill-banner")).toHaveTextContent(
        "Kill switch: cancelling… Lighter main: 1 order(s) still open at the venue",
      ),
    );
    // The header's button says so too, and cannot be pressed again meanwhile.
    expect(screen.getByRole("button", { name: "Kill switch" })).toBeDisabled();

    // Another page: still there.
    await userEvent.setup().click(screen.getByRole("link", { name: "System Monitoring" }));
    expect(await screen.findByRole("heading", { name: "System monitoring" })).toBeInTheDocument();
    expect(screen.getByTestId("kill-banner")).toBeVisible();
  });

  it("says on every page, once, when this engine does not hold the trading lease", async () => {
    // A second engine on the same database trades nothing and its kill switch reaches no order:
    // whatever page is open, the operator must not mistake this window for the trading one.
    const message =
      "This engine does not hold the trading lease: another engine is running on this database.";
    mockFetch({
      ...signedInRoutes(),
      "GET /api/system/status": () =>
        jsonResponse(
          200,
          makeStatus({ engine: { ...makeStatus().engine, lease_held: false, lease_lost: false } }),
        ),
      "GET /api/engine": () =>
        jsonResponse(
          200,
          makeEngineControl({ lease: { held: false, kind: "sqlite_file", message } }),
        ),
    });
    renderAppAt("/dashboard");
    expect(await screen.findByRole("heading", { name: "Live dashboard" })).toBeInTheDocument();
    const text = `${message} Arming, switching grids on and changing engine settings are disabled in this window.`;
    await waitFor(() => expect(screen.getByTestId("lease-banner")).toHaveTextContent(text));

    // The Grid Trading page: the same banner, not a second one of its own.
    await userEvent.setup().click(screen.getByRole("link", { name: "Grid Trading" }));
    expect(await screen.findByTestId("arm-state")).toBeInTheDocument();
    expect(screen.getAllByTestId("lease-banner")).toHaveLength(1);
    expect(screen.getByTestId("lease-banner")).toHaveTextContent(text);
  });

  it("goes to /login when the WS closes with 4401", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/accounts");
    await screen.findByRole("banner");

    act(() => {
      FakeSocket.instances[0]!.open();
      FakeSocket.instances[0]!.serverClose(4401, "not authenticated");
    });
    await waitFor(() => expect(currentUrl()).toBe("/login?next=%2Faccounts"));
    expect(screen.getByRole("button", { name: "Sign in" })).toBeInTheDocument();
    // A session that existed was cut off: the login page says so.
    expect(screen.getByRole("status")).toHaveTextContent(SESSION_ENDED_NOTICE);
  });

  it("explains an ended session when an API call returns 401 mid-session", async () => {
    mockFetch({
      ...signedInRoutes(),
      "GET /api/system/status": () =>
        errorResponse(401, "not_authenticated", "Not signed in or session expired."),
    });
    renderAppAt("/grids");

    await waitFor(() => expect(currentUrl()).toBe("/login?next=%2Fgrids"));
    expect(await screen.findByText(SESSION_ENDED_NOTICE)).toBeInTheDocument();
    // The notice is linked to the (auto-focused) password field, so screen readers read it too.
    expect(screen.getByLabelText("Password")).toHaveAccessibleDescription(SESSION_ENDED_NOTICE);
  });

  it("shows a persistent error when the WS origin is rejected (4403)", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/grids");
    await screen.findByRole("banner");

    act(() => FakeSocket.instances[0]!.serverClose(4403, "origin not allowed"));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "WebSocket origin rejected: check ALLOWED_ORIGINS",
    );
  });

  it("API keys modal: venue key status only, explanatory text, closes on Escape", async () => {
    const user = userEvent.setup();
    mockFetch(signedInRoutes());
    renderAppAt("/grids");

    await user.click(await screen.findByRole("button", { name: "API keys" }));
    const dialog = screen.getByRole("dialog", { name: "API keys" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(dialog).toHaveFocus();
    expect(dialog).toHaveTextContent("API keys live only on the server");
    // Three venues cannot meet the key rule; the dialog must not pretend they can.
    expect(dialog).toHaveTextContent(
      "Hyperliquid, Lighter and RISEx keys cannot be fully restricted",
    );

    expect(await within(dialog).findByText("Hyperliquid")).toBeInTheDocument();
    // No adapter can trade yet, so no row asks for keys (no amber "Not configured").
    // Binance's key is configured in the fixture but reported as unused.
    expect(within(dialog).getByText("Configured (unused until Phase 6)")).toBeInTheDocument();
    expect(within(dialog).getByText("Not needed (no trading API)")).toBeInTheDocument();
    expect(within(dialog).getAllByText(/^Not needed yet \(trading in Phase \d\)$/)).toHaveLength(5);
    expect(within(dialog).queryByText("Not configured")).not.toBeInTheDocument();
    // Phase 2: Hyperliquid, Lighter and Binance have read-only market-data adapters.
    expect(within(dialog).getAllByText("Read-only · trading Phase 5")).toHaveLength(2);
    expect(within(dialog).getAllByText("Read-only · trading Phase 6")).toHaveLength(1);
    expect(within(dialog).getAllByText("Not implemented · market data Phase 6")).toHaveLength(4);
    expect(within(dialog).getAllByText("Perp DEX")).toHaveLength(4);

    // Tab never reaches the sidebar or header behind the backdrop.
    for (let i = 0; i < 3; i++) {
      await user.tab();
      expect(dialog).toContainElement(document.activeElement as HTMLElement);
    }

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("+ Add account opens a modal that says it arrives later", async () => {
    const user = userEvent.setup();
    mockFetch(signedInRoutes());
    renderAppAt("/grids");

    await user.click(await screen.findByRole("button", { name: "Add account" }));
    const dialog = screen.getByRole("dialog", { name: "Add account" });
    expect(dialog).toHaveTextContent("Adding accounts and sub-accounts arrives in a later phase.");
    await user.click(within(dialog).getByRole("button", { name: "Close" })); // the X
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    // Focus goes back to the button that opened it.
    expect(screen.getByRole("button", { name: "Add account" })).toHaveFocus();
  });

  it("logs out: POST /api/auth/logout, then the login page", async () => {
    const user = userEvent.setup();
    // Like the real engine: once the session is revoked, /api/auth/me answers 401.
    let signedIn = true;
    const fetchMock = mockFetch({
      ...signedInRoutes(),
      "GET /api/auth/me": () =>
        signedIn
          ? jsonResponse(200, ME)
          : errorResponse(401, "not_authenticated", "Not signed in or session expired."),
      "POST /api/auth/logout": () => {
        signedIn = false;
        return noContent();
      },
    });
    renderAppAt("/grids");

    await user.click(await screen.findByRole("button", { name: "Log out" }));
    // The login page asks "already signed in?", gets 401, and stays on the form.
    expect(await screen.findByLabelText("Password")).toBeInTheDocument();
    expect(currentUrl()).toBe("/login");
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/auth/logout",
      expect.objectContaining({ method: "POST" }),
    );
    expect(FakeSocket.instances[0]!.closeCalls).toEqual([{ code: 1000, reason: "client stopped" }]);
  });

  it("a signed-in visit to a bookmarked /login?next= goes straight to that page", async () => {
    const fetchMock = mockFetch(signedInRoutes());
    renderAppAt("/login?next=%2Fsystem");

    expect(await screen.findByRole("heading", { name: "System monitoring" })).toBeInTheDocument();
    expect(currentUrl()).toBe("/system");
    // No password asked and no second session started.
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalledWith("/api/auth/login", expect.anything());
  });

  it("still works when localStorage throws", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    const user = userEvent.setup();
    mockFetch(signedInRoutes());
    renderAppAt("/grids");

    expect(await screen.findByRole("heading", { name: "Grid trading" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Dark theme" }));
    expect(document.documentElement).toHaveClass("dark");
  });

  it("opens a market's chart from Market Overview (loaded on demand) and streams it", async () => {
    resetFakeCharts();
    const user = userEvent.setup();
    mockFetch(signedInRoutes());
    renderAppAt("/market");
    expect(await screen.findByRole("heading", { name: "Market overview" })).toBeInTheDocument();
    const socket = FakeSocket.instances[0]!;
    act(() => {
      socket.open();
      socket.receive({
        type: "hello",
        version: "0.2.0",
        server_time: "2026-10-10T12:00:00.000Z",
        heartbeat_interval_ms: 1000,
      });
    });

    const panel = screen.getByRole("tabpanel");
    const [binanceUsdc] = await within(panel).findAllByRole("link", { name: "SOL-USDC-PERP" });
    await user.click(binanceUsdc!);

    expect(await screen.findByRole("heading", { name: "SOL-USDC-PERP" })).toBeInTheDocument();
    expect(currentUrl()).toBe("/market/chart?venue=binance&symbol=SOL-USDC-PERP");
    // The Market Overview nav item stays active on the chart page.
    expect(screen.getByRole("link", { name: "Market Overview" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data).toHaveLength(3),
    );
    // Streams held now: the watchlist's ticker streams were given back when the page changed,
    // and the chart page holds its own four.
    const held = new Map<string, number>();
    for (const text of socket.sent) {
      const m = JSON.parse(text) as {
        type: string;
        channel: string;
        venue: string;
        symbol: string;
      };
      const key = `${m.channel}|${m.venue}|${m.symbol}`;
      held.set(key, (held.get(key) ?? 0) + (m.type === "subscribe" ? 1 : -1));
    }
    const active = [...held].filter(([, n]) => n > 0).map(([key]) => key);
    expect(active.sort()).toEqual([
      "book|binance|SOL-USDC-PERP",
      "candles|binance|SOL-USDC-PERP",
      "ticker|binance|SOL-USDC-PERP",
      "trades|binance|SOL-USDC-PERP",
    ]);
  });

  it("opens the grid editor (loaded on demand) from Grid Trading's New grid link", async () => {
    resetFakeCharts();
    const user = userEvent.setup();
    mockFetch(signedInRoutes());
    renderAppAt("/grids");
    await user.click(await screen.findByRole("link", { name: "New grid" }));
    // Without a market: the picker. Choosing one opens the editor on it.
    expect(await screen.findByRole("heading", { name: "New grid" })).toBeInTheDocument();
    expect(currentUrl()).toBe("/grids/new");
    expect(document.title).toBe("New grid · Terminal");
    await user.click(await screen.findByRole("link", { name: /^BTC-PERP/ }));
    expect(await screen.findByRole("heading", { name: "New grid — BTC" })).toBeInTheDocument();
    expect(currentUrl()).toBe("/grids/new?venue=hyperliquid&symbol=BTC-PERP");
    expect(screen.getByRole("link", { name: "Grid Trading" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data.length).toBeGreaterThan(0),
    );
  });

  it("opens a saved grid's editor from its Edit link", async () => {
    const user = userEvent.setup();
    mockFetch({ ...signedInRoutes(), ...gridRoutes(SAVED_GRIDS) });
    renderAppAt("/grids");
    await user.click(
      await screen.findByRole("link", { name: "Edit the SOL-PERP grid on Lighter" }),
    );
    expect(await screen.findByRole("heading", { name: "Edit grid — SOL" })).toBeInTheDocument();
    expect(currentUrl()).toBe("/grids/1");
    expect(document.title).toBe("Edit grid · SOL-PERP · Terminal");
  });

  it("renders NotFound inside the shell for unknown paths", async () => {
    mockFetch(signedInRoutes());
    renderAppAt("/nope");
    expect(await screen.findByRole("heading", { name: "Page not found" })).toBeInTheDocument();
    expect(screen.getByRole("banner")).toBeInTheDocument();
    expect(document.title).toBe("Page not found · Terminal");
  });
});
