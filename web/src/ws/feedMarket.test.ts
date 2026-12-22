// FeedClient's Phase 2 side: market-data subscriptions and dispatch to the market store
// (contract §11, §12.3). The heartbeat and reconnect behaviour is covered in feed.test.ts.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetFeedStore } from "../store/feed";
import { resetMarketStore, useMarketStore } from "../store/market";
import {
  FakeSocket,
  makeBook,
  makeCandle,
  makeHeartbeat,
  makeMarketTicker,
  makeTrade,
} from "../test/fixtures";
import { FeedClient, RESUBSCRIBE_AFTER_RATE_LIMIT_MS } from "./feed";
import type { StreamSubscription } from "./subscriptions";

const HELLO = {
  type: "hello",
  version: "0.2.0",
  server_time: "2026-10-10T12:00:00.000Z",
  heartbeat_interval_ms: 1000,
};
const BOOK: StreamSubscription = { channel: "book", venue: "binance", symbol: "SOL-USDC-PERP" };
const CANDLES: StreamSubscription = {
  channel: "candles",
  venue: "hyperliquid",
  symbol: "BTC-PERP",
  timeframe: "15m",
};
const TICKER: StreamSubscription = { channel: "ticker", venue: "hyperliquid", symbol: "LIT-PERP" };
const TRADES: StreamSubscription = { channel: "trades", venue: "lighter", symbol: "PRL-PERP" };

describe("FeedClient market subscriptions", () => {
  let sockets: FakeSocket[];
  let client: FeedClient;

  beforeEach(() => {
    vi.useFakeTimers();
    resetFeedStore();
    resetMarketStore();
    sockets = [];
    client = new FeedClient({
      url: "ws://test.invalid/ws",
      socketFactory: (url) => {
        const socket = new FakeSocket(url);
        sockets.push(socket);
        return socket;
      },
      onUnauthorized: () => {},
      random: () => 0.5,
    });
  });

  afterEach(() => client.stop());

  const latest = () => sockets[sockets.length - 1]!;
  /** Every message the client sent on a socket, parsed. */
  const sent = (socket = latest()) =>
    socket.sent.map((text) => JSON.parse(text) as Record<string, unknown>);
  const market = () => useMarketStore.getState();

  /** Start, open and say hello: the state in which subscriptions are sent at once. */
  function connect() {
    client.start();
    latest().open();
    latest().receive(HELLO);
  }

  it("holds subscriptions until the server says hello, then sends them with ids s1, s2, …", () => {
    client.subscribe(BOOK);
    client.subscribe(CANDLES);
    client.start();
    latest().open();
    expect(latest().sent).toEqual([]); // the socket is open, but no hello yet

    latest().receive(HELLO);
    expect(sent()).toEqual([
      {
        type: "subscribe",
        id: "s1",
        channel: "book",
        venue: "binance",
        symbol: "SOL-USDC-PERP",
        depth: 50,
      },
      {
        type: "subscribe",
        id: "s2",
        channel: "candles",
        venue: "hyperliquid",
        symbol: "BTC-PERP",
        timeframe: "15m",
      },
    ]);
  });

  it("reference-counts: a second user sends nothing; the last release sends unsubscribe at once", () => {
    connect();
    const releaseA = client.subscribe(CANDLES);
    const releaseB = client.subscribe(CANDLES);
    expect(sent()).toHaveLength(1);
    expect(client.refCount(CANDLES)).toBe(2);

    releaseA();
    releaseA(); // a second call of the same handle does nothing
    expect(sent()).toHaveLength(1);
    expect(client.refCount(CANDLES)).toBe(1);

    releaseB();
    expect(sent()[1]).toEqual({
      type: "unsubscribe",
      id: "s2",
      channel: "candles",
      venue: "hyperliquid",
      symbol: "BTC-PERP",
      timeframe: "15m",
    });
    expect(client.refCount(CANDLES)).toBe(0);
  });

  it("re-sends every held stream, with new ids, after each hello (a reconnect)", () => {
    connect();
    client.subscribe(BOOK);
    client.subscribe(TICKER);
    const first = latest();
    expect(sent(first).map((m) => m.id)).toEqual(["s1", "s2"]);

    first.serverClose(1006);
    vi.advanceTimersByTime(500); // backoff
    expect(sockets).toHaveLength(2);
    latest().open();
    latest().receive(HELLO);
    expect(sent().map((m) => [m.type, m.channel, m.id])).toEqual([
      ["subscribe", "book", "s3"],
      ["subscribe", "ticker", "s4"],
    ]);
    // Each hello is counted, so pages can refresh REST data that missed updates.
    expect(market().epoch).toBe(2);
  });

  it("stores the engine's error for a subscribe; unknown_market is never re-sent, others are", () => {
    connect();
    client.subscribe(BOOK); // s1
    client.subscribe(CANDLES); // s2
    latest().receive({
      type: "error",
      code: "unknown_market",
      message: "Unknown market SOL-USDC-PERP on binance.",
      id: "s1",
    });
    latest().receive({
      type: "error",
      code: "venue_unavailable",
      message: "Hyperliquid market data is not available right now: it is loading.",
      id: "s2",
    });
    expect(market().streamErrors["book|binance|SOL-USDC-PERP|"]).toEqual({
      code: "unknown_market",
      message: "Unknown market SOL-USDC-PERP on binance.",
    });
    expect(market().streamErrors["candles|hyperliquid|BTC-PERP|15m"]?.code).toBe(
      "venue_unavailable",
    );

    // Next hello: only the stream that can still work is sent again.
    latest().receive(HELLO);
    expect(
      sent()
        .slice(2)
        .map((m) => m.channel),
    ).toEqual(["candles"]);
    // Its ack clears the old error.
    latest().receive({
      type: "subscribed",
      id: "s3",
      channel: "candles",
      venue: "hyperliquid",
      symbol: "BTC-PERP",
      timeframe: "15m",
    });
    expect(market().streamErrors["candles|hyperliquid|BTC-PERP|15m"]).toBeUndefined();
    expect(market().streamErrors["book|binance|SOL-USDC-PERP|"]).toBeDefined();
  });

  it("bad_message marks the stream failed too; an error with no id is ignored", () => {
    connect();
    client.subscribe(TRADES); // s1
    latest().receive({ type: "error", code: "bad_message", message: "Expected …", id: null });
    expect(market().streamErrors).toEqual({});
    latest().receive({ type: "error", code: "bad_message", message: "Expected …", id: "s1" });
    latest().receive(HELLO);
    expect(sent()).toHaveLength(1); // not re-sent
  });

  it("re-sends a rate-limited subscribe after a second", () => {
    connect();
    client.subscribe(TICKER); // s1
    latest().receive({
      type: "error",
      code: "rate_limited",
      message: "Too many messages: at most 20 per second.",
      id: "s1",
    });
    vi.advanceTimersByTime(RESUBSCRIBE_AFTER_RATE_LIMIT_MS - 1);
    expect(sent()).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(sent()[1]).toMatchObject({ type: "subscribe", id: "s2", channel: "ticker" });
  });

  it("does not re-send a rate-limited subscribe that was released meanwhile", () => {
    connect();
    const release = client.subscribe(TICKER);
    latest().receive({ type: "error", code: "rate_limited", message: "Too many", id: "s1" });
    release();
    vi.advanceTimersByTime(RESUBSCRIBE_AFTER_RATE_LIMIT_MS * 2);
    expect(sent().map((m) => m.type)).toEqual(["subscribe", "unsubscribe"]);
  });

  it("dispatches book, trades, candle and tickers messages to the market store", () => {
    connect();
    client.subscribe(BOOK);
    client.subscribe(TRADES);
    client.subscribe(CANDLES);
    client.subscribe(TICKER);

    latest().receive(makeBook());
    latest().receive({
      type: "trades",
      venue: "lighter",
      symbol: "PRL-PERP",
      snapshot: true,
      trades: [makeTrade({ trade_id: "1" }), makeTrade({ trade_id: "2" })],
    });
    latest().receive({
      type: "candle",
      venue: "hyperliquid",
      symbol: "BTC-PERP",
      timeframe: "15m",
      candle: makeCandle("2026-10-10T12:00:00.000Z", { closed: false }),
    });
    latest().receive({
      type: "tickers",
      tickers: [
        makeMarketTicker("hyperliquid", "LIT-PERP", { mid: "1.2345" }),
        // Not held by this tab: ignored.
        makeMarketTicker("lighter", "LIT-PERP"),
      ],
    });

    expect(market().books["book|binance|SOL-USDC-PERP|"]?.bids[0]).toEqual(["109.65", "12.40"]);
    expect(market().trades["trades|lighter|PRL-PERP|"]?.map((t) => t.trade_id)).toEqual(["1", "2"]);
    expect(market().liveCandles["candles|hyperliquid|BTC-PERP|15m"]).toHaveLength(1);
    expect(Object.keys(market().tickers)).toEqual(["hyperliquid|LIT-PERP"]);
    expect(market().tickers["hyperliquid|LIT-PERP"]?.mid).toBe("1.2345");
  });

  it("ignores data for a stream it no longer holds, and forgets that stream's data", () => {
    connect();
    const release = client.subscribe(BOOK);
    latest().receive(makeBook());
    expect(market().books["book|binance|SOL-USDC-PERP|"]).toBeDefined();

    release();
    expect(market().books["book|binance|SOL-USDC-PERP|"]).toBeUndefined();
    latest().receive(makeBook()); // already on its way when we unsubscribed
    expect(market().books["book|binance|SOL-USDC-PERP|"]).toBeUndefined();
  });

  it("a dropped socket clears books and tickers (they would look live while frozen)", () => {
    connect();
    client.subscribe(BOOK);
    client.subscribe(TICKER);
    latest().receive(makeBook());
    latest().receive({ type: "tickers", tickers: [makeMarketTicker("hyperliquid", "LIT-PERP")] });

    latest().serverClose(1006);
    expect(market().books).toEqual({});
    expect(market().tickers).toEqual({});
    // Still held: re-sent after the next hello.
    expect(client.refCount(BOOK)).toBe(1);
  });

  it("stop() forgets every stream and all market data; old release handles do nothing", () => {
    connect();
    const release = client.subscribe(BOOK);
    latest().receive(makeBook());
    latest().receive(makeHeartbeat(1));

    client.stop();
    expect(client.refCount(BOOK)).toBe(0);
    expect(market().books).toEqual({});

    // A component that unmounts after the sign-out must not touch a newer subscription.
    const releaseNew = client.subscribe(BOOK);
    release();
    expect(client.refCount(BOOK)).toBe(1);
    releaseNew();
    expect(client.refCount(BOOK)).toBe(0);
  });

  it("close code 4401 forgets every stream and all market data", () => {
    connect();
    client.subscribe(TRADES);
    latest().receive({
      type: "trades",
      venue: "lighter",
      symbol: "PRL-PERP",
      snapshot: true,
      trades: [makeTrade()],
    });
    latest().serverClose(4401, "not authenticated");
    expect(client.refCount(TRADES)).toBe(0);
    expect(market().trades).toEqual({});
  });
});
