import { beforeEach, describe, expect, it } from "vitest";
import { makeBook, makeCandle, makeMarketTicker, makeTrade } from "../test/fixtures";
import {
  MAX_LIVE_CANDLES,
  MAX_TRADES,
  applyBook,
  applyCandle,
  applyTickers,
  applyTrades,
  clearLiveSnapshots,
  forgetStream,
  resetMarketStore,
  setStreamError,
  useMarketStore,
} from "./market";

const KEY = "trades|lighter|PRL-PERP|";
const CKEY = "candles|hyperliquid|BTC-PERP|1m";
const state = () => useMarketStore.getState();
const minute = (m: number) => `2026-10-10T12:${String(m).padStart(2, "0")}:00.000Z`;

describe("market store", () => {
  beforeEach(() => resetMarketStore());

  it("trades: appended newest last, a snapshot replaces the list, at most 100 kept", () => {
    const trades = (from: number, n: number) =>
      Array.from({ length: n }, (_, i) => makeTrade({ trade_id: String(from + i) }));
    const msg = (snapshot: boolean, list: ReturnType<typeof trades>) => ({
      type: "trades" as const,
      venue: "lighter" as const,
      symbol: "PRL-PERP",
      snapshot,
      trades: list,
    });

    applyTrades(KEY, msg(true, trades(1, 3)));
    applyTrades(KEY, msg(false, trades(4, 2)));
    expect(state().trades[KEY]!.map((t) => t.trade_id)).toEqual(["1", "2", "3", "4", "5"]);

    applyTrades(KEY, msg(false, trades(6, 120)));
    expect(state().trades[KEY]).toHaveLength(MAX_TRADES);
    expect(state().trades[KEY]![MAX_TRADES - 1]!.trade_id).toBe("125"); // newest last

    applyTrades(KEY, msg(true, trades(500, 2)));
    expect(state().trades[KEY]!.map((t) => t.trade_id)).toEqual(["500", "501"]);
  });

  it("candles: the last 5 bars by open time; a newer version of a bar replaces it", () => {
    for (let m = 0; m < 7; m++) applyCandle(CKEY, makeCandle(minute(m), { closed: m < 6 }));
    expect(state().liveCandles[CKEY]!.map((c) => c.open_time)).toEqual([2, 3, 4, 5, 6].map(minute));
    expect(MAX_LIVE_CANDLES).toBe(5);

    applyCandle(CKEY, makeCandle(minute(6), { close: "999", closed: false }));
    const bars = state().liveCandles[CKEY]!;
    expect(bars).toHaveLength(5);
    expect(bars[4]!.close).toBe("999");

    // A late closed version of an older bar is put back in its place, still ascending.
    applyCandle(CKEY, makeCandle(minute(5), { close: "555", closed: true }));
    expect(state().liveCandles[CKEY]!.map((c) => c.close)).toEqual([
      "109.662",
      "109.662",
      "109.662",
      "555",
      "999",
    ]);
  });

  it("candles: closed bars are also kept beyond the last 5, for the chart", () => {
    for (let m = 0; m < 8; m++) applyCandle(CKEY, makeCandle(minute(m), { closed: m < 7 }));
    expect(state().closedCandles[CKEY]!.map((c) => c.open_time)).toEqual(
      [0, 1, 2, 3, 4, 5, 6].map(minute),
    );
  });

  it("tickers are kept by venue and symbol, newest row wins", () => {
    applyTickers([makeMarketTicker("hyperliquid", "SOL-PERP", { mid: "1" })]);
    applyTickers([
      makeMarketTicker("hyperliquid", "SOL-PERP", { mid: "2" }),
      makeMarketTicker("lighter", "SOL-PERP", { mid: "3" }),
    ]);
    expect(state().tickers["hyperliquid|SOL-PERP"]!.mid).toBe("2");
    expect(state().tickers["lighter|SOL-PERP"]!.mid).toBe("3");
  });

  it("a dropped connection clears books and tickers, but keeps trades and candles", () => {
    applyBook("book|binance|SOL-USDC-PERP|", makeBook());
    applyTickers([makeMarketTicker("binance", "SOL-USDC-PERP")]);
    applyCandle(CKEY, makeCandle(minute(0)));
    clearLiveSnapshots();
    expect(state().books).toEqual({});
    expect(state().tickers).toEqual({});
    expect(state().liveCandles[CKEY]).toHaveLength(1);
  });

  it("forgetStream drops one stream's data and error, nothing else", () => {
    applyCandle(CKEY, makeCandle(minute(0)));
    applyCandle("candles|hyperliquid|BTC-PERP|1h", makeCandle(minute(0)));
    setStreamError(CKEY, { code: "venue_unavailable", message: "down" });
    applyTickers([makeMarketTicker("lighter", "PRL-PERP")]);

    forgetStream(CKEY, null);
    expect(state().liveCandles[CKEY]).toBeUndefined();
    expect(state().closedCandles[CKEY]).toBeUndefined();
    expect(state().streamErrors[CKEY]).toBeUndefined();
    expect(state().liveCandles["candles|hyperliquid|BTC-PERP|1h"]).toHaveLength(1);

    forgetStream("ticker|lighter|PRL-PERP|", "lighter|PRL-PERP");
    expect(state().tickers["lighter|PRL-PERP"]).toBeUndefined();
  });
});
