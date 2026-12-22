// WebSocket client for the engine's live feed (GET /ws, contract §6).
//
// What it does:
// - connects to ws(s)://<this host>/ws (same origin; the session cookie goes along automatically)
// - stores every heartbeat in the feed store, stamped with the browser's receive time
// - reconnects with backoff after network problems or server restarts
// - closes and reconnects a socket that has gone silent for 5 s (a "half-open" connection)
// - stops for good on 4401 (signed out) and 4403 (origin rejected), because retrying cannot help
// - Phase 2: market-data subscriptions (Phase 2 contract §11, §12.3). Components call
//   subscribe(); streams are reference-counted (src/ws/subscriptions.ts), sent once the server
//   has said `hello`, and sent again after every reconnect, because the server forgets them when
//   a socket closes. Book, trade, candle and ticker messages go to the market store
//   (src/store/market.ts).
// - Phase 4: `grids_runtime` messages (every grid's live figures) go to the engine store
//   (src/store/engine.ts). They need no subscription: the engine sends them to every socket.

import { notifyUnauthorized } from "../api/client";
import type { WsError, WsServerMessage } from "../api/types";
import { tickerKey } from "../lib/markets";
import { applyGridsRuntime, resetEngineStore } from "../store/engine";
import { initialFeedState, useFeedStore } from "../store/feed";
import {
  applyBook,
  applyCandle,
  applyTickers,
  applyTrades,
  bumpEpoch,
  clearLiveSnapshots,
  clearStreamError,
  forgetStream,
  resetMarketStore,
  setStreamError,
} from "../store/market";
import {
  FATAL_SUBSCRIBE_CODES,
  SubscriptionRegistry,
  streamKey,
  subscribeMessage,
  unsubscribeMessage,
  type StreamSubscription,
} from "./subscriptions";

/** The parts of the browser WebSocket we use. Tests pass a fake that implements just these. */
export interface FeedSocket {
  onopen: ((ev: Event) => void) | null;
  onmessage: ((ev: MessageEvent) => void) | null;
  onclose: ((ev: CloseEvent) => void) | null;
  onerror: ((ev: Event) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

export type SocketFactory = (url: string) => FeedSocket;

export const CLOSE_UNAUTHORIZED = 4401;
export const CLOSE_ORIGIN_REJECTED = 4403;
/** Our own code when we give up on a silent socket. */
export const CLOSE_STALE = 4000;

export const STALE_AFTER_MS = 5000;
export const ORIGIN_REJECTED_MESSAGE = "WebSocket origin rejected: check ALLOWED_ORIGINS";

const BACKOFF_BASE_MS = 500;
const BACKOFF_CAP_MS = 10_000;

/**
 * The engine drops client messages above 20 a second (bursts of 60) with a `rate_limited` error.
 * A subscribe it dropped is sent again after this delay instead of waiting for the next
 * reconnect, so a page never sits on a stream that silently never started.
 */
export const RESUBSCRIBE_AFTER_RATE_LIMIT_MS = 1000;

/**
 * Delay before reconnect attempt number `attempt` (0-based):
 * 500 ms, 1 s, 2 s, 4 s, 8 s, then capped at 10 s, each times a random factor in [0.8, 1.2).
 * The randomness ("jitter") stops many tabs from reconnecting in lockstep after a restart.
 */
export function nextBackoffMs(attempt: number, random: () => number = Math.random): number {
  const safeAttempt = Number.isFinite(attempt) ? Math.max(0, Math.floor(attempt)) : 0;
  const base = Math.min(BACKOFF_BASE_MS * 2 ** safeAttempt, BACKOFF_CAP_MS);
  const factor = 0.8 + 0.4 * random();
  return Math.round(base * factor);
}

/** ws://host/ws on plain HTTP, wss://host/ws on HTTPS. */
export function defaultFeedUrl(): string {
  const scheme = window.location.protocol === "https:" ? "wss" : "ws";
  return `${scheme}://${window.location.host}/ws`;
}

export interface FeedClientOptions {
  url?: string;
  socketFactory?: SocketFactory;
  /** Called on close code 4401. Defaults to the app-wide "signed out" handler. */
  onUnauthorized?: () => void;
  random?: () => number;
  now?: () => number;
}

export class FeedClient {
  private readonly url: string;
  private readonly socketFactory: SocketFactory;
  private readonly onUnauthorized: () => void;
  private readonly random: () => number;
  private readonly now: () => number;

  private socket: FeedSocket | null = null;
  private running = false;
  /** Reconnect attempts since the last heartbeat; drives the backoff delay. */
  private attempt = 0;
  private gotHeartbeatOnThisSocket = false;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private staleTimer: ReturnType<typeof setTimeout> | null = null;

  private readonly registry = new SubscriptionRegistry();
  /** True once the current socket has said `hello`: only then may subscriptions be sent. */
  private ready = false;
  /** Message ids "s1", "s2", ... for this client; never reused, so a late reply is not misread. */
  private idCounter = 0;
  private readonly resubscribeTimers = new Set<ReturnType<typeof setTimeout>>();

  constructor(options: FeedClientOptions = {}) {
    this.url = options.url ?? defaultFeedUrl();
    this.socketFactory = options.socketFactory ?? ((url) => new WebSocket(url));
    this.onUnauthorized = options.onUnauthorized ?? notifyUnauthorized;
    this.random = options.random ?? Math.random;
    this.now = options.now ?? Date.now;
  }

  /** Start connecting. Calling it while already running does nothing. */
  start(): void {
    if (this.running) return;
    this.running = true;
    this.attempt = 0;
    useFeedStore.setState({ fatalError: null });
    this.connect();
  }

  /** Disconnect for good (logout, leaving the app); clear the live state and all subscriptions. */
  stop(): void {
    this.running = false;
    this.clearTimers();
    this.detachAndClose(1000, "client stopped");
    useFeedStore.setState({ ...initialFeedState });
    this.forgetAllStreams();
  }

  isRunning(): boolean {
    return this.running;
  }

  /**
   * Ask for a live stream. Returns the function that gives it back: call it when the component no
   * longer needs the stream (calling it again does nothing). The first user of a stream sends
   * `subscribe` (now, or after the next `hello`); the last one to give it back sends
   * `unsubscribe` at once and clears the stream's data from the market store.
   */
  subscribe(sub: StreamSubscription): () => void {
    const generation = this.registry.generation;
    const { key, first } = this.registry.acquire(sub);
    if (first && this.ready) this.sendSubscribe(key);

    let released = false;
    return () => {
      // A second call, or a call after a sign-out cleared everything, must not remove a newer
      // reference to the same stream.
      if (released || generation !== this.registry.generation) return;
      released = true;
      const last = this.registry.release(key);
      if (!last) return;
      // A stream the engine refused for good was never active there: nothing to undo.
      if (this.ready && !last.failed) this.send(unsubscribeMessage(this.newId(), last.sub));
      const ticker =
        last.sub.channel === "ticker" ? tickerKey(last.sub.venue, last.sub.symbol) : null;
      forgetStream(key, ticker);
    };
  }

  /** How many components hold a stream right now (for tests and debugging). */
  refCount(sub: StreamSubscription): number {
    return this.registry.refCount(streamKey(sub));
  }

  private connect(): void {
    this.clearTimers();
    this.gotHeartbeatOnThisSocket = false;
    useFeedStore.setState({ wsState: "connecting" });

    let socket: FeedSocket;
    try {
      socket = this.socketFactory(this.url);
    } catch {
      // A malformed URL or a browser refusing the socket: treat it like a failed connection.
      this.scheduleReconnect();
      return;
    }
    this.socket = socket;

    socket.onopen = () => {
      useFeedStore.setState({ wsState: "open" });
      this.armStaleTimer();
    };
    socket.onmessage = (event) => {
      this.armStaleTimer(); // any message at all proves the connection is alive
      this.handleMessage(event.data);
    };
    socket.onerror = () => {
      // Nothing to do: browsers always follow an error with a close event, handled below.
    };
    socket.onclose = (event) => {
      this.handleClose(event.code);
    };
  }

  private handleMessage(data: unknown): void {
    if (typeof data !== "string") return; // the engine only sends text frames
    let msg: WsServerMessage;
    try {
      msg = JSON.parse(data) as WsServerMessage;
    } catch {
      return;
    }
    if (typeof msg !== "object" || msg === null) return;
    switch (msg.type) {
      case "heartbeat":
        useFeedStore.setState({ heartbeat: msg, lastHeartbeatAt: this.now() });
        if (!this.gotHeartbeatOnThisSocket) {
          // The connection really works again, so the next failure starts from a short delay.
          this.gotHeartbeatOnThisSocket = true;
          this.attempt = 0;
        }
        break;
      case "hello":
        this.handleHello();
        break;
      case "subscribed": {
        const request = this.registry.resolve(msg.id);
        // The stream works now, so an older error (say, "venue unavailable") no longer applies.
        if (request?.kind === "subscribe") clearStreamError(request.key);
        break;
      }
      case "unsubscribed":
        this.registry.resolve(msg.id);
        break;
      case "error":
        this.handleError(msg);
        break;
      // Data is stored only for streams this tab still holds: a message already on its way when
      // the last user gave its stream back must not bring that stream's data back to life.
      case "book": {
        const key = streamKey({ channel: "book", venue: msg.venue, symbol: msg.symbol });
        if (this.registry.has(key)) applyBook(key, msg);
        break;
      }
      case "trades": {
        const key = streamKey({ channel: "trades", venue: msg.venue, symbol: msg.symbol });
        if (this.registry.has(key)) applyTrades(key, msg);
        break;
      }
      case "candle": {
        const key = streamKey({
          channel: "candles",
          venue: msg.venue,
          symbol: msg.symbol,
          timeframe: msg.timeframe,
        });
        if (this.registry.has(key)) applyCandle(key, msg.candle);
        break;
      }
      case "tickers":
        applyTickers(
          msg.tickers.filter((t) =>
            this.registry.has(streamKey({ channel: "ticker", venue: t.venue, symbol: t.symbol })),
          ),
        );
        break;
      case "grids_runtime":
        // Stamped with the browser's receive time, like heartbeats (never the server's clock).
        applyGridsRuntime(msg, this.now());
        break;
      // pong needs no action. Unknown types are ignored on purpose, so a newer engine can add
      // message types without breaking an older UI.
    }
  }

  /** The server is ready for this socket: (re)send every stream we hold, with new ids. */
  private handleHello(): void {
    this.ready = true;
    this.registry.clearPending();
    bumpEpoch();
    for (const key of this.registry.activeKeys()) this.sendSubscribe(key);
  }

  /** An `error` that answers one of our subscribes is stored for the component to show. */
  private handleError(msg: WsError): void {
    // No usable id (e.g. a bad_message the server could not read an id from): nothing to match.
    if (typeof msg.id !== "string") return;
    const request = this.registry.resolve(msg.id);
    if (request?.kind !== "subscribe" || !this.registry.has(request.key)) return;
    setStreamError(request.key, { code: msg.code, message: msg.message });
    if (FATAL_SUBSCRIBE_CODES.has(msg.code)) {
      this.registry.markFailed(request.key);
    } else if (msg.code === "rate_limited") {
      this.scheduleResubscribe(request.key);
    }
  }

  private scheduleResubscribe(key: string): void {
    const timer = setTimeout(() => {
      this.resubscribeTimers.delete(timer);
      if (this.ready && this.registry.has(key) && !this.registry.isFailed(key)) {
        this.sendSubscribe(key);
      }
    }, RESUBSCRIBE_AFTER_RATE_LIMIT_MS);
    this.resubscribeTimers.add(timer);
  }

  private newId(): string {
    this.idCounter += 1;
    return `s${this.idCounter}`;
  }

  private sendSubscribe(key: string): void {
    const sub = this.registry.get(key);
    if (!sub) return;
    const id = this.newId();
    this.registry.track(id, { key, kind: "subscribe" });
    this.send(subscribeMessage(id, sub));
  }

  private send(message: object): void {
    try {
      this.socket?.send(JSON.stringify(message));
    } catch {
      // The socket is closing. Its close event follows, and every stream is sent again after
      // the next hello anyway.
    }
  }

  /**
   * The current socket is gone (closed or replaced): nothing more can be sent on it, replies to
   * it will never come, and the books and tickers it delivered are no longer live.
   */
  private socketGone(): void {
    this.ready = false;
    this.registry.clearPending();
    for (const timer of this.resubscribeTimers) clearTimeout(timer);
    this.resubscribeTimers.clear();
    clearLiveSnapshots();
  }

  /** Signed out: forget every stream, all market data and the grid figures of the old session. */
  private forgetAllStreams(): void {
    this.socketGone();
    this.registry.clear();
    resetMarketStore();
    resetEngineStore();
  }

  private handleClose(code: number): void {
    this.clearTimers();
    this.socket = null;
    this.socketGone();
    useFeedStore.setState({ wsState: "closed" });
    if (!this.running) return;

    if (code === CLOSE_UNAUTHORIZED) {
      // The session ended (logout, expiry, idle). Reconnecting would just be rejected again.
      this.running = false;
      useFeedStore.setState({ ...initialFeedState });
      this.forgetAllStreams();
      this.onUnauthorized();
      return;
    }
    if (code === CLOSE_ORIGIN_REJECTED) {
      // A configuration problem on the server; keep showing it instead of retrying forever.
      this.running = false;
      useFeedStore.setState({ fatalError: ORIGIN_REJECTED_MESSAGE });
      return;
    }
    this.scheduleReconnect();
  }

  private scheduleReconnect(): void {
    if (!this.running) return;
    const delay = nextBackoffMs(this.attempt, this.random);
    this.attempt += 1;
    useFeedStore.setState({ wsState: "closed" });
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.running) this.connect();
    }, delay);
  }

  /** (Re)start the 5 s silence timer. */
  private armStaleTimer(): void {
    if (this.staleTimer !== null) clearTimeout(this.staleTimer);
    this.staleTimer = setTimeout(() => {
      this.staleTimer = null;
      // The socket looks open but nothing arrives. Do not wait for the browser to notice a dead
      // TCP connection (that can take minutes): close it ourselves and reconnect right away.
      this.detachAndClose(CLOSE_STALE, "no message for 5 s");
      this.scheduleReconnect();
    }, STALE_AFTER_MS);
  }

  /** Close the current socket after unhooking our handlers, so its close event is ignored. */
  private detachAndClose(code: number, reason: string): void {
    const socket = this.socket;
    if (!socket) return;
    this.socket = null;
    this.socketGone();
    socket.onopen = null;
    socket.onmessage = null;
    socket.onerror = null;
    socket.onclose = null;
    try {
      socket.close(code, reason);
    } catch {
      // Already closed or still connecting in an odd state; either way we are done with it.
    }
  }

  private clearTimers(): void {
    if (this.reconnectTimer !== null) clearTimeout(this.reconnectTimer);
    if (this.staleTimer !== null) clearTimeout(this.staleTimer);
    this.reconnectTimer = null;
    this.staleTimer = null;
  }
}

// One feed per browser tab. Created lazily so importing this module has no side effects.
let sharedClient: FeedClient | null = null;

export function getFeedClient(): FeedClient {
  sharedClient ??= new FeedClient();
  return sharedClient;
}
