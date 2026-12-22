import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CHART_PREFS_KEY } from "../lib/chartPrefs";
import { MARKETS_INCOMPLETE_POLL_MS } from "../lib/markets";
import { resetFeedStore } from "../store/feed";
import { resetMarketStore } from "../store/market";
import {
  FakeSocket,
  callsTo,
  errorResponse,
  jsonResponse,
  loadingVenueEngine,
  makeBook,
  makeCandle,
  makeCandlesResponse,
  makeHeartbeat,
  makeMarketTicker,
  makeMarkets,
  makeStatus,
  makeTrade,
  marketRoutes,
  mockFetch,
} from "../test/fixtures";
import { LocationProbe } from "../test/LocationProbe";
import { lastFakeChart, resetFakeCharts } from "../test/lightweightChartsMock";
import { renderWithProviders } from "../test/render";
import { getFeedClient } from "../ws/feed";
import { MarketChartPage } from "./MarketChartPage";

vi.mock("lightweight-charts", () => import("../test/lightweightChartsMock"));

const CHART_URL = "/market/chart?venue=binance&symbol=SOL-USDC-PERP";
const HELLO = {
  type: "hello",
  version: "0.2.0",
  server_time: "2026-10-10T12:38:00.000Z",
  heartbeat_interval_ms: 1000,
};
const seconds = (iso: string) => Date.parse(iso) / 1000;

function routes(overrides = {}) {
  return {
    "GET /api/system/status": () => jsonResponse(200, makeStatus()),
    ...marketRoutes(),
    ...overrides,
  };
}

function renderChart(route = CHART_URL) {
  return renderWithProviders(
    <>
      <MarketChartPage />
      <LocationProbe />
    </>,
    { route },
  );
}

/** The shared feed on a fake socket, already past `hello`, so subscriptions go out at once. */
function startFeed(): FakeSocket {
  getFeedClient().start();
  const socket = FakeSocket.instances[FakeSocket.instances.length - 1]!;
  socket.open();
  socket.receive(HELLO);
  return socket;
}

const sentOf = (socket: FakeSocket) =>
  socket.sent.map((text) => JSON.parse(text) as Record<string, unknown>);
const candleMessages = (socket: FakeSocket) =>
  sentOf(socket).filter((m) => m.channel === "candles");

describe("MarketChartPage", () => {
  let fetchMock: ReturnType<typeof mockFetch>;

  beforeEach(() => {
    FakeSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeSocket);
    resetFeedStore();
    resetMarketStore();
    resetFakeCharts();
    window.localStorage.clear();
    fetchMock = mockFetch(routes());
  });

  afterEach(() => getFeedClient().stop());

  it.each([
    ["/market/chart", "missing its venue or symbol"],
    ["/market/chart?venue=binance", "missing its venue or symbol"],
    ["/market/chart?venue=kraken&symbol=SOL-PERP", "names a venue this terminal does not know"],
    [`${CHART_URL}&tf=2h`, "Unknown timeframe '2h'."],
  ])("explains a bad link (%s) and links back to the overview", async (route, text) => {
    renderChart(route);
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(screen.getByRole("link", { name: "← Market overview" })).toHaveAttribute(
      "href",
      "/market",
    );
  });

  it("says when the venue does not list the market", async () => {
    renderChart("/market/chart?venue=hyperliquid&symbol=SOL-USDC-PERP");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Unknown market SOL-USDC-PERP on hyperliquid.",
    );
  });

  it("says when the venue is still loading or failed to load its markets", async () => {
    const markets = makeMarkets({ markets: [] });
    markets.venues[2] = {
      ...markets.venues[2]!,
      state: "error",
      error: "blocked in this region (HTTP 451)",
    };
    fetchMock = mockFetch(routes({ "GET /api/market/markets": () => jsonResponse(200, markets) }));
    renderChart();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Binance market data is not available right now: blocked in this region (HTTP 451). The engine keeps retrying, and this page opens the chart by itself once it succeeds.",
    );
    expect(screen.getByRole("button", { name: "Retry now" })).toBeVisible();
  });

  it("a venue still loading: Retry now opens the chart once its markets are there", async () => {
    const engine = loadingVenueEngine("binance");
    fetchMock = mockFetch(routes(engine.routes()));
    const user = userEvent.setup();
    renderChart();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Binance is still loading its markets. This page opens the chart by itself once they arrive.",
    );

    // Nothing changed yet: the retry only asks the small status endpoint.
    await user.click(screen.getByRole("button", { name: "Retry now" }));
    await waitFor(() => expect(callsTo(fetchMock, "/api/market/status")).toBe(1));
    expect(callsTo(fetchMock, "/api/market/markets")).toBe(1);
    expect(screen.getByRole("alert")).toHaveTextContent("still loading");

    engine.finish();
    await user.click(screen.getByRole("button", { name: "Retry now" }));
    expect(await screen.findByRole("heading", { name: "SOL-USDC-PERP" })).toBeVisible();
  });

  it("a venue still loading: the chart opens by itself once its markets arrive", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const engine = loadingVenueEngine("binance");
    fetchMock = mockFetch(routes(engine.routes()));
    renderChart();
    await screen.findByText(/Binance is still loading its markets/);

    engine.finish();
    await act(() => vi.advanceTimersByTimeAsync(MARKETS_INCOMPLETE_POLL_MS));
    expect(await screen.findByRole("heading", { name: "SOL-USDC-PERP" })).toBeVisible();
  });

  it("an open chart stays when a later market-list refresh fails", async () => {
    const { queryClient } = renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    mockFetch(
      routes({
        "GET /api/market/markets": () =>
          errorResponse(503, "database_unavailable", "The database is not reachable."),
      }),
    );
    await act(() => queryClient.refetchQueries({ queryKey: ["market", "markets"] }));
    expect(screen.getByRole("heading", { name: "SOL-USDC-PERP" })).toBeVisible();
    expect(screen.queryByText(/Could not load markets/)).not.toBeInTheDocument();
  });

  it("a market list that never loaded: says why and offers Retry now", async () => {
    let fail = true;
    fetchMock = mockFetch(
      routes({
        "GET /api/market/markets": () =>
          fail
            ? errorResponse(503, "database_unavailable", "The database is not reachable.")
            : jsonResponse(200, makeMarkets()),
      }),
    );
    const user = userEvent.setup();
    renderChart();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load markets: The database is not reachable.",
    );
    fail = false;
    await user.click(screen.getByRole("button", { name: "Retry now" }));
    expect(await screen.findByRole("heading", { name: "SOL-USDC-PERP" })).toBeVisible();
  });

  it("shows the market, its live mid and spread, and subscribes candles before fetching history", async () => {
    const socket = startFeed();
    let candlesSubscribedFirst = false;
    fetchMock = mockFetch(
      routes({
        "GET /api/market/candles": () => {
          // Contract §12.4: the live stream must already be asked for when the history is fetched.
          candlesSubscribedFirst = candleMessages(socket).some((m) => m.type === "subscribe");
          return jsonResponse(200, makeCandlesResponse());
        },
      }),
    );
    renderChart();

    expect(await screen.findByRole("heading", { name: "SOL-USDC-PERP" })).toBeVisible();
    expect(screen.getByText("Binance")).toBeVisible();
    expect(screen.getByText("Perp · USDC")).toBeVisible();
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data).toHaveLength(3),
    );
    expect(candlesSubscribedFirst).toBe(true);

    const candleUrl = fetchMock.mock.calls
      .map(([url]) => String(url))
      .find((url) => url.startsWith("/api/market/candles"));
    expect(candleUrl).toBe(
      "/api/market/candles?venue=binance&symbol=SOL-USDC-PERP&timeframe=15m&limit=500",
    );
    // Book, trades and ticker streams for the same market.
    expect(
      sentOf(socket)
        .map((m) => `${m.type}:${m.channel}`)
        .sort(),
    ).toEqual(["subscribe:book", "subscribe:candles", "subscribe:ticker", "subscribe:trades"]);

    act(() =>
      socket.receive({
        type: "tickers",
        tickers: [
          makeMarketTicker("binance", "SOL-USDC-PERP", { mid: "109.665", spread_bps: "0.91" }),
        ],
      }),
    );
    expect(screen.getByTestId("header-mid")).toHaveTextContent("109.665");
    expect(screen.getByTestId("header-spread")).toHaveTextContent("0.91 bps");
    expect(document.title).toBe("SOL-USDC-PERP · Binance · Terminal");
  });

  it("merges live candles into the history: a closed bar and a new forming bar", async () => {
    const socket = startFeed();
    renderChart();
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data).toHaveLength(3),
    );
    const candles = lastFakeChart().seriesOfType("Candlestick")[0]!;

    act(() => {
      for (const candle of [
        makeCandle("2026-10-10T12:30:00.000Z", { close: "109.70", closed: true }),
        makeCandle("2026-10-10T12:45:00.000Z", { open: "109.70", close: "109.75", closed: false }),
      ]) {
        socket.receive({
          type: "candle",
          venue: "binance",
          symbol: "SOL-USDC-PERP",
          timeframe: "15m",
          candle,
        });
      }
    });
    expect(candles.data).toHaveLength(4);
    expect(candles.data[3]).toMatchObject({
      time: seconds("2026-10-10T12:45:00.000Z"),
      close: 109.75,
    });
    expect(screen.getByTestId("ohlc-readout")).toHaveTextContent("C 109.75");
  });

  it("changing the timeframe swaps the candle stream, updates the URL and is remembered", async () => {
    const user = userEvent.setup();
    const socket = startFeed();
    renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    expect(screen.getByRole("button", { name: "15m" })).toHaveAttribute("aria-pressed", "true");

    await user.click(screen.getByRole("button", { name: "1h" }));
    expect(screen.getByRole("button", { name: "1h" })).toHaveAttribute("aria-pressed", "true");
    expect(candleMessages(socket).map((m) => `${m.type}:${m.timeframe}`)).toEqual([
      "subscribe:15m",
      "unsubscribe:15m",
      "subscribe:1h",
    ]);
    expect(screen.getByTestId("location")).toHaveTextContent(`${CHART_URL}&tf=1h`);
    expect(JSON.parse(window.localStorage.getItem(CHART_PREFS_KEY)!)).toMatchObject({
      timeframe: "1h",
    });
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([url]) => String(url).includes("timeframe=1h&limit=500")),
      ).toBe(true),
    );
    // The book and trades streams are not touched by a timeframe change.
    expect(sentOf(socket).filter((m) => m.type === "unsubscribe")).toHaveLength(1);
  });

  it("the toggles start at EMA and Volume on, persist, and drive the chart", async () => {
    const user = userEvent.setup();
    startFeed();
    renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    const toggle = (name: string) =>
      within(screen.getByRole("group", { name: "Chart overlays" })).getByRole("button", { name });

    expect(toggle("EMA")).toHaveAttribute("aria-pressed", "true");
    expect(toggle("Volume")).toHaveAttribute("aria-pressed", "true");
    expect(toggle("RSI")).toHaveAttribute("aria-pressed", "false");
    expect(toggle("Log")).toHaveAttribute("aria-pressed", "false");
    const chart = lastFakeChart();
    expect(chart.seriesOfType("Histogram")).toHaveLength(1);

    await user.click(toggle("RSI"));
    await user.click(toggle("Volume"));
    expect(toggle("RSI")).toHaveAttribute("aria-pressed", "true");
    expect(chart.paneCount).toBe(2);
    expect(chart.seriesOfType("Histogram")).toHaveLength(0);
    expect(JSON.parse(window.localStorage.getItem(CHART_PREFS_KEY)!)).toEqual({
      timeframe: "15m",
      ema: true,
      volume: false,
      rsi: true,
      log: false,
    });
  });

  it("opens with the remembered timeframe and toggles", async () => {
    window.localStorage.setItem(
      CHART_PREFS_KEY,
      JSON.stringify({ timeframe: "4h", ema: false, volume: false, rsi: false, log: true }),
    );
    renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    expect(screen.getByRole("button", { name: "4h" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Log" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "EMA" })).toHaveAttribute("aria-pressed", "false");
  });

  it("the OHLC readout follows the crosshair and falls back to the newest bar", async () => {
    renderChart();
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data).toHaveLength(3),
    );
    const readout = screen.getByTestId("ohlc-readout");
    expect(readout).toHaveTextContent("O 109.80 H 109.95 L 109.55 C 109.66 V 1,234.56 forming");

    act(() => lastFakeChart().hover(seconds("2026-10-10T12:00:00.000Z")));
    expect(readout).toHaveTextContent("O 109.10 H 109.663 L 109.631 C 109.40 V 88.128");
    expect(readout).not.toHaveTextContent("forming");

    act(() => lastFakeChart().leave());
    expect(readout).toHaveTextContent("C 109.66");
  });

  it.each([
    [
      503,
      "venue_unavailable",
      "Binance market data is not available right now: no markets loaded.",
    ],
    [429, "venue_rate_limited", "Binance market data is rate-limited; try again in 12 seconds."],
  ])("shows the engine's message for a %s %s", async (status, code, message) => {
    mockFetch(
      routes({
        "GET /api/market/candles": () => errorResponse(status, code, message),
      }),
    );
    renderChart();
    // The test query client never retries, so the error shows at once.
    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.getByText(message)).toHaveAttribute("role", "alert");
  });

  it("shows Loading… until the history arrives", async () => {
    let answer: (r: Response) => void = () => {};
    const loadingFetch = mockFetch(
      routes({
        "GET /api/market/candles": () => new Promise<Response>((resolve) => (answer = resolve)),
      }),
    );
    renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    expect(screen.getByText("Loading…")).toBeVisible();
    await waitFor(() =>
      expect(
        loadingFetch.mock.calls.some(([url]) => String(url).startsWith("/api/market/candles")),
      ).toBe(true),
    );
    await act(async () => answer(jsonResponse(200, makeCandlesResponse())));
    await waitFor(() => expect(screen.queryByText("Loading…")).not.toBeInTheDocument());
  });

  it("order book: the 10 best levels per side, asks above bids, with the engine's mid and spread", async () => {
    const socket = startFeed();
    renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    expect(screen.getByText("Waiting for the order book…")).toBeVisible();

    const levels = (from: number, step: number) =>
      Array.from({ length: 20 }, (_, i): [string, string] => [
        (from + step * i).toFixed(2),
        String(i + 1),
      ]);
    act(() => {
      socket.receive(makeBook({ bids: levels(109.65, -0.01), asks: levels(109.66, 0.01) }));
      socket.receive({
        type: "tickers",
        tickers: [
          makeMarketTicker("binance", "SOL-USDC-PERP", { mid: "109.655", spread_bps: "0.91" }),
        ],
      });
    });

    const asks = within(screen.getByTestId("book-asks")).getAllByRole("row");
    const bids = within(screen.getByTestId("book-bids")).getAllByRole("row");
    expect(asks).toHaveLength(10);
    expect(bids).toHaveLength(10);
    // Best ask at the bottom of the asks, best bid at the top of the bids: they meet at the mid.
    expect(asks[9]).toHaveTextContent("109.66");
    expect(asks[0]).toHaveTextContent("109.75");
    expect(bids[0]).toHaveTextContent("109.65");
    const book = screen.getByRole("region", { name: "Order book" });
    expect(book).toHaveTextContent("mid 109.655 · spread 0.91 bps");
  });

  it("order book: says how long ago it arrived, and 'stale' while its venue is not fresh", async () => {
    const socket = startFeed();
    renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    // The heartbeat's clock is 2 s after the book's receive time (makeBook: 12:00:00.140).
    const beat = (seq: number, binanceUp: boolean) =>
      makeHeartbeat(seq, {
        server_time: "2026-10-10T12:00:02.140Z",
        venues: makeHeartbeat(seq).venues.map((v) =>
          v.id === "binance"
            ? {
                ...v,
                connected: binanceUp,
                latency_ms: 40,
                last_heard_at: "2026-10-10T12:00:02.000Z",
              }
            : v,
        ),
      });
    act(() => {
      socket.receive(beat(1, true));
      socket.receive(makeBook());
    });
    const age = screen.getByTestId("book-age");
    expect(age).toHaveTextContent("updated 2s ago");
    expect(age).not.toHaveTextContent("stale");

    // Binance drops: the book may be frozen, whatever its age says.
    act(() => socket.receive(beat(2, false)));
    expect(screen.getByTestId("book-age")).toHaveTextContent("stale");
    expect(within(screen.getByTestId("book-age")).getByText("stale")).toHaveClass("text-warn");
  });

  it("lines up the book and trades at the market's precision (Hyperliquid spot)", async () => {
    // HYPE/USDC on Hyperliquid: tick 0.000001 but 5 significant figures, so 3 decimals at ~86;
    // lot 0.01. The venue sends "86.2", "86.19", "0.4": shown as "86.200", "86.190", "0.40".
    const socket = startFeed();
    renderChart("/market/chart?venue=hyperliquid&symbol=HYPE%2FUSDC");
    await screen.findByRole("heading", { name: "HYPE/USDC" });
    act(() => {
      socket.receive(
        makeBook({
          venue: "hyperliquid",
          symbol: "HYPE/USDC",
          bids: [
            ["86.2", "19.35"],
            ["86.19", "0.4"],
          ],
          asks: [["86.208", "1"]],
        }),
      );
      socket.receive({
        type: "trades",
        venue: "hyperliquid",
        symbol: "HYPE/USDC",
        snapshot: true,
        trades: [
          makeTrade({ trade_id: "1", price: "86.18", size: "0.4", side: "sell" }),
          makeTrade({ trade_id: "2", price: "86.181", size: "19.35", side: "buy" }),
        ],
      });
      socket.receive({
        type: "tickers",
        tickers: [makeMarketTicker("hyperliquid", "HYPE/USDC", { mid: "86.204" })],
      });
    });

    const cellsOf = (testId: string) =>
      within(screen.getByTestId(testId))
        .getAllByRole("row")
        .map((r) =>
          within(r)
            .getAllByRole("cell")
            .map((c) => c.textContent),
        );
    expect(cellsOf("book-asks")).toEqual([["86.208", "1.00"]]);
    expect(cellsOf("book-bids")).toEqual([
      ["86.200", "19.35"],
      ["86.190", "0.40"],
    ]);
    expect(screen.getByRole("region", { name: "Order book" })).toHaveTextContent("mid 86.204");
    // Newest first; the price cell also holds the taker's side for screen readers.
    expect(cellsOf("trades").map((cells) => cells.slice(1))).toEqual([
      ["86.181 buy", "19.35"],
      ["86.180 sell", "0.40"],
    ]);
  });

  it("recent trades: the 30 newest, newest first, coloured by the taker's side", async () => {
    const socket = startFeed();
    renderChart();
    await screen.findByRole("heading", { name: "SOL-USDC-PERP" });
    const trades = Array.from({ length: 40 }, (_, i) =>
      makeTrade({
        trade_id: String(i),
        price: `109.${String(i).padStart(2, "0")}`,
        side: i % 2 === 0 ? "buy" : "sell",
        ts: `2026-10-10T12:00:${String(i).padStart(2, "0")}.000Z`,
      }),
    );
    act(() =>
      socket.receive({
        type: "trades",
        venue: "binance",
        symbol: "SOL-USDC-PERP",
        snapshot: true,
        trades,
      }),
    );
    const rows = within(screen.getByTestId("trades")).getAllByRole("row");
    expect(rows).toHaveLength(30);
    expect(rows[0]).toHaveTextContent("12:00:39");
    expect(rows[0]).toHaveTextContent("109.39 sell");
    expect(within(rows[0]!).getAllByRole("cell")[1]).toHaveClass("text-danger");
    expect(within(rows[1]!).getAllByRole("cell")[1]).toHaveClass("text-ok");
    expect(rows[29]).toHaveTextContent("12:00:10");
  });

  it("re-fetches the candle history after the feed reconnects", async () => {
    const socket = startFeed();
    renderChart();
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data).toHaveLength(3),
    );
    const candleFetches = () =>
      fetchMock.mock.calls.filter(([url]) => String(url).startsWith("/api/market/candles")).length;
    expect(candleFetches()).toBe(1);

    act(() => socket.receive(HELLO)); // the server's hello after a reconnect
    await waitFor(() => expect(candleFetches()).toBe(2));
  });

  it("re-fetches the candle history when the chart's venue reconnects", async () => {
    const socket = startFeed();
    renderChart();
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data).toHaveLength(3),
    );
    const candleFetches = () =>
      fetchMock.mock.calls.filter(([url]) => String(url).startsWith("/api/market/candles")).length;
    const beat = (seq: number, binanceUp: boolean, lighterUp: boolean) =>
      makeHeartbeat(seq, {
        venues: makeHeartbeat(seq).venues.map((v) => ({
          ...v,
          connected: v.id === "binance" ? binanceUp : v.id === "lighter" ? lighterUp : false,
        })),
      });

    act(() => socket.receive(beat(1, true, true)));
    act(() => socket.receive(beat(2, true, false))); // another venue drops: no refetch
    act(() => socket.receive(beat(3, true, true)));
    expect(candleFetches()).toBe(1);

    act(() => socket.receive(beat(4, false, true))); // Binance drops...
    expect(candleFetches()).toBe(1);
    act(() => socket.receive(beat(5, true, true))); // ...and comes back: history again
    await waitFor(() => expect(candleFetches()).toBe(2));
    act(() => socket.receive(beat(6, true, true))); // still up: nothing more
    expect(candleFetches()).toBe(2);
  });
});
