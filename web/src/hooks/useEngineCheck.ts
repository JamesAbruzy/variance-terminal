// The grid editor's "Engine check" (Phase 3 §11.8, DECISIONS D-079).
//
// The browser previews every edit with its own copy of the grid maths. To prove the copy agrees
// with the engine (which decides on Save and will run the grid), the editor asks the engine for
// its preview of exactly the same draft, order book and ticker, 800 ms after the last change,
// and compares the two results field by field, to the last character.
//
// One request at a time; an answer for an older draft is ignored.

import { useEffect, useRef, useState } from "react";
import { useGridPreviewCheck } from "../api/queries";
import type {
  BookSnapshot,
  DecimalString,
  GridConfig,
  MarketListing,
  TickerPrices,
} from "../api/types";
import type { EngineCheckState } from "../components/grid/PreviewPanels";
import { previewGrid } from "../lib/grid";
import { firstDifference } from "../lib/gridUi";

/** How long the draft must stay unchanged before the engine is asked. */
export const ENGINE_CHECK_DELAY_MS = 800;

export function useEngineCheck({
  draft,
  valid,
  meta,
  venueOrderCap,
  makerFee,
  book,
  ticker,
}: {
  draft: GridConfig;
  /** validateDraft found nothing: only such a draft can be previewed (and compared). */
  valid: boolean;
  meta: MarketListing;
  venueOrderCap: number | null;
  /** The account's maker fee, the same value the engine uses (GET /api/venues). */
  makerFee: DecimalString | null;
  book: BookSnapshot | null;
  ticker: TickerPrices | null;
}): EngineCheckState {
  const check = useGridPreviewCheck();
  // The latest answer, with the draft it is about: a newer draft shows "checking" until its own
  // answer arrives, never an older draft's tick.
  const [result, setResult] = useState<{ about: GridConfig | null; check: EngineCheckState }>({
    about: null,
    check: { state: "idle" },
  });

  // The newest inputs, read when the timer fires (the book moves on its own; the timer only
  // restarts when the draft changes, or it would never fire on a busy market).
  const latest = useRef({ meta, venueOrderCap, makerFee, book, ticker, ask: check.mutateAsync });
  useEffect(() => {
    latest.current = { meta, venueOrderCap, makerFee, book, ticker, ask: check.mutateAsync };
  });

  /** Increases with every check started; only the newest one may show its answer. */
  const seq = useRef(0);
  const inFlight = useRef(false);
  /** A check that came due while another was in flight: sent when that one finishes. */
  const queued = useRef<{ config: GridConfig; id: number } | null>(null);

  useEffect(() => {
    if (!valid) return;
    let cancelled = false;

    const send = (config: GridConfig, id: number) => {
      const {
        meta: m,
        venueOrderCap: cap,
        makerFee: fee,
        book: b,
        ticker: t,
        ask,
      } = latest.current;
      const show = (check: EngineCheckState) => setResult({ about: config, check });
      // The browser's own answer for this exact snapshot, kept for the comparison.
      let browser: unknown;
      try {
        browser = previewGrid(config, {
          meta: m,
          book: b,
          ticker: t,
          venue_order_cap: cap,
          maker_fee: fee,
        });
      } catch (err) {
        show({ state: "unavailable", message: `the browser preview failed: ${String(err)}` });
        return;
      }
      inFlight.current = true;
      ask({ config, market: { book: b, ticker: t } })
        .then((answer) => {
          if (id !== seq.current) return; // an older draft's answer
          const diff = firstDifference(browser, answer.result);
          if (diff) {
            // Loud on purpose: the browser's maths disagrees with the engine's (a bug to report).
            console.error("Grid engine check differs at", diff.path, diff);
            show({ state: "differs", diff });
          } else {
            show({ state: "ok" });
          }
        })
        .catch((err: unknown) => {
          if (id !== seq.current) return;
          show({ state: "unavailable", message: err instanceof Error ? err.message : String(err) });
        })
        .finally(() => {
          inFlight.current = false;
          const next = queued.current;
          queued.current = null;
          if (next) send(next.config, next.id);
        });
    };

    const timer = window.setTimeout(() => {
      if (cancelled) return;
      seq.current += 1;
      const id = seq.current;
      if (inFlight.current) queued.current = { config: draft, id };
      else send(draft, id);
    }, ENGINE_CHECK_DELAY_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [draft, valid]);

  // While the draft has errors there is nothing to compare.
  if (!valid) return { state: "idle" };
  return result.about === draft ? result.check : { state: "checking" };
}
