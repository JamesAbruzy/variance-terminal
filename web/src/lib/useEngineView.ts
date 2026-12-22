// One view of "what is the engine doing right now", used by the header, the status strip, the
// heartbeat line and System Monitoring.
//
// Rule (Phase 1 contract §9.3, Phase 4 §12.1): prefer the latest WebSocket heartbeat while the
// feed is green (fresh, it arrives every second); otherwise fall back to the polled
// /api/system/status response.

import { useEffect, useState } from "react";
import { useSystemStatus } from "../api/queries";
import type {
  ArmState,
  EngineStatus,
  KillState,
  TradingMode,
  VenueHealth,
  WsHeartbeat,
} from "../api/types";
import { useFeedStore } from "../store/feed";
import { killReach, type KillReach } from "./engineUi";
import { feedStatus, serverEventAgeMs, type FeedStatus } from "./feedStatus";

/** The status strip's counters (Phase 4: real values, from the heartbeat or the status poll). */
export interface EngineCounters {
  grids_running: number;
  grids_total: number;
  open_orders: number;
  parked_exits: number;
  rate_budget_remaining: number | null;
  auto_resume: boolean;
}

export interface EngineView {
  feed: FeedStatus;
  source: "feed" | "status" | "none";
  armed: boolean | null;
  /** The arm switch's state; null while unknown. */
  armState: ArmState | null;
  /** The kill switch's state; null while unknown. */
  killState: KillState | null;
  /** Whether this engine holds the trading lease; null while unknown. */
  leaseHeld: boolean | null;
  /** True while a lease this engine held is lost and being retried; null while unknown. */
  leaseLost: boolean | null;
  /** Whether this engine's kill switch can reach any order (see killReach). */
  killReach: KillReach;
  tradingMode: TradingMode | null;
  /** The strip's counters; null while unknown. */
  counters: EngineCounters | null;
  version: string | null;
  venues: VenueHealth[];
  lastHeartbeatAt: number | null;
  lastLoopAgeMs: number | null;
  lastVenueReadAgeMs: number | null;
  /** Age of a server timestamp from the same message, measured without trusting clock sync. */
  ageOf: (serverIso: string | null) => number | null;
}

const ARM_STATES: readonly ArmState[] = ["disarmed", "arming", "armed", "disarming"];
const KILL_STATES: readonly KillState[] = ["idle", "running", "done"];

/**
 * The arm state, read defensively: an engine from before Phase 4 sends only `armed`, and an
 * unreadable value must never be shown as a state it is not. Unknown text -> derived from `armed`.
 */
function readArmState(value: unknown, armed: boolean): ArmState {
  return ARM_STATES.includes(value as ArmState)
    ? (value as ArmState)
    : armed
      ? "armed"
      : "disarmed";
}

/** The kill state, or null when the engine did not say (never guessed as "idle"). */
function readKillState(value: unknown): KillState | null {
  return KILL_STATES.includes(value as KillState) ? (value as KillState) : null;
}

/** A boolean field, or null when it is missing or not a boolean (never guessed). */
function readBool(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

/** The lease fields of a heartbeat's or a status response's engine block. */
function leaseFields(engine: {
  lease_held?: unknown;
  lease_lost?: unknown;
  kill_allowed?: unknown;
}): { leaseHeld: boolean | null; leaseLost: boolean | null; killReach: KillReach } {
  const leaseHeld = readBool(engine.lease_held);
  const leaseLost = readBool(engine.lease_lost);
  return {
    leaseHeld,
    leaseLost,
    killReach: killReach({ leaseHeld, leaseLost, killAllowed: readBool(engine.kill_allowed) }),
  };
}

/** The counters of a status response. */
function statusCounters(engine: EngineStatus): EngineCounters {
  return {
    grids_running: engine.grids_running,
    grids_total: engine.grids_total,
    open_orders: engine.open_orders,
    parked_exits: engine.parked_exits,
    rate_budget_remaining: engine.rate_budget_remaining,
    auto_resume: engine.auto_resume,
  };
}

/**
 * The counters of a heartbeat, or null when it has none (an engine from before Phase 4 sends a
 * heartbeat without them; then the status poll's counters are used instead).
 */
function heartbeatCounters(engine: WsHeartbeat["engine"]): EngineCounters | null {
  if (typeof engine.open_orders !== "number" || typeof engine.grids_total !== "number") {
    return null;
  }
  return {
    grids_running: engine.grids_running,
    grids_total: engine.grids_total,
    open_orders: engine.open_orders,
    parked_exits: engine.parked_exits,
    rate_budget_remaining: engine.rate_budget_remaining ?? null,
    auto_resume: engine.auto_resume === true,
  };
}

export function useEngineView(now: number): EngineView {
  const wsState = useFeedStore((s) => s.wsState);
  const lastHeartbeatAt = useFeedStore((s) => s.lastHeartbeatAt);
  const heartbeat = useFeedStore((s) => s.heartbeat);
  const status = useSystemStatus();

  const feed = feedStatus(wsState, lastHeartbeatAt, now);
  // React Query keeps the last good response even when the newest poll failed. For a trading
  // screen, old values shown as current are misleading (e.g. "DISARMED" while the engine is
  // unreachable), so a failed latest poll counts as "unknown".
  const statusData = status.isError ? null : (status.data ?? null);
  const version = statusData?.version ?? null;

  if (feed === "green" && heartbeat) {
    const ageOf = (iso: string | null) =>
      serverEventAgeMs(iso, heartbeat.server_time, lastHeartbeatAt, now);
    const engine = heartbeat.engine;
    return {
      feed,
      source: "feed",
      armed: engine.armed,
      armState: readArmState(engine.arm_state, engine.armed),
      killState: readKillState(engine.kill_state),
      ...leaseFields(engine),
      tradingMode: engine.trading_mode,
      counters:
        heartbeatCounters(engine) ?? (statusData ? statusCounters(statusData.engine) : null),
      version,
      venues: heartbeat.venues,
      lastHeartbeatAt,
      lastLoopAgeMs: ageOf(engine.last_loop_at),
      lastVenueReadAgeMs: ageOf(engine.last_venue_read_at),
      ageOf,
    };
  }

  if (statusData) {
    // dataUpdatedAt is the browser time when this response arrived.
    const ageOf = (iso: string | null) =>
      serverEventAgeMs(iso, statusData.server_time, status.dataUpdatedAt, now);
    const engine = statusData.engine;
    return {
      feed,
      source: "status",
      armed: engine.armed,
      armState: readArmState(engine.arm_state, engine.armed),
      killState: readKillState(engine.kill_state),
      ...leaseFields(engine),
      tradingMode: statusData.trading_mode,
      counters: statusCounters(engine),
      version,
      venues: statusData.venues,
      lastHeartbeatAt,
      lastLoopAgeMs: ageOf(engine.last_loop_at),
      lastVenueReadAgeMs: ageOf(engine.last_venue_read_at),
      ageOf,
    };
  }

  return {
    feed,
    source: "none",
    armed: null,
    armState: null,
    killState: null,
    leaseHeld: null,
    leaseLost: null,
    killReach: "unknown",
    tradingMode: null,
    counters: null,
    version: null,
    venues: [],
    lastHeartbeatAt,
    lastLoopAgeMs: null,
    lastVenueReadAgeMs: null,
    ageOf: () => null,
  };
}

/** Is the feed green right now, by the browser's own clock? */
function feedGreenNow(): boolean {
  const { wsState, lastHeartbeatAt } = useFeedStore.getState();
  return feedStatus(wsState, lastHeartbeatAt, Date.now()) === "green";
}

/**
 * Whether the live feed is green, for components that only need that answer: unlike
 * useNow + useEngineView, it re-renders its caller only when the answer changes, not every second.
 * The grid list uses it, so its up to 200 rows are not redrawn by a clock (Phase 4 review).
 *
 * It is re-checked on every feed store change and once a second (a feed goes stale when
 * heartbeats stop arriving, which changes nothing in the store).
 */
export function useFeedGreen(): boolean {
  const [green, setGreen] = useState(feedGreenNow);
  useEffect(() => {
    // React skips the re-render when the value did not change.
    const update = () => setGreen(feedGreenNow());
    update();
    const unsubscribe = useFeedStore.subscribe(update);
    const id = window.setInterval(update, 1000);
    return () => {
      unsubscribe();
      window.clearInterval(id);
    };
  }, []);
  return green;
}

/**
 * The arm switch's and the kill switch's states (null while unknown), read like useEngineView
 * does (the heartbeat while the feed is green, else the status poll), without a per-second
 * clock: pass useFeedGreen()'s answer. The grid editor's banner uses it to say whether a save
 * re-places the bids now or only once the engine is armed.
 */
export function useArmState(feedGreen: boolean): {
  armState: ArmState | null;
  killState: KillState | null;
} {
  // Two selectors that each return a plain value, so the store's snapshot stays stable.
  const fromHeartbeat = useFeedStore((s) =>
    s.heartbeat ? readArmState(s.heartbeat.engine.arm_state, s.heartbeat.engine.armed) : undefined,
  );
  const killFromHeartbeat = useFeedStore((s) =>
    s.heartbeat ? readKillState(s.heartbeat.engine.kill_state) : null,
  );
  const status = useSystemStatus();
  if (feedGreen && fromHeartbeat !== undefined) {
    return { armState: fromHeartbeat, killState: killFromHeartbeat };
  }
  const statusData = status.isError ? null : (status.data ?? null);
  if (!statusData) return { armState: null, killState: null };
  return {
    armState: readArmState(statusData.engine.arm_state, statusData.engine.armed),
    killState: readKillState(statusData.engine.kill_state),
  };
}

/**
 * Whether this engine holds the trading lease (null while unknown), read like useEngineView does
 * (the heartbeat while the feed is green, else the status poll), without a per-second clock:
 * pass useFeedGreen()'s answer.
 */
export function useLeaseHeld(feedGreen: boolean): boolean | null {
  const fromHeartbeat = useFeedStore((s) =>
    s.heartbeat ? readBool(s.heartbeat.engine.lease_held) : undefined,
  );
  const status = useSystemStatus();
  if (feedGreen && fromHeartbeat !== undefined) return fromHeartbeat;
  const statusData = status.isError ? null : (status.data ?? null);
  return statusData ? readBool(statusData.engine.lease_held) : null;
}
