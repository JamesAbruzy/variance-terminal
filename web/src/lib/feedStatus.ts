// How healthy is the live WebSocket feed? Drives the header "feed" dot and the heartbeat line.

import type { WsState } from "../store/feed";

export type FeedStatus = "green" | "amber" | "red";

/** A heartbeat arrives every second; older than this and the feed counts as stale. */
export const FEED_FRESH_MS = 3000;

/**
 * The word for each state, shared by the header feed chip and the heartbeat line so the two can
 * never drift apart. Never "live": LIVE is reserved for the trading mode (the LIVE TRADING badge
 * and the MODE cell), and a green "LIVE" next to "PAPER" could be read as real-money trading.
 */
export const FEED_WORD: Record<FeedStatus, string> = {
  green: "connected",
  amber: "stale",
  red: "offline",
};

/**
 * - red:   the socket is not open
 * - green: the socket is open and a heartbeat arrived less than 3 s ago
 * - amber: the socket is open but heartbeats are late (or none yet)
 *
 * `lastHeartbeatAt` and `now` are both the browser's own clock (Date.now()), never the server's,
 * so a clock difference between laptop and VPS cannot make the feed look fresh or stale.
 */
export function feedStatus(
  wsState: WsState,
  lastHeartbeatAt: number | null,
  now: number,
): FeedStatus {
  if (wsState !== "open") return "red";
  if (lastHeartbeatAt !== null && now - lastHeartbeatAt < FEED_FRESH_MS) return "green";
  return "amber";
}

/**
 * Age of a server-side event (e.g. "engine loop last ran at X") without trusting the browser's
 * clock to match the server's: take the age as the server saw it when it sent the message, then
 * add how long ago (by the browser's clock) we received that message.
 */
export function serverEventAgeMs(
  eventAt: string | null | undefined,
  serverTime: string | null | undefined,
  receivedAt: number | null | undefined,
  now: number,
): number | null {
  if (!eventAt || !serverTime || receivedAt === null || receivedAt === undefined) return null;
  const event = Date.parse(eventAt);
  const server = Date.parse(serverTime);
  if (Number.isNaN(event) || Number.isNaN(server)) return null;
  return Math.max(0, server - event) + Math.max(0, now - receivedAt);
}
