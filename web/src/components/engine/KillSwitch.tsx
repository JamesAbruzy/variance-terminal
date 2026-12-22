// The kill switch (Phase 4 §12.4, D-126): a button in the header on every page, a confirm dialog,
// and a banner on every page while it runs.
//
// What it does is decided by the engine (Part 5 §10.9): disarm at once, cancel every order on
// every venue and account, and keep confirming until nothing can still rest. It never closes a
// position. The browser only asks; a second click while it runs is refused here and is harmless
// at the engine (the kill is idempotent while it runs).
//
// An engine that never held the trading lease (a second engine on the same database) has no
// orders to cancel: its kill would reach nothing while the engine that holds the lease keeps
// trading. Then the dialog says so and its confirm button is disabled; the header button stays
// enabled so the dialog can explain. While that is unknown, everything stays enabled: a kill
// switch fails toward being available.

import { OctagonX } from "lucide-react";
import { useState } from "react";
import { useEngineControl, useKillSwitch } from "../../api/queries";
import { controlKillReach, killPendingLines, type KillReach } from "../../lib/engineUi";
import { useEngineView } from "../../lib/useEngineView";
import { useNow } from "../../lib/useNow";
import { Button } from "../ui/Button";
import { Modal } from "../ui/Modal";
import { RefusalText } from "./RefusalText";

export const KILL_TITLE =
  "Kill switch: cancel every open order on every venue and account, then disarm the engine. Positions are not closed.";
export const KILL_RUNNING_TITLE =
  "The kill switch is running: it keeps cancelling until nothing can still rest at any venue.";
export const KILL_TEXT =
  "Cancels every open order on every venue and account, then disarms the engine. Positions are NOT closed: close them yourself if you need to.";
/** The dialog's text and the button's title on an engine that never held the trading lease. */
export const KILL_NO_LEASE_TEXT =
  "This engine does not hold the trading lease: it has no orders to cancel. The engine that holds the lease keeps trading; use its kill switch, or stop it.";

/**
 * "Kill switch?": the confirm step, so a stray click never cancels everything. `viewReach` is the
 * header's reading (heartbeat or status poll); when it is unsure, the engine's control state
 * (polled while this dialog is open) decides.
 */
function KillDialog({ onClose, viewReach }: { onClose: () => void; viewReach: KillReach }) {
  const kill = useKillSwitch();
  // Only needed (and so only polled) when the header's reading does not already say it reaches.
  const control = useEngineControl(viewReach !== "reaches");
  const controlData = control.isError ? null : (control.data ?? null);
  const reach = viewReach !== "unknown" ? viewReach : controlKillReach(controlData);
  const noLease = reach === "no_lease";
  // The engine's own sentence about the lease, when it has one (e.g. which engine holds it).
  const leaseMessage = noLease ? (controlData?.lease.message ?? null) : null;
  return (
    <Modal title="Kill switch?" onClose={onClose} widthClass="max-w-md">
      {noLease ? (
        <div role="alert" data-testid="kill-no-lease" className="text-[12px] text-danger">
          <p className="m-0">{KILL_NO_LEASE_TEXT}</p>
          {leaseMessage && leaseMessage !== KILL_NO_LEASE_TEXT ? (
            <p className="m-0 mt-1 text-muted">{leaseMessage}</p>
          ) : null}
        </div>
      ) : (
        <p className="m-0 text-[12px]">{KILL_TEXT}</p>
      )}
      <RefusalText error={kill.error} className="mt-2" />
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={onClose}>Keep running</Button>
        <Button
          variant="danger"
          disabled={kill.isPending || noLease}
          title={noLease ? KILL_NO_LEASE_TEXT : undefined}
          onClick={() => kill.mutate(undefined, { onSuccess: onClose })}
        >
          {kill.isPending ? "Killing…" : "Kill: cancel everything"}
        </Button>
      </div>
    </Modal>
  );
}

/**
 * The header's kill switch. Danger outline, always visible: below `lg` it shows only its icon
 * (its accessible name and title stay), and it never collapses further (D-029, D-126).
 */
export function KillSwitchButton() {
  const now = useNow(1000);
  const view = useEngineView(now);
  const [open, setOpen] = useState(false);
  const running = view.killState === "running";
  const title = running
    ? KILL_RUNNING_TITLE
    : view.killReach === "no_lease"
      ? KILL_NO_LEASE_TEXT
      : KILL_TITLE;
  return (
    <>
      <button
        type="button"
        aria-label="Kill switch"
        title={title}
        // Disabled only while a kill runs; without the lease it stays enabled so the dialog can
        // say why there is nothing to kill here.
        disabled={running}
        onClick={() => setOpen(true)}
        className="inline-flex h-6 shrink-0 items-center gap-1 rounded border border-danger bg-bg px-1.5 text-[12px] font-medium whitespace-nowrap text-danger hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-60"
      >
        <OctagonX size={14} aria-hidden="true" />
        <span className="max-lg:hidden">{running ? "Killing…" : "Kill switch"}</span>
      </button>
      {open ? <KillDialog onClose={() => setOpen(false)} viewReach={view.killReach} /> : null}
    </>
  );
}

/**
 * "Kill switch: cancelling… Lighter main: 2 order(s) still in flight", one line per account that
 * is not done, on every page while the kill switch runs. Reads the engine's progress (polled every
 * 2 s only while it runs).
 */
export function KillBanner() {
  const now = useNow(1000);
  const view = useEngineView(now);
  const running = view.killState === "running";
  const control = useEngineControl(running);
  if (!running) return null;
  const lines = killPendingLines(control.data);
  return (
    <div
      role="alert"
      data-testid="kill-banner"
      className="border-b border-danger/40 bg-danger/10 px-3 py-1 text-[12px] font-medium text-danger"
    >
      {lines.length === 0 ? (
        <p className="m-0">Kill switch: cancelling…</p>
      ) : (
        lines.map((line) => (
          <p key={line} className="m-0">
            Kill switch: cancelling… {line}
          </p>
        ))
      )}
    </div>
  );
}
