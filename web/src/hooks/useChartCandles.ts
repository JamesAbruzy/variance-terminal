// A chart's candles: the REST history merged with the live `candles` stream, kept complete across
// reconnects. Shared by the chart page and the grid editor (Phase 3 §11.9), so both follow the
// same two refetch rules.

import { useEffect, useMemo, useRef } from "react";
import { useCandles } from "../api/queries";
import type { CandleData, Timeframe, VenueId } from "../api/types";
import { mergeCandles } from "../components/chart/chartData";
import { useFeedStore } from "../store/feed";
import { useMarketStore } from "../store/market";
import { useLiveCandles } from "./useMarketStream";

export interface ChartCandles {
  /** History plus live bars: ascending, one bar per open time, the forming bar last. */
  candles: CandleData[];
  /** True until the first history answer (the chart shows "Loading…" while it has no bars). */
  historyPending: boolean;
  /** The engine's message when the history request failed (venue unavailable, rate limited…). */
  historyError: string | null;
  /** The engine's message when it refused the live stream. */
  streamError: string | null;
}

/**
 * Order matters: the live stream is subscribed first (useLiveCandles' effect is declared before
 * useCandles' fetch), so no bar can close in the gap between the history and the stream.
 */
export function useChartCandles(
  venue: VenueId,
  symbol: string,
  timeframe: Timeframe,
): ChartCandles {
  const live = useLiveCandles(venue, symbol, timeframe);
  const history = useCandles(venue, symbol, timeframe);
  const { refetch } = history;

  // Rule 1: after a reconnect (every `hello` bumps the epoch) the stream restarts with only the
  // newest bar, so bars that closed while we were away are fetched again from the history.
  const epoch = useMarketStore((s) => s.epoch);
  const seenEpoch = useRef(epoch);
  useEffect(() => {
    if (epoch === seenEpoch.current) return;
    seenEpoch.current = epoch;
    void refetch();
  }, [epoch, refetch]);

  // Rule 2: the same after the VENUE reconnects while our socket stayed up (its heartbeat
  // `connected` goes from false to true): the engine never publishes a bar it did not see close
  // (D-062), so bars that closed during the venue's outage come only from the history. A
  // primitive selector, so the 1 s heartbeat does not re-render the chart when nothing changed.
  const venueConnected = useFeedStore(
    (s) => s.heartbeat?.venues.find((v) => v.id === venue)?.connected ?? null,
  );
  const wasConnected = useRef(venueConnected);
  useEffect(() => {
    const before = wasConnected.current;
    wasConnected.current = venueConnected;
    if (before === false && venueConnected === true) void refetch();
  }, [venueConnected, refetch]);

  const historyBars = history.data?.candles;
  const candles = useMemo(
    () => mergeCandles(mergeCandles(historyBars ?? [], live.closed), live.live),
    [historyBars, live.closed, live.live],
  );

  return {
    candles,
    historyPending: history.isPending,
    historyError: history.isError ? history.error.message : null,
    streamError: live.error?.message ?? null,
  };
}
