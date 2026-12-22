// The engine's banners (Phase 4 §12.3), most serious first.
// - On every page (rendered by the app shell): the kill switch's progress (KillBanner, in
//   KillSwitch.tsx) and the trading lease (LeaseBanner, here).
// - On the Grid Trading page only: halted paper venues and orders resting from before a restart
//   (GridPageBanners).

import { useEngineControl } from "../../api/queries";
import {
  LEASE_FALLBACK,
  haltedText,
  restingAfterRestartText,
  restingFromBeforeRestart,
} from "../../lib/engineUi";
import { useFeedGreen, useLeaseHeld } from "../../lib/useEngineView";

// Phase 4 review: the engine settings (re-arm, Discord, park far exits) are disabled too, since
// a change stored here would not reach the engine that trades. LEASE_FALLBACK (the sentence used
// until the engine's own is read) lives in lib/engineUi.ts, shared with those panels.
export const LEASE_DISABLED =
  "Arming, switching grids on and changing engine settings are disabled in this window.";

/**
 * "Another engine holds the trading lease … Arming, switching grids on and changing engine
 * settings are disabled in this window." on every page while this engine does not hold the trading lease (Phase 4 review): it
 * trades nothing and its kill switch reaches no order, while an engine that holds the lease may be
 * trading. Shown on every page, so the operator never mistakes this window for the trading one.
 *
 * Whether the lease is held comes from the heartbeat (or the status poll), which are always
 * fresh and need no per-second clock here. The engine's own sentence (GET /api/engine: which
 * engine holds it, or that a lost lease is being retried) is polled only while the lease is not
 * held, and used only when that answer agrees, so a cached answer from earlier never shows.
 * Unknown (no heartbeat and no status yet) shows nothing.
 */
export function LeaseBanner() {
  const leaseHeld = useLeaseHeld(useFeedGreen());
  const notHeld = leaseHeld === false;
  const control = useEngineControl(notHeld);
  if (!notHeld) return null;
  const data = control.isError ? null : (control.data ?? null);
  const message =
    data && !data.lease.held ? (data.lease.message ?? LEASE_FALLBACK) : LEASE_FALLBACK;
  return (
    <div
      role="alert"
      data-testid="lease-banner"
      className="border-b border-danger/40 bg-danger/10 px-3 py-1 text-[12px] font-medium text-danger"
    >
      {message} {LEASE_DISABLED}
    </div>
  );
}

/** The Grid Trading page's own banners: halted paper venues, orders from before a restart. */
export function GridPageBanners() {
  const control = useEngineControl();
  const data = control.data;
  if (!data || control.isError) return null;
  const resting = restingFromBeforeRestart(data);
  const danger = "rounded border border-danger/40 bg-danger/10 px-2 py-1 text-[12px] text-danger";
  return (
    <>
      {data.paper.halted.map((halt) => (
        <div key={halt.venue} role="alert" data-testid="halted-banner" className={danger}>
          {haltedText(halt.venue, halt.reason)}
        </div>
      ))}
      {resting > 0 ? (
        <div
          role="status"
          data-testid="resting-banner"
          className="rounded border border-warn/40 bg-warn/10 px-2 py-1 text-[12px] text-warn"
        >
          {restingAfterRestartText(resting)}
        </div>
      ) : null}
    </>
  );
}
