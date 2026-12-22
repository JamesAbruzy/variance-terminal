import type { ReactNode } from "react";
import { useEngineControl } from "../api/queries";
import { engineStateWord, rateBudgetTip } from "../lib/engineUi";
import { DASH } from "../lib/format";
import { useEngineView } from "../lib/useEngineView";
import { useNow } from "../lib/useNow";
import { InfoTip } from "./ui/InfoTip";

interface Cell {
  label: string;
  tip: string;
  value: ReactNode;
}

const WORD_CLASS = { plain: "", warn: "text-warn", danger: "font-semibold text-danger" } as const;

export const ENGINE_TIP =
  "Global arm switch. The engine always starts DISARMED and places no order until you arm it; orders still resting from before a restart can fill meanwhile.";

/**
 * The seven-cell engine summary at the top of the Grid Trading page. The values come from the
 * heartbeat while the feed is green (every second), else from the status poll (useEngineView);
 * the RATE BUDGET ⓘ lists every order-budget window from GET /api/engine.
 */
export function EngineStatusStrip() {
  const now = useNow(1000);
  const view = useEngineView(now);
  const control = useEngineControl();
  const c = view.counters;
  const word = engineStateWord(view.armState, view.killState);

  const cells: Cell[] = [
    {
      label: "ENGINE",
      tip: ENGINE_TIP,
      value: word === null ? DASH : <span className={WORD_CLASS[word.tone]}>{word.text}</span>,
    },
    {
      label: "MODE",
      tip: "PAPER simulates fills; LIVE sends real orders. Set by TRADING_MODE on the server.",
      value:
        view.tradingMode === null ? (
          DASH
        ) : view.tradingMode === "live" ? (
          <span className="text-danger">LIVE</span>
        ) : (
          "PAPER"
        ),
    },
    {
      label: "GRIDS",
      tip: "Grids running / grids configured.",
      value: c ? `${c.grids_running}/${c.grids_total}` : DASH,
    },
    {
      label: "OPEN ORDERS",
      tip: "Orders currently resting on all venues.",
      value: c ? String(c.open_orders) : DASH,
    },
    {
      label: "RATE BUDGET",
      // A failed latest poll lists nothing rather than old numbers.
      tip: rateBudgetTip(control.isError ? undefined : control.data?.rate_budgets),
      value: c && c.rate_budget_remaining !== null ? String(c.rate_budget_remaining) : DASH,
    },
    {
      label: "PARKED EXITS",
      tip: "Take-profits temporarily withdrawn because the order cap is full; they re-rest when price returns.",
      value: c ? String(c.parked_exits) : DASH,
    },
    {
      label: "AUTO-RESUME",
      tip: "Whether the engine may re-arm itself after a restart (off by default).",
      value: c ? (c.auto_resume ? "ON" : "OFF") : DASH,
    },
  ];

  return (
    <section
      aria-label="Engine status"
      className="flex flex-wrap rounded border border-border bg-panel"
    >
      {cells.map((cell) => (
        <div
          key={cell.label}
          data-testid="status-cell"
          className="min-w-[96px] border-r border-border px-2 py-1 last:border-r-0"
        >
          <div className="flex items-center gap-1">
            <span className="text-[10px] font-semibold tracking-[.06em] text-muted uppercase">
              {cell.label}
            </span>
            {/* "About open orders" etc.: each ⓘ needs its own name (see InfoTip's label). */}
            <InfoTip text={cell.tip} label={`About ${cell.label.toLowerCase()}`} />
          </div>
          <div className="num text-[12px] font-medium">{cell.value}</div>
        </div>
      ))}
    </section>
  );
}
