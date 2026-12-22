// Which live streams this browser tab wants, and how many components want each one.
//
// Several components can want the same stream (the watchlist row and the chart header both show
// SOL-PERP's ticker). The engine should get one `subscribe` for it, and one `unsubscribe` only
// when the last of them goes away. This registry counts those references; FeedClient
// (src/ws/feed.ts) does the sending. Plain class, no React, so it is easy to test.

import type { StreamChannel, Timeframe, VenueId, WsSubscribe, WsUnsubscribe } from "../api/types";

/** One live stream: a channel of one market (candles also need a timeframe). */
export interface StreamSubscription {
  channel: StreamChannel;
  venue: VenueId;
  symbol: string;
  timeframe?: Timeframe;
}

/**
 * Books are always asked for 50 levels per side (Phase 3, DECISIONS D-086): the grid editor's
 * exit-slippage walk uses up to 50 bid levels, and one depth for every component keeps a single
 * subscription per book. The chart page's order-book panel still shows only 10. Hyperliquid
 * sends at most 20 whatever we ask (D-077).
 */
export const BOOK_DEPTH = 50;

/**
 * Error codes after which a subscription can never work (the market does not exist, or the
 * message itself was wrong). Such a stream is not sent again after a reconnect; other errors
 * (venue unavailable, too many subscriptions, rate limited) can clear up, so those are re-sent.
 */
export const FATAL_SUBSCRIBE_CODES: ReadonlySet<string> = new Set([
  "unknown_market",
  "bad_message",
]);

/** "candles|hyperliquid|BTC-PERP|15m", "book|binance|SOL-USDC-PERP|". */
export function streamKey(sub: StreamSubscription): string {
  return `${sub.channel}|${sub.venue}|${sub.symbol}|${sub.timeframe ?? ""}`;
}

/** The `subscribe` message for a stream. Only candles carry a timeframe, only books a depth. */
export function subscribeMessage(id: string, sub: StreamSubscription): WsSubscribe {
  const msg: WsSubscribe = {
    type: "subscribe",
    id,
    channel: sub.channel,
    venue: sub.venue,
    symbol: sub.symbol,
  };
  if (sub.channel === "candles" && sub.timeframe) msg.timeframe = sub.timeframe;
  if (sub.channel === "book") msg.depth = BOOK_DEPTH;
  return msg;
}

export function unsubscribeMessage(id: string, sub: StreamSubscription): WsUnsubscribe {
  const msg: WsUnsubscribe = {
    type: "unsubscribe",
    id,
    channel: sub.channel,
    venue: sub.venue,
    symbol: sub.symbol,
  };
  if (sub.channel === "candles" && sub.timeframe) msg.timeframe = sub.timeframe;
  return msg;
}

interface Entry {
  sub: StreamSubscription;
  refs: number;
  /** The engine refused it for good (FATAL_SUBSCRIBE_CODES): never re-sent. */
  failed: boolean;
}

export interface PendingRequest {
  key: string;
  kind: "subscribe" | "unsubscribe";
}

export class SubscriptionRegistry {
  private readonly entries = new Map<string, Entry>();
  /** Requests sent on the current socket that the engine has not answered yet, by message id. */
  private readonly pending = new Map<string, PendingRequest>();
  /**
   * Goes up on every clear(). A release handle remembers the generation it was made in, so a
   * component that unmounts after a sign-out (which cleared everything) cannot remove a reference
   * that a newer component took on the same stream.
   */
  private generationNumber = 0;

  get generation(): number {
    return this.generationNumber;
  }

  /** Add one reference. `first` is true when nobody wanted this stream before. */
  acquire(sub: StreamSubscription): { key: string; first: boolean } {
    const key = streamKey(sub);
    const entry = this.entries.get(key);
    if (entry) {
      entry.refs += 1;
      return { key, first: false };
    }
    this.entries.set(key, { sub: { ...sub }, refs: 1, failed: false });
    return { key, first: true };
  }

  /**
   * Drop one reference. Returns the subscription when that was the last one (the stream is
   * removed; the caller sends `unsubscribe`), otherwise null. An unknown key is ignored.
   */
  release(key: string): { sub: StreamSubscription; failed: boolean } | null {
    const entry = this.entries.get(key);
    if (!entry) return null;
    entry.refs -= 1;
    if (entry.refs > 0) return null;
    this.entries.delete(key);
    return { sub: entry.sub, failed: entry.failed };
  }

  has(key: string): boolean {
    return this.entries.has(key);
  }

  get(key: string): StreamSubscription | undefined {
    return this.entries.get(key)?.sub;
  }

  refCount(key: string): number {
    return this.entries.get(key)?.refs ?? 0;
  }

  markFailed(key: string): void {
    const entry = this.entries.get(key);
    if (entry) entry.failed = true;
  }

  isFailed(key: string): boolean {
    return this.entries.get(key)?.failed ?? false;
  }

  /** Every stream to (re)send after a `hello`, in the order they were first wanted. */
  activeKeys(): string[] {
    return [...this.entries.entries()].filter(([, e]) => !e.failed).map(([key]) => key);
  }

  track(id: string, request: PendingRequest): void {
    this.pending.set(id, request);
  }

  /** The request a reply belongs to (and forget it), or undefined for an unknown id. */
  resolve(id: string): PendingRequest | undefined {
    const request = this.pending.get(id);
    this.pending.delete(id);
    return request;
  }

  /** The socket closed: no reply to an older request can arrive any more. */
  clearPending(): void {
    this.pending.clear();
  }

  /** Forget everything (sign-out). */
  clear(): void {
    this.entries.clear();
    this.pending.clear();
    this.generationNumber += 1;
  }
}
