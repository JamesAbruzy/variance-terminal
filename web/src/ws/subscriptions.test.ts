import { describe, expect, it } from "vitest";
import {
  BOOK_DEPTH,
  SubscriptionRegistry,
  streamKey,
  subscribeMessage,
  unsubscribeMessage,
  type StreamSubscription,
} from "./subscriptions";

const BOOK: StreamSubscription = { channel: "book", venue: "binance", symbol: "SOL-USDC-PERP" };
const CANDLES: StreamSubscription = {
  channel: "candles",
  venue: "hyperliquid",
  symbol: "BTC-PERP",
  timeframe: "15m",
};

describe("streamKey", () => {
  it("joins channel, venue, symbol and timeframe (empty for non-candle channels)", () => {
    expect(streamKey(CANDLES)).toBe("candles|hyperliquid|BTC-PERP|15m");
    expect(streamKey(BOOK)).toBe("book|binance|SOL-USDC-PERP|");
    expect(streamKey({ channel: "ticker", venue: "lighter", symbol: "LIT/USDC" })).toBe(
      "ticker|lighter|LIT/USDC|",
    );
  });
});

describe("subscribe / unsubscribe messages", () => {
  it("sends depth 50 for books only, and a timeframe for candles only", () => {
    expect(subscribeMessage("s1", BOOK)).toEqual({
      type: "subscribe",
      id: "s1",
      channel: "book",
      venue: "binance",
      symbol: "SOL-USDC-PERP",
      depth: BOOK_DEPTH,
    });
    expect(BOOK_DEPTH).toBe(50); // D-086: the grid preview walks up to 50 bid levels
    expect(subscribeMessage("s2", CANDLES)).toEqual({
      type: "subscribe",
      id: "s2",
      channel: "candles",
      venue: "hyperliquid",
      symbol: "BTC-PERP",
      timeframe: "15m",
    });
    // A stray timeframe on a non-candle stream is never sent (the server refuses it).
    expect(
      subscribeMessage("s3", {
        channel: "ticker",
        venue: "lighter",
        symbol: "PRL-PERP",
        timeframe: "1m",
      }),
    ).not.toHaveProperty("timeframe");
    expect(unsubscribeMessage("s4", CANDLES)).toEqual({
      type: "unsubscribe",
      id: "s4",
      channel: "candles",
      venue: "hyperliquid",
      symbol: "BTC-PERP",
      timeframe: "15m",
    });
    expect(unsubscribeMessage("s5", BOOK)).not.toHaveProperty("depth");
  });
});

describe("SubscriptionRegistry", () => {
  it("counts references: only the first acquire and the last release matter", () => {
    const reg = new SubscriptionRegistry();
    expect(reg.acquire(BOOK)).toEqual({ key: streamKey(BOOK), first: true });
    expect(reg.acquire(BOOK)).toEqual({ key: streamKey(BOOK), first: false });
    expect(reg.refCount(streamKey(BOOK))).toBe(2);

    expect(reg.release(streamKey(BOOK))).toBeNull();
    expect(reg.has(streamKey(BOOK))).toBe(true);
    expect(reg.release(streamKey(BOOK))).toEqual({ sub: BOOK, failed: false });
    expect(reg.has(streamKey(BOOK))).toBe(false);
    // Releasing an unknown key is ignored, never negative.
    expect(reg.release(streamKey(BOOK))).toBeNull();
    expect(reg.refCount(streamKey(BOOK))).toBe(0);
  });

  it("lists active streams in first-wanted order, without failed ones", () => {
    const reg = new SubscriptionRegistry();
    reg.acquire(CANDLES);
    reg.acquire(BOOK);
    expect(reg.activeKeys()).toEqual([streamKey(CANDLES), streamKey(BOOK)]);
    reg.markFailed(streamKey(CANDLES));
    expect(reg.isFailed(streamKey(CANDLES))).toBe(true);
    expect(reg.activeKeys()).toEqual([streamKey(BOOK)]);
    expect(reg.release(streamKey(CANDLES))).toEqual({ sub: CANDLES, failed: true });
  });

  it("matches replies to requests by id, once", () => {
    const reg = new SubscriptionRegistry();
    reg.track("s1", { key: "k", kind: "subscribe" });
    expect(reg.resolve("s1")).toEqual({ key: "k", kind: "subscribe" });
    expect(reg.resolve("s1")).toBeUndefined();
    reg.track("s2", { key: "k", kind: "unsubscribe" });
    reg.clearPending();
    expect(reg.resolve("s2")).toBeUndefined();
  });

  it("clear() forgets everything and starts a new generation", () => {
    const reg = new SubscriptionRegistry();
    reg.acquire(BOOK);
    const before = reg.generation;
    reg.clear();
    expect(reg.has(streamKey(BOOK))).toBe(false);
    expect(reg.activeKeys()).toEqual([]);
    expect(reg.generation).toBe(before + 1);
  });

  it("keeps its own copy of a subscription", () => {
    const reg = new SubscriptionRegistry();
    const sub = { ...BOOK };
    reg.acquire(sub);
    sub.symbol = "CHANGED";
    expect(reg.get(streamKey(BOOK))).toEqual(BOOK);
  });
});
