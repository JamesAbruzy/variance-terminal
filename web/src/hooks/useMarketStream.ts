// React hooks for live market streams. Each one subscribes when the component mounts (or its
// market changes) and gives the stream back when it unmounts, through the shared FeedClient, which
// counts references so a stream used twice is only subscribed once (src/ws/subscriptions.ts).

import { useEffect } from "react";
import type { CandleData, MarketTicker, Timeframe, TradeData, VenueId, WsBook } from "../api/types";
import { useMarketStore, type StreamError } from "../store/market";
import { getFeedClient } from "../ws/feed";
import { streamKey, type StreamSubscription } from "../ws/subscriptions";

// Stable empty values: a selector that returned a fresh [] each time would make React re-render
// forever (zustand compares the selected value by identity).
const NO_TRADES: TradeData[] = [];
const NO_CANDLES: CandleData[] = [];

/**
 * Hold one stream while mounted. `sub` null = hold nothing (e.g. parameters not known yet).
 * The effect depends on the stream key only, so re-renders do not resubscribe.
 */
export function useStreamSubscription(sub: StreamSubscription | null): void {
  const key = sub === null ? null : streamKey(sub);
  useEffect(() => {
    if (key === null) return;
    const [channel, venue, symbol, timeframe] = key.split("|");
    return getFeedClient().subscribe({
      channel: channel as StreamSubscription["channel"],
      venue: venue as VenueId,
      symbol: symbol!,
      timeframe: timeframe ? (timeframe as Timeframe) : undefined,
    });
  }, [key]);
}

function useStreamError(key: string): StreamError | undefined {
  return useMarketStore((s) => s.streamErrors[key]);
}

export interface BookStream {
  book: WsBook | undefined;
  error: StreamError | undefined;
}

/** The live order book (up to 50 levels per side, best first; Hyperliquid sends 20). */
export function useBook(venue: VenueId, symbol: string): BookStream {
  const sub: StreamSubscription = { channel: "book", venue, symbol };
  const key = streamKey(sub);
  useStreamSubscription(sub);
  return {
    book: useMarketStore((s) => s.books[key]),
    error: useStreamError(key),
  };
}

export interface TradesStream {
  /** Newest last, at most 100. */
  trades: TradeData[];
  error: StreamError | undefined;
}

export function useTrades(venue: VenueId, symbol: string): TradesStream {
  const sub: StreamSubscription = { channel: "trades", venue, symbol };
  const key = streamKey(sub);
  useStreamSubscription(sub);
  return {
    trades: useMarketStore((s) => s.trades[key] ?? NO_TRADES),
    error: useStreamError(key),
  };
}

export interface CandleStream {
  /** The last few bars (forming bar last). */
  live: CandleData[];
  /** Every bar that closed while subscribed, ascending. */
  closed: CandleData[];
  error: StreamError | undefined;
}

export function useLiveCandles(venue: VenueId, symbol: string, timeframe: Timeframe): CandleStream {
  const sub: StreamSubscription = { channel: "candles", venue, symbol, timeframe };
  const key = streamKey(sub);
  useStreamSubscription(sub);
  return {
    live: useMarketStore((s) => s.liveCandles[key] ?? NO_CANDLES),
    closed: useMarketStore((s) => s.closedCandles[key] ?? NO_CANDLES),
    error: useStreamError(key),
  };
}

export interface TickerKey {
  venue: VenueId;
  symbol: string;
}

/**
 * One `ticker` stream per market in `keys`, held while mounted. Returns the store's tickers by
 * `${venue}|${symbol}` (look rows up with tickerKey from src/lib/markets.ts).
 */
export function useTickerStreams(keys: readonly TickerKey[]): Record<string, MarketTicker> {
  // One string for the whole list, so a new array with the same markets does not resubscribe.
  const joined = keys.map((k) => `${k.venue}|${k.symbol}`).join("\n");
  useEffect(() => {
    if (joined === "") return;
    const client = getFeedClient();
    const releases = joined.split("\n").map((line) => {
      const [venue, symbol] = line.split("|");
      return client.subscribe({ channel: "ticker", venue: venue as VenueId, symbol: symbol! });
    });
    return () => releases.forEach((release) => release());
  }, [joined]);
  return useMarketStore((s) => s.tickers);
}
