// Live market data from the WebSocket (books, trades, candles, tickers), by stream key.
//
// Only FeedClient (src/ws/feed.ts) writes here, through the apply* functions below; components
// read it through the hooks in src/hooks/useMarketStream.ts. The values are the engine's strings,
// stored as they arrived (DECISIONS D-063).

import { create } from "zustand";
import type { CandleData, MarketTicker, TradeData, WsBook, WsTrades } from "../api/types";
import { tickerKey } from "../lib/markets";

/** Newest trades kept per stream (the chart page shows 30). */
export const MAX_TRADES = 100;
/** Bars kept per candle stream: the forming bar and the few before it (contract §12.3). */
export const MAX_LIVE_CANDLES = 5;
/**
 * Closed bars kept per candle stream while it is subscribed. The 5 live bars alone would leave a
 * hole between the REST history (fetched once) and the newest bars on a chart left open for a
 * while, so the chart merges these in too (a 1m chart open for 16 hours stays complete).
 */
export const MAX_CLOSED_CANDLES = 1000;

export interface StreamError {
  code: string;
  message: string;
}

export interface MarketStreamState {
  books: Record<string, WsBook>;
  /** Newest last, at most MAX_TRADES; a snapshot message replaces the list. */
  trades: Record<string, TradeData[]>;
  /** The last MAX_LIVE_CANDLES bars by open time; a newer version of a bar replaces it. */
  liveCandles: Record<string, CandleData[]>;
  /** Every bar that closed while subscribed (up to MAX_CLOSED_CANDLES), ascending. */
  closedCandles: Record<string, CandleData[]>;
  /** By `${venue}|${symbol}` (tickerKey). */
  tickers: Record<string, MarketTicker>;
  /** The engine's answer to a failed subscribe, by stream key. */
  streamErrors: Record<string, StreamError>;
  /**
   * Counts the `hello` messages received since the feed started. It goes up after every
   * (re)connect, so a page can re-fetch REST data that may have missed updates during the gap.
   */
  epoch: number;
}

export const initialMarketState: MarketStreamState = {
  books: {},
  trades: {},
  liveCandles: {},
  closedCandles: {},
  tickers: {},
  streamErrors: {},
  epoch: 0,
};

export const useMarketStore = create<MarketStreamState>(() => ({ ...initialMarketState }));

export function resetMarketStore(): void {
  useMarketStore.setState({ ...initialMarketState });
}

/** A copy of `record` without `key` (the store's records are replaced, never mutated). */
function without<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) return record;
  const copy = { ...record };
  delete copy[key];
  return copy;
}

export function applyBook(key: string, book: WsBook): void {
  useMarketStore.setState((s) => ({ books: { ...s.books, [key]: book } }));
}

export function applyTrades(key: string, msg: WsTrades): void {
  useMarketStore.setState((s) => {
    // Trades arrive oldest first, so appending keeps the list newest last.
    const base = msg.snapshot ? [] : (s.trades[key] ?? []);
    return { trades: { ...s.trades, [key]: [...base, ...msg.trades].slice(-MAX_TRADES) } };
  });
}

/** Put `bar` into an ascending list by open time, replacing an older version of the same bar. */
function upsertBar(bars: readonly CandleData[], bar: CandleData, max: number): CandleData[] {
  const time = Date.parse(bar.open_time);
  const others = bars.filter((b) => Date.parse(b.open_time) !== time);
  others.push(bar);
  others.sort((a, b) => Date.parse(a.open_time) - Date.parse(b.open_time));
  return others.slice(-max);
}

export function applyCandle(key: string, candle: CandleData): void {
  useMarketStore.setState((s) => {
    const next: Partial<MarketStreamState> = {
      liveCandles: {
        ...s.liveCandles,
        [key]: upsertBar(s.liveCandles[key] ?? [], candle, MAX_LIVE_CANDLES),
      },
    };
    if (candle.closed) {
      next.closedCandles = {
        ...s.closedCandles,
        [key]: upsertBar(s.closedCandles[key] ?? [], candle, MAX_CLOSED_CANDLES),
      };
    }
    return next;
  });
}

export function applyTickers(tickers: readonly MarketTicker[]): void {
  if (tickers.length === 0) return;
  useMarketStore.setState((s) => {
    const next = { ...s.tickers };
    for (const t of tickers) next[tickerKey(t.venue, t.symbol)] = t;
    return { tickers: next };
  });
}

export function setStreamError(key: string, error: StreamError): void {
  useMarketStore.setState((s) => ({ streamErrors: { ...s.streamErrors, [key]: error } }));
}

export function clearStreamError(key: string): void {
  useMarketStore.setState((s) => ({ streamErrors: without(s.streamErrors, key) }));
}

export function bumpEpoch(): void {
  useMarketStore.setState((s) => ({ epoch: s.epoch + 1 }));
}

/**
 * The connection dropped. Books and tickers describe "now", so they are cleared rather than shown
 * frozen as if they were still live. After the reconnect, each re-sent subscription is answered
 * with the engine's current value if it holds one: a book only while its venue is connected and
 * the book's sync has not restarted (it can be a few seconds old on a quiet market), otherwise
 * nothing until the venue sends one ("Waiting for the order book…"). Trades and candles are
 * history that stays true, so they are kept.
 */
export function clearLiveSnapshots(): void {
  useMarketStore.setState({ books: {}, tickers: {} });
}

/**
 * The last user of a stream went away: forget its data, so a later visit never shows an old
 * snapshot as current. `tickerId` is the `${venue}|${symbol}` key of a ticker stream.
 */
export function forgetStream(key: string, tickerId: string | null): void {
  useMarketStore.setState((s) => ({
    books: without(s.books, key),
    trades: without(s.trades, key),
    liveCandles: without(s.liveCandles, key),
    closedCandles: without(s.closedCandles, key),
    tickers: tickerId === null ? s.tickers : without(s.tickers, tickerId),
    streamErrors: without(s.streamErrors, key),
  }));
}
