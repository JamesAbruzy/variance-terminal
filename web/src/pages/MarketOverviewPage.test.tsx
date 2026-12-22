import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { VenueHealth } from "../api/types";
import { MARKETS_INCOMPLETE_POLL_MS, MAX_MARKET_ROWS, unverifiedFundingTip } from "../lib/markets";
import { resetFeedStore } from "../store/feed";
import { resetMarketStore } from "../store/market";
import {
  FakeSocket,
  MARKET_LISTINGS,
  VENUE_IDS,
  WATCHLIST,
  callsTo,
  clashNote,
  errorResponse,
  jsonResponse,
  loadingVenueEngine,
  makeHeartbeat,
  makeMarketTicker,
  makeMarkets,
  makeStatus,
  marketRoutes,
  mockFetch,
} from "../test/fixtures";
import { LocationProbe } from "../test/LocationProbe";
import { renderWithProviders } from "../test/render";
import { getFeedClient } from "../ws/feed";
import { MARKETS_SWITCHED_OFF, MarketOverviewPage } from "./MarketOverviewPage";

const HELLO = {
  type: "hello",
  version: "0.2.0",
  server_time: "2026-10-10T12:38:00.000Z",
  heartbeat_interval_ms: 1000,
};

function routes(overrides = {}) {
  return {
    "GET /api/system/status": () => jsonResponse(200, makeStatus()),
    ...marketRoutes(),
    ...overrides,
  };
}

function renderPage() {
  return renderWithProviders(
    <>
      <MarketOverviewPage />
      <LocationProbe />
    </>,
    { route: "/market" },
  );
}

/** Start the app's shared feed on a fake socket and let the server say hello. */
function startFeed(): FakeSocket {
  getFeedClient().start();
  const socket = FakeSocket.instances[FakeSocket.instances.length - 1]!;
  act(() => {
    socket.open();
    socket.receive(HELLO);
  });
  return socket;
}

const sentMessages = (socket: FakeSocket) =>
  socket.sent.map((text) => JSON.parse(text) as Record<string, unknown>);

/** A cell's text as seen on screen: without the hidden tooltip text of its ⓘ buttons. */
function visibleText(el: Element): string {
  const clone = el.cloneNode(true) as Element;
  clone.querySelectorAll('[role="tooltip"]').forEach((tip) => tip.remove());
  return clone.textContent ?? "";
}

/** The data rows of the visible table (header row skipped). */
const tableRows = () => within(screen.getByRole("tabpanel")).getAllByRole("row").slice(1);

describe("MarketOverviewPage", () => {
  beforeEach(() => {
    FakeSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeSocket);
    resetFeedStore();
    resetMarketStore();
    mockFetch(routes());
  });

  afterEach(() => getFeedClient().stop());

  it("lists the watchlist in the engine's order and prices it from live ticker messages", async () => {
    renderPage();
    const socket = startFeed();
    await screen.findByRole("tab", { name: `Watchlist (${WATCHLIST.entries.length})` });
    await within(screen.getByRole("tabpanel")).findAllByRole("link");

    // Server order: BTC on Hyperliquid, Lighter, Binance (USDT, then USDC), then ETH, ...
    const symbols = tableRows().map((r) => within(r).getAllByRole("cell").slice(0, 3));
    expect(symbols.slice(0, 4).map((cells) => cells.map((c) => c.textContent))).toEqual([
      ["BTC-PERP", "Hyperliquid", "Perp · USDC"],
      ["BTC-PERP", "Lighter", "Perp · USDC"],
      ["BTC-PERP", "Binance", "Perp · USDT"],
      ["BTC-USDC-PERP", "Binance", "Perp · USDC"],
    ]);
    // 19 rows: Binance's PRL is a different coin, so it is not in the watchlist (D-075).
    expect(tableRows()).toHaveLength(19);

    // One ticker stream per row, sent once the server said hello.
    const subs = sentMessages(socket).filter((m) => m.type === "subscribe");
    expect(subs).toHaveLength(19);
    expect(subs.every((m) => m.channel === "ticker")).toBe(true);
    expect(subs[0]).toMatchObject({ venue: "hyperliquid", symbol: "BTC-PERP" });

    // No ticker yet: dashes.
    const firstRow = () => within(tableRows()[0]!).getAllByRole("cell").map(visibleText);
    expect(firstRow().slice(3, 6)).toEqual(["—", "—", "—"]);

    act(() => {
      socket.receive(
        makeHeartbeat(1, {
          server_time: "2026-10-10T12:38:20.897Z", // 3 s after the ticker's own time
        }),
      );
      socket.receive({
        type: "tickers",
        tickers: [
          makeMarketTicker("hyperliquid", "BTC-PERP", {
            mid: "82794.5",
            spread_bps: "1.21",
            volume_24h_quote: "2500000000",
          }),
          makeMarketTicker("binance", "BTC-PERP", { volume_24h_quote: "9000000000.5" }),
        ],
      });
    });

    expect(firstRow()).toEqual([
      "BTC-PERP",
      "Hyperliquid",
      "Perp · USDC",
      "82,794.5",
      "1.21 bps",
      "$2.5B",
      "0.0013%unverified",
      "0.0013% / 1h",
      "3s ago",
    ]);
    // Binance funding is confirmed: no tag, and its own 8 h rate in FUNDING.
    const binance = within(tableRows()[2]!).getAllByRole("cell").map(visibleText);
    expect(binance.slice(5, 8)).toEqual(["$9B", "0.0013%", "0.0100% / 8h"]);
  });

  it("tags unconfirmed funding 'unverified' in the warning colour, with an explanation", async () => {
    renderPage();
    const socket = startFeed();
    await within(screen.getByRole("tabpanel")).findAllByRole("link");
    act(() =>
      socket.receive({
        type: "tickers",
        tickers: [makeMarketTicker("lighter", "PRL-PERP"), makeMarketTicker("binance", "BTC-PERP")],
      }),
    );

    const tags = screen.getAllByText("unverified");
    expect(tags).toHaveLength(1); // Lighter's; Binance's unit is confirmed
    expect(tags[0]).toHaveClass("text-warn");
    const tip = screen.getByRole("button", {
      name: "About unverified funding: PRL-PERP on Lighter",
    });
    expect(tip).toHaveAccessibleDescription(unverifiedFundingTip("lighter"));
    expect(unverifiedFundingTip("lighter")).toBe(
      "Lighter's funding unit is not confirmed yet, so this value is shown for information only and is never used by a strategy (DECISIONS D-040).",
    );
  });

  it("the watchlist holds Lighter's PRL as the plain coin PRL, and no Binance PRL (D-075)", async () => {
    renderPage();
    startFeed();
    await within(screen.getByRole("tabpanel")).findAllByRole("link");

    const prlRows = tableRows().filter(
      (r) => visibleText(within(r).getAllByRole("cell")[0]!) === "PRL-PERP",
    );
    expect(prlRows).toHaveLength(1);
    expect(within(prlRows[0]!).getAllByRole("cell")[1]).toHaveTextContent("Lighter");
    // Lighter's PRL is the owner's PRL: no "different coin" tag anywhere in the watchlist.
    expect(screen.queryByText("different coin")).not.toBeInTheDocument();
  });

  it("All markets tags Binance's PRL as a different coin, with the engine's note", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(
      await screen.findByRole("tab", { name: `All markets (${MARKET_LISTINGS.length})` }),
    );
    await within(screen.getByRole("tabpanel")).findAllByRole("link");

    // Only Binance's PRL carries an asset note in the fixtures (as the engine sends it).
    const tags = screen.getAllByText("different coin");
    expect(tags).toHaveLength(1);
    expect(tags[0]).toHaveClass("text-warn");
    const tip = screen.getByRole("button", { name: "About PRL-PERP on Binance: a different coin" });
    expect(tip).toHaveAccessibleDescription(clashNote("binance", "PRL"));
    expect(
      screen.queryByRole("button", { name: "About PRL-PERP on Lighter: a different coin" }),
    ).not.toBeInTheDocument();
  });

  it("releases the watchlist streams when another tab is shown", async () => {
    const user = userEvent.setup();
    renderPage();
    const socket = startFeed();
    await within(screen.getByRole("tabpanel")).findAllByRole("link");

    await user.click(screen.getByRole("tab", { name: /^All markets/ }));
    const unsubs = sentMessages(socket).filter((m) => m.type === "unsubscribe");
    expect(unsubs).toHaveLength(WATCHLIST.entries.length);
  });

  it("All markets: venue, type and search filters, highest volume first", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(
      await screen.findByRole("tab", { name: `All markets (${MARKET_LISTINGS.length})` }),
    );
    expect(screen.getByRole("tab", { name: /^All markets/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await within(screen.getByRole("tabpanel")).findByRole("link", { name: "HYPE/USDC" });
    const symbols = () =>
      tableRows().map(
        (r) =>
          `${within(r).getAllByRole("cell")[0]!.textContent}@${within(r).getAllByRole("cell")[1]!.textContent}`,
      );

    expect(symbols().slice(0, 3)).toEqual([
      "BTC-PERP@Binance",
      "ETH-PERP@Binance",
      "BTC-PERP@Hyperliquid",
    ]);
    expect(symbols()).toHaveLength(MARKET_LISTINGS.length);

    await user.click(
      within(screen.getByRole("group", { name: "Market type filter" })).getByRole("button", {
        name: "Spot",
      }),
    );
    expect(symbols()).toEqual([
      "HYPE/USDC@Hyperliquid",
      "LIT/USDC@Lighter",
      "SOL/USDC@Binance",
      "SOL/USDT@Binance",
    ]);

    await user.click(
      within(screen.getByRole("group", { name: "Venue filter" })).getByRole("button", {
        name: "Binance",
      }),
    );
    expect(symbols()).toEqual(["SOL/USDC@Binance", "SOL/USDT@Binance"]);

    await user.click(
      within(screen.getByRole("group", { name: "Market type filter" })).getByRole("button", {
        name: "All",
      }),
    );
    // Search matches the symbol, the base and the venue's own name, ignoring case.
    await user.type(screen.getByPlaceholderText("search symbol…"), "solusdc");
    expect(symbols()).toEqual(["SOL-USDC-PERP@Binance", "SOL/USDC@Binance"]);
    await user.clear(screen.getByPlaceholderText("search symbol…"));
    await user.type(screen.getByPlaceholderText("search symbol…"), "zzz");
    expect(screen.getByText("No market matches these filters.")).toBeVisible();
  });

  it("the type filter and search only appear on All markets", async () => {
    const user = userEvent.setup();
    renderPage();
    expect(screen.queryByRole("group", { name: "Market type filter" })).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText("search symbol…")).not.toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: /^All markets/ }));
    expect(screen.getByRole("group", { name: "Market type filter" })).toBeVisible();
    expect(screen.getByPlaceholderText("search symbol…")).toBeVisible();
  });

  it("renders at most 200 rows, with a note", async () => {
    const many = Array.from({ length: 250 }, (_, i) => ({
      ...MARKET_LISTINGS[0]!,
      symbol: `C${i}-PERP`,
      venue_symbol: `C${i}`,
      base: `C${i}`,
    }));
    mockFetch(
      routes({
        "GET /api/market/markets": () => jsonResponse(200, makeMarkets({ markets: many })),
      }),
    );
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("tab", { name: "All markets (250)" }));
    expect(
      await screen.findByText(
        `Showing ${MAX_MARKET_ROWS} of 250 markets. Narrow the search to see more.`,
      ),
    ).toBeVisible();
    expect(tableRows()).toHaveLength(MAX_MARKET_ROWS);
  });

  it("a symbol links to its chart", async () => {
    const user = userEvent.setup();
    renderPage();
    const panel = screen.getByRole("tabpanel");
    const links = await within(panel).findAllByRole("link", { name: "SOL-USDC-PERP" });
    await user.click(links[0]!);
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/market/chart?venue=binance&symbol=SOL-USDC-PERP",
    );
  });

  it("shows one latency chip per market-data venue: ms when fresh, stale, or n/c, plus the market state", async () => {
    const markets = makeMarkets();
    markets.venues[1] = { ...markets.venues[1]!, state: "loading", market_count: 0 };
    markets.venues[2] = {
      ...markets.venues[2]!,
      state: "error",
      error: "blocked in this region (HTTP 451)",
    };
    const venues: VenueHealth[] = VENUE_IDS.map((id) => ({
      id,
      connected: id === "hyperliquid" || id === "lighter",
      latency_ms: id === "hyperliquid" ? 42 : 80,
      last_heard_at:
        id === "hyperliquid"
          ? "2026-10-09T12:00:05.000Z"
          : id === "lighter"
            ? "2026-10-09T11:59:00.000Z"
            : null,
    }));
    mockFetch(
      routes({
        "GET /api/market/markets": () => jsonResponse(200, markets),
        "GET /api/system/status": () => jsonResponse(200, makeStatus({ venues })),
      }),
    );
    renderPage();

    const chip = (id: string) => screen.getByTestId(`venue-chip-${id}`);
    await within(chip("hyperliquid")).findByText("42 ms");
    expect(chip("hyperliquid").querySelector("[data-tone]")).toHaveAttribute("data-tone", "green");
    expect(within(chip("lighter")).getByText("stale")).toHaveClass("text-warn");
    expect(within(chip("lighter")).getByText("loading")).toBeVisible();
    expect(within(chip("binance")).getByText("n/c")).toBeVisible();
    expect(within(chip("binance")).getByText("error")).toBeVisible();
    expect(chip("binance")).toHaveAttribute(
      "title",
      "Binance: not connected · Market list failed: blocked in this region (HTTP 451)",
    );
  });

  it("adds a venue's rows by itself once it finishes loading, without a remount", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const engine = loadingVenueEngine("lighter");
    const fetchMock = mockFetch(routes(engine.routes()));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    renderPage();

    const lighterCount = WATCHLIST.entries.filter((e) => e.venue === "lighter").length;
    const withoutLighter = WATCHLIST.entries.length - lighterCount;
    await screen.findByRole("tab", { name: `Watchlist (${withoutLighter})` });
    expect(tableRows()).toHaveLength(withoutLighter);
    const lighterChip = () => screen.getByTestId("venue-chip-lighter");
    expect(within(lighterChip()).getByText("loading")).toBeVisible();

    // While Lighter loads, each poll asks the small status endpoint; the large list is not
    // fetched again as long as nothing changed.
    await act(() => vi.advanceTimersByTimeAsync(MARKETS_INCOMPLETE_POLL_MS));
    expect(callsTo(fetchMock, "/api/market/status")).toBeGreaterThanOrEqual(1);
    expect(callsTo(fetchMock, "/api/market/markets")).toBe(1);

    engine.finish();
    await act(() => vi.advanceTimersByTimeAsync(MARKETS_INCOMPLETE_POLL_MS));

    // Same page instance: the rows, the tab counts and the venue chip catch up.
    await screen.findByRole("tab", { name: `Watchlist (${WATCHLIST.entries.length})` });
    expect(tableRows()).toHaveLength(WATCHLIST.entries.length);
    const venues = tableRows().map((r) => within(r).getAllByRole("cell")[1]!.textContent);
    expect(venues.filter((v) => v === "Lighter")).toHaveLength(lighterCount);
    expect(within(lighterChip()).queryByText("loading")).not.toBeInTheDocument();
    expect(callsTo(fetchMock, "/api/market/markets")).toBe(2);
    await user.click(screen.getByRole("tab", { name: `All markets (${MARKET_LISTINGS.length})` }));
    const litSpot = await within(screen.getByRole("tabpanel")).findByRole("link", {
      name: "LIT/USDC",
    });
    expect(litSpot).toBeVisible();

    // Every venue is ready: the polling stops.
    const statusChecks = callsTo(fetchMock, "/api/market/status");
    await act(() => vi.advanceTimersByTimeAsync(3 * MARKETS_INCOMPLETE_POLL_MS));
    expect(callsTo(fetchMock, "/api/market/status")).toBe(statusChecks);
    expect(callsTo(fetchMock, "/api/market/markets")).toBe(2);
  });

  it("keeps the list it has when a status check fails while a venue loads", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const engine = loadingVenueEngine("lighter");
    mockFetch(routes(engine.routes()));
    renderPage();
    await within(screen.getByRole("tabpanel")).findAllByRole("link");
    const rows = tableRows().length;

    mockFetch(
      routes({
        ...engine.routes(),
        "GET /api/market/status": () => errorResponse(502, "http_error", "Bad Gateway"),
      }),
    );
    await act(() => vi.advanceTimersByTimeAsync(MARKETS_INCOMPLETE_POLL_MS));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(tableRows()).toHaveLength(rows);
  });

  it("shows each mid at its market's precision: trailing zeros trimmed, never rounded", async () => {
    renderPage();
    const socket = startFeed();
    await within(screen.getByRole("tabpanel")).findAllByRole("link");
    act(() =>
      socket.receive({
        type: "tickers",
        tickers: [
          // Binance BTC-PERP ticks 0.10: one decimal is enough, the extra half-tick digit stays.
          makeMarketTicker("binance", "BTC-PERP", { mid: "83034.35000000" }),
          makeMarketTicker("binance", "BTC-USDC-PERP", { mid: "83034.00000000" }),
        ],
      }),
    );
    const midOf = (row: number) => within(tableRows()[row]!).getAllByRole("cell")[3]!.textContent;
    expect(midOf(2)).toBe("83,034.35");
    expect(midOf(3)).toBe("83,034.0");
  });

  it("says so when market data is switched off", async () => {
    const off = makeMarkets({ markets: [] });
    off.venues = off.venues.map((v) => ({ ...v, state: "disabled" as const, market_count: 0 }));
    mockFetch(
      routes({
        "GET /api/market/markets": () => jsonResponse(200, off),
        "GET /api/market/watchlist": () =>
          jsonResponse(200, { bases: WATCHLIST.bases, entries: [] }),
      }),
    );
    renderPage();
    expect(await screen.findByText(MARKETS_SWITCHED_OFF)).toBeVisible();
  });

  it("shows loading, then the engine's error message", async () => {
    mockFetch(
      routes({
        "GET /api/market/watchlist": () =>
          errorResponse(503, "database_unavailable", "The database is not reachable."),
      }),
    );
    renderPage();
    expect(screen.getByText("Loading the watchlist…")).toBeVisible();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load the watchlist: The database is not reachable.",
    );
  });

  it("names every ⓘ on the page uniquely", async () => {
    renderPage();
    await within(screen.getByRole("tabpanel")).findAllByRole("link");
    const names = screen
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? "")
      .filter((name) => name.startsWith("About "));
    expect(names).toContain("About market overview");
    expect(names).toContain("About venues");
    expect(names).toContain("About markets");
    expect(names).toContain("About the funding 1h column");
    expect(new Set(names).size).toBe(names.length);
    expect(screen.queryByRole("button", { name: "More info" })).not.toBeInTheDocument();
  });
});
