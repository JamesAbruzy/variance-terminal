// The Grid Trading page's engine controls (Phase 4 §12.3), below the grid table like the
// reference: arm the grid engine, re-arm after a restart, the Discord webhook, park far exits.
//
// Safety: every button only asks the engine; the engine runs its own checks and answers with its
// new state. Arming needs the exact text "ARM" here AND at the engine. While the engine's state
// cannot be read, the controls are disabled (fail closed): nothing is offered on a guess.
// The Arm panel names every switched-on grid whose stop loss fired while the engine could not
// trade: typing ARM sells that grid's inventory at once. On an engine without the trading lease
// the settings panels are disabled too: a change stored there would not reach the engine that
// trades (Phase 4 review).

import { useId, useState, type ReactNode } from "react";
import {
  useArmEngine,
  useDisarmEngine,
  useEngineControl,
  useGrids,
  useRemoveDiscordWebhook,
  useSetDiscordWebhook,
  useTestDiscord,
  useUpdateEngineSettings,
} from "../../api/queries";
import type { ArmReportEntry, EngineControlStatus } from "../../api/types";
import {
  SETTINGS_NEED_LEASE,
  clockUtc,
  leaseMessage,
  leaseNotHeld,
  parkBpsError,
  rearmThisStartText,
} from "../../lib/engineUi";
import {
  armSellsText,
  liveGrid,
  pendingStopExit,
  type PendingStopExit,
} from "../../lib/gridRuntime";
import { useFeedGreen } from "../../lib/useEngineView";
import { venueName } from "../../lib/venues";
import { useEngineStore } from "../../store/engine";
import { Button } from "../ui/Button";
import { Modal } from "../ui/Modal";
import { SectionLabel } from "../ui/SectionLabel";
import { Toggle } from "../ui/Toggle";
import { RefusalText } from "./RefusalText";

export const ARM_TEXT =
  "A global switch, like auto-execute: necessary but not sufficient, since each grid also has its own ON switch. Every start comes back DISARMED: resting orders outlive the process, so a grid that resumed blindly would start managing a book that moved while it was down. Re-arm after a restart, below, arms it again only once the restart has checked that did not happen. Disarming cancels every order the grids have open; positions stay.";
export const ARM_TIP =
  "Arming lets switched-on grids place orders (paper only in this version); type ARM to confirm.";
export const ARM_LIVE_REFUSED =
  "Arming is refused while TRADING_MODE=live (live trading arrives in Phase 5).";
export const ARM_KILL_RUNNING =
  "The kill switch is still cancelling orders; arm again once it has finished.";
export const DISARM_TEXT = "Disarm the engine? Every open grid order is cancelled; positions stay.";
/** The grid list could not be read: the panel cannot rule out a stop exit waiting for the arm. */
export const ARM_SELLS_UNKNOWN =
  "The grid list cannot be read right now, so this panel cannot tell whether arming sells a grid's inventory (a stop loss that fired while the engine could not trade).";

export const REARM_TEXT =
  "If the engine was armed when the process stopped, arm it again once every switched-on grid has read its orders back and they match the account, but only if it was down under 30 min, the price moved less than 3%, no stop loss was hit, it was not stopped by the kill switch, and it is not restarting over and over. Otherwise it stays disarmed and says why.";
export const REARM_TIP =
  "Off by default: after a restart the engine stays DISARMED until you arm it.";

export const DISCORD_TIP =
  "Alerts for fills, stop-loss hits, disconnects, reconciliation mismatches and every disarm go to this Discord channel. The webhook stays on the server; only its last 4 characters are shown.";

export const PARK_TEXT =
  "A take-profit this many bps above the price gives up its order slot to a rung near the market, and rests again, at the same price or better, when the price comes back. Only ever given up while the order cap is full and a rung is waiting to bid. 0 keeps every exit on the book.";
export const PARK_TIP =
  "The engine's default for grids that leave PARK FAR EXITS empty; a grid's own value wins.";

const PANEL = "flex flex-col gap-1.5 rounded border border-border bg-bg p-2";
const INPUT =
  "num h-6 rounded border border-input-border bg-bg px-1.5 text-[12px] disabled:cursor-not-allowed disabled:opacity-50";

/** A panel's frame: its label with an ⓘ, then its content. */
function Panel({
  label,
  tip,
  testId,
  children,
}: {
  label: string;
  tip: string;
  testId: string;
  children: ReactNode;
}) {
  return (
    <section aria-label={label} data-testid={testId} className={PANEL}>
      <SectionLabel tip={tip}>{label}</SectionLabel>
      {children}
    </section>
  );
}

/**
 * The engine's state for these panels: its data, or why there is none. A failed latest poll
 * counts as unknown (old values shown as current would mislead, as in useEngineView).
 */
function useControl(): { data: EngineControlStatus | null; problem: string | null } {
  const control = useEngineControl();
  if (control.isError) {
    return { data: null, problem: `Cannot read the engine's state: ${control.error.message}` };
  }
  if (!control.data) return { data: null, problem: "Reading the engine's state…" };
  return { data: control.data, problem: null };
}

function Problem({ text }: { text: string }) {
  return <p className="m-0 text-[12px] text-muted">{text}</p>;
}

/**
 * Under a setting while this engine does not hold the trading lease: the engine's own lease
 * sentence, and why the setting is disabled here.
 */
function LeaseNote({ data }: { data: EngineControlStatus }) {
  return (
    <p data-testid="settings-lease-note" className="m-0 text-[12px] text-danger">
      {leaseMessage(data)} {SETTINGS_NEED_LEASE}
    </p>
  );
}

// ---------------------------------------------------------------------------------------------
// Arm the grid engine
// ---------------------------------------------------------------------------------------------

/** What each switched-on grid did when the engine armed (the arm answer's `arm_report`). */
function ArmReport({ report }: { report: ArmReportEntry[] }) {
  if (report.length === 0) return null;
  return (
    <ul data-testid="arm-report" className="m-0 list-none p-0 text-[12px]">
      {report.map((entry) => (
        <li key={entry.grid_id} className={entry.started ? "text-ok" : "text-danger"}>
          {entry.started
            ? `Grid ${entry.grid_id}: started (${entry.mode ?? "running"}).`
            : `Grid ${entry.grid_id} did not start: ${entry.reasons.join("; ")}`}
          {entry.warnings.map((w) => (
            <span key={w} className="block text-warn">
              {w}
            </span>
          ))}
        </li>
      ))}
    </ul>
  );
}

/** "Disarm the engine?": every open grid order is cancelled; positions stay. */
function DisarmDialog({ onClose }: { onClose: () => void }) {
  const disarm = useDisarmEngine();
  return (
    <Modal title="Disarm the engine?" onClose={onClose} widthClass="max-w-md">
      <p className="m-0 text-[12px]">{DISARM_TEXT}</p>
      <RefusalText error={disarm.error} className="mt-2" />
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={onClose}>Keep it armed</Button>
        <Button
          variant="danger"
          disabled={disarm.isPending}
          onClick={() => disarm.mutate(undefined, { onSuccess: onClose })}
        >
          {disarm.isPending ? "Disarming…" : "Disarm"}
        </Button>
      </div>
    </Modal>
  );
}

/** The arm state in words: "Disarmed", "Armed since 12:00:05 UTC", "Arming…", "Killing…". */
function armWord(data: EngineControlStatus): string {
  if (data.kill.state === "running") return "Killing…";
  switch (data.arm_state) {
    case "armed":
      return `Armed since ${clockUtc(data.armed_since)}`;
    case "arming":
      return "Arming…";
    case "disarming":
      return data.disarm.cancelling > 0
        ? `Disarming… ${data.disarm.cancelling} orders still being cancelled`
        : "Disarming…";
    case "disarmed":
      return "Disarmed";
  }
}

/**
 * Why Arm is not available right now, or null: live mode, no trading lease, a running kill. The
 * engine refuses these too; saying so here keeps the operator from typing ARM for nothing.
 */
function armBlocker(data: EngineControlStatus): string | null {
  if (data.trading_mode === "live") return ARM_LIVE_REFUSED;
  if (!data.lease.held) {
    return (
      data.lease.message ??
      "This engine does not hold the trading lease: another engine is running on this database."
    );
  }
  if (data.kill.state === "running") return ARM_KILL_RUNNING;
  return null;
}

/**
 * The engine state an arm answer belongs to: the arm state (an `arming` in progress counts as
 * still disarmed), when it armed, and the kill switch. A refused arm's message is shown only while
 * this stays what it was when the refusal arrived.
 */
function armContext(data: EngineControlStatus): string {
  const arm = data.arm_state === "arming" ? "disarmed" : data.arm_state;
  return [arm, data.armed_since ?? "", data.kill.state, data.kill.started_at ?? ""].join("|");
}

/** The arm answer's report, with the arm it describes (`armed_since` of that answer). */
interface ShownReport {
  entries: ArmReportEntry[];
  armedSince: string | null;
}

/**
 * Does an arm report still describe the engine? Only while that same arm lasts: once the engine
 * is disarmed (a disarm, the kill switch) or armed again, it is history and is not shown.
 */
function reportApplies(report: ShownReport, data: EngineControlStatus): boolean {
  if (data.arm_state !== "armed") return false;
  return report.armedSince === null || report.armedSince === data.armed_since;
}

/**
 * The switched-on grids whose stop loss fired and whose sale waits for the arm, from the same
 * grid list and pushed figures the table shows (liveGrid), and whether the latest poll of that
 * list failed (then the panel cannot rule one out).
 */
function usePendingStopExits(): { exits: PendingStopExit[]; unreadable: boolean } {
  const grids = useGrids();
  const feedGreen = useFeedGreen();
  const pushed = useEngineStore((s) => s.gridsRuntime);
  const exits = (grids.data?.grids ?? []).flatMap((grid) => {
    const live = liveGrid(grid, pushed?.byId[grid.id], feedGreen, {
      restReceivedAt: grids.dataUpdatedAt,
      pushReceivedAt: pushed?.receivedAt ?? null,
    });
    const exit = pendingStopExit(grid, live);
    return exit ? [exit] : [];
  });
  return { exits, unreadable: grids.isError };
}

/** "Arming sells grid 3's inventory at once (...)": one line per pending stop exit. */
function ArmSells({
  id,
  exits,
  unreadable,
}: {
  id: string;
  exits: PendingStopExit[];
  unreadable: boolean;
}) {
  return (
    <div id={id} data-testid="arm-sells" className="text-[12px] font-medium text-danger">
      {exits.length > 0 ? (
        <ul className="m-0 list-none p-0">
          {exits.map((exit) => (
            <li key={exit.gridId}>{armSellsText(exit, venueName(exit.venue))}</li>
          ))}
        </ul>
      ) : null}
      {unreadable ? <p className="m-0">{ARM_SELLS_UNKNOWN}</p> : null}
    </div>
  );
}

export function ArmPanel() {
  const { data, problem } = useControl();
  const arm = useArmEngine();
  const { exits, unreadable } = usePendingStopExits();
  const [text, setText] = useState("");
  const [report, setReport] = useState<ShownReport | null>(null);
  // The last refused arm, and the engine state it was refused in (null until the first render
  // after it arrived, which records it).
  const [refusal, setRefusal] = useState<{ error: unknown; context: string | null } | null>(null);
  const [confirmDisarm, setConfirmDisarm] = useState(false);
  const blockerId = useId();
  const sellsId = useId();

  // A refusal belongs to the state it was answered in: once the engine has moved on (armed by
  // re-arm, disarmed, a kill started or finished), it is cleared for good. Adjusting state while
  // rendering (React's pattern for "reset when something changes") converges at once: a cleared
  // refusal stays cleared.
  const context = data ? armContext(data) : null;
  if (refusal !== null && context !== null) {
    if (refusal.context === null) setRefusal({ ...refusal, context });
    else if (refusal.context !== context) setRefusal(null);
  }

  if (!data) {
    return (
      <Panel label="Arm the grid engine" tip={ARM_TIP} testId="arm-panel">
        <p className="m-0 text-[12px] text-muted">{ARM_TEXT}</p>
        <Problem text={problem ?? ""} />
      </Panel>
    );
  }

  const armed = data.arm_state === "armed";
  const showArm = data.arm_state === "disarmed" || data.arm_state === "arming";
  const blocker = armBlocker(data);
  const canArm = showArm && blocker === null && text === "ARM" && !arm.isPending;
  // Shown before the operator types ARM, and read out with the ARM input.
  const showSells = showArm && (exits.length > 0 || unreadable);
  const describedBy =
    [blocker ? blockerId : null, showSells ? sellsId : null].filter(Boolean).join(" ") || undefined;

  const onArm = () => {
    if (!canArm) return;
    setReport(null);
    setRefusal(null);
    arm.mutate(text, {
      onSuccess: (status) => {
        setText("");
        setReport({ entries: status.arm_report ?? [], armedSince: status.armed_since });
      },
      onError: (error) => setRefusal({ error, context: null }),
    });
  };

  return (
    <Panel label="Arm the grid engine" tip={ARM_TIP} testId="arm-panel">
      <p className="m-0 text-[12px] text-muted">{ARM_TEXT}</p>
      <div className="flex flex-wrap items-center gap-2">
        {/* Read-only: it shows the state; arming and disarming use the controls next to it. */}
        <Toggle checked={armed} disabled label="Engine armed" />
        <span
          data-testid="arm-state"
          className={`text-[12px] font-semibold ${armed ? "text-warn" : ""}`}
        >
          {armWord(data)}
        </span>
        {showArm ? (
          <>
            <input
              type="text"
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") onArm();
              }}
              placeholder="type ARM"
              aria-label="Type ARM to arm the engine"
              aria-describedby={describedBy}
              autoComplete="off"
              spellCheck={false}
              disabled={blocker !== null || arm.isPending}
              className={`${INPUT} min-w-[12rem] flex-1`}
            />
            <Button variant="primary" disabled={!canArm} onClick={onArm}>
              {arm.isPending ? "Arming…" : "Arm"}
            </Button>
          </>
        ) : null}
        {armed ? <Button onClick={() => setConfirmDisarm(true)}>Disarm</Button> : null}
      </div>
      {showArm && blocker ? (
        <p id={blockerId} className="m-0 text-[12px] text-muted">
          {blocker}
        </p>
      ) : null}
      {showSells ? <ArmSells id={sellsId} exits={exits} unreadable={unreadable} /> : null}
      {data.arm_state === "disarmed" && data.disarm_reason ? (
        <p className="m-0 text-[11px] text-muted">Last disarm: {data.disarm_reason}</p>
      ) : null}
      <RefusalText error={refusal?.error} />
      {report && reportApplies(report, data) ? <ArmReport report={report.entries} /> : null}
      {confirmDisarm ? <DisarmDialog onClose={() => setConfirmDisarm(false)} /> : null}
    </Panel>
  );
}

// ---------------------------------------------------------------------------------------------
// Re-arm after a restart
// ---------------------------------------------------------------------------------------------

export function RearmPanel() {
  const { data, problem } = useControl();
  const settings = useUpdateEngineSettings();
  const enabled = data?.auto_rearm.enabled ?? false;
  const thisStart = data?.auto_rearm.this_start ?? null;
  // Without the trading lease the setting would not reach the engine that trades.
  const locked = data !== null && leaseNotHeld(data);
  return (
    <Panel label="Re-arm after a restart" tip={REARM_TIP} testId="rearm-panel">
      <div className="flex items-start gap-2">
        <span className="pt-0.5">
          <Toggle
            checked={enabled}
            disabled={!data || locked || settings.isPending}
            label="Re-arm after a restart"
            onChange={(next) => settings.mutate({ auto_rearm: next })}
          />
        </span>
        <div className="flex min-w-0 flex-col gap-0.5">
          <p className="m-0 text-[12px] text-muted">{REARM_TEXT}</p>
          {data ? (
            <p data-testid="rearm-this-start" className="m-0 text-[12px] font-medium">
              {rearmThisStartText(thisStart)}
            </p>
          ) : (
            <Problem text={problem ?? ""} />
          )}
          {data && locked ? <LeaseNote data={data} /> : null}
          {thisStart && thisStart.checks.length > 0 ? (
            <details className="text-[12px]">
              <summary className="cursor-pointer text-muted">The restart checks</summary>
              <ul className="m-0 list-none py-0.5 pl-3">
                {thisStart.checks.map((check) => (
                  <li key={check.name} className={check.ok ? "text-ok" : "text-danger"}>
                    <span aria-hidden="true">{check.ok ? "✓ " : "✗ "}</span>
                    <span className="sr-only">{check.ok ? "passed: " : "failed: "}</span>
                    <span className="num">{check.name}</span>
                    {check.detail ? `: ${check.detail}` : ""}
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
          <RefusalText error={settings.error} />
        </div>
      </div>
    </Panel>
  );
}

// ---------------------------------------------------------------------------------------------
// Discord webhook
// ---------------------------------------------------------------------------------------------

export function DiscordPanel() {
  const { data, problem } = useControl();
  const save = useSetDiscordWebhook();
  const remove = useRemoveDiscordWebhook();
  const test = useTestDiscord();
  // What the operator is typing. Never filled from the engine: the stored URL never reaches the
  // browser (D-122), and a typed one is cleared as soon as it is saved.
  const [url, setUrl] = useState("");
  const discord = data?.discord;
  const busy = save.isPending || remove.isPending || test.isPending;
  // Without the trading lease a webhook saved here would not reach the engine that trades.
  const locked = data !== null && leaseNotHeld(data);
  const placeholder = discord?.configured
    ? `Discord webhook set (${discord.hint ?? "…"}) — paste a new one to replace`
    : "Paste a Discord webhook URL";
  // The newest test result: this tab's own test, else the engine's record of the last one.
  const lastTest = test.data ?? discord?.last_test ?? null;

  const onSave = () => {
    const value = url.trim();
    if (value === "" || busy || locked) return;
    // A new webhook makes the previous test result meaningless: it is cleared.
    remove.reset();
    test.reset();
    save.mutate(value, { onSuccess: () => setUrl("") });
  };

  const onRemove = () => {
    if (locked) return;
    save.reset();
    test.reset();
    remove.mutate();
  };

  return (
    <Panel label="Discord webhook" tip={DISCORD_TIP} testId="discord-panel">
      <div className="flex flex-wrap items-center gap-2">
        <input
          type="text"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") onSave();
          }}
          placeholder={placeholder}
          aria-label="Discord webhook URL"
          autoComplete="off"
          spellCheck={false}
          disabled={!data || locked || busy}
          className={`${INPUT} min-w-[16rem] flex-1`}
        />
        <Button disabled={!data || locked || busy || url.trim() === ""} onClick={onSave}>
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        <Button
          disabled={!discord?.configured || locked || busy}
          onClick={() => test.mutate()}
          title={discord?.configured ? "Send a test message" : "Save a webhook first"}
        >
          {test.isPending ? "Testing…" : "Test"}
        </Button>
        {discord?.source === "settings" ? (
          <Button variant="ghost" disabled={locked || busy} onClick={onRemove}>
            Remove
          </Button>
        ) : null}
      </div>
      {!data ? <Problem text={problem ?? ""} /> : null}
      {data && locked ? <LeaseNote data={data} /> : null}
      {discord ? (
        <p data-testid="discord-status" className="m-0 text-[12px] text-muted">
          {discord.configured
            ? `Webhook set (${discord.hint ?? "…"}), from ${discord.source === "env" ? "the server's DISCORD_WEBHOOK_URL" : "this page"}.`
            : "No webhook: alerts go to the event log only."}
          {discord.failing ? (
            <span className="font-semibold text-danger">
              {" "}
              failing: Discord refused the webhook; paste a new one.
            </span>
          ) : null}
        </p>
      ) : null}
      {lastTest ? (
        <p
          data-testid="discord-test"
          role="status"
          className={`m-0 text-[12px] ${lastTest.ok ? "text-ok" : "text-danger"}`}
        >
          {lastTest.message}
        </p>
      ) : null}
      {save.isSuccess && url === "" && discord?.configured ? (
        <p className="m-0 text-[12px] text-ok">Saved. Press Test to check it.</p>
      ) : null}
      <RefusalText error={save.error ?? remove.error ?? test.error} />
    </Panel>
  );
}

// ---------------------------------------------------------------------------------------------
// Park far exits
// ---------------------------------------------------------------------------------------------

export function ParkFarExitsPanel() {
  const { data, problem } = useControl();
  const settings = useUpdateEngineSettings();
  // null = show the engine's value; text = what the operator typed since.
  const [text, setText] = useState<string | null>(null);
  const inputId = useId();
  const saved = data?.park_far_exits_bps ?? "";
  const value = text ?? saved;
  const invalid = text === null ? null : parkBpsError(text);
  // Without the trading lease the value would not reach the engine that trades.
  const locked = data !== null && leaseNotHeld(data);
  const canSave =
    data !== null &&
    !locked &&
    text !== null &&
    invalid === null &&
    text.trim() !== saved &&
    !settings.isPending;

  const onSave = () => {
    if (!canSave || text === null) return;
    settings.mutate({ park_far_exits_bps: text.trim() }, { onSuccess: () => setText(null) });
  };

  return (
    <Panel label="Park far exits" tip={PARK_TIP} testId="park-panel">
      <div className="flex flex-wrap items-start gap-2">
        <p className="m-0 min-w-0 flex-1 text-[12px] text-muted">{PARK_TEXT}</p>
        <span className="inline-flex items-center gap-1">
          <input
            id={inputId}
            type="text"
            inputMode="decimal"
            value={value}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") onSave();
            }}
            aria-label="Park far exits (bps)"
            aria-invalid={invalid ? true : undefined}
            aria-describedby={invalid ? `${inputId}-error` : undefined}
            autoComplete="off"
            disabled={!data || locked || settings.isPending}
            className={`${INPUT} w-20 text-right aria-invalid:border-danger`}
          />
          <span className="text-[11px] text-muted">bps</span>
          <Button disabled={!canSave} onClick={onSave}>
            {settings.isPending ? "Saving…" : "Save"}
          </Button>
        </span>
      </div>
      {invalid ? (
        <p id={`${inputId}-error`} className="m-0 text-[12px] text-danger">
          {invalid}
        </p>
      ) : null}
      {!data ? <Problem text={problem ?? ""} /> : null}
      {data && locked ? <LeaseNote data={data} /> : null}
      <RefusalText error={settings.error} />
    </Panel>
  );
}
