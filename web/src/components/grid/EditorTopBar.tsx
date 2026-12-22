import { useId } from "react";
import type { GridConfig, MarketListing } from "../../api/types";
import { GRID_TIPS } from "../../lib/gridTips";
import { intFromText } from "../../lib/gridUi";
import { MAIN_ACCOUNT, venueName } from "../../lib/venues";
import { Button } from "../ui/Button";
import { InfoTip } from "../ui/InfoTip";
import { EngineCheckChip, type EngineCheckState } from "./PreviewPanels";

const LABEL = "text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted uppercase";

/** The market's maximum leverage as a whole number (floor), or 100 when it publishes none. */
function maxLeverageOf(meta: MarketListing): number {
  // An integer bound for the input only; the maths checks the real limit (leverage_too_high).
  const whole = meta.max_leverage?.split(".")[0];
  const n = whole && /^\d+$/.test(whole) ? parseInt(whole, 10) : NaN;
  return Number.isInteger(n) && n >= 1 ? Math.min(n, 100) : 100;
}

/**
 * The editor's top bar: Back, the title, the market, leverage (perps), the account, the
 * sub-account, the engine-check chip and Save grid (Phase 3 §11.4).
 */
export function EditorTopBar({
  draft,
  meta,
  isNew,
  onBack,
  onLeverage,
  leverageError,
  check,
  saveBlockers,
  saving,
  onSave,
}: {
  draft: GridConfig;
  meta: MarketListing;
  isNew: boolean;
  onBack: () => void;
  onLeverage: (leverage: number) => void;
  leverageError: string | null;
  check: EngineCheckState;
  /** Why Save is disabled; empty when it can save. */
  saveBlockers: string[];
  saving: boolean;
  onSave: () => void;
}) {
  const leverageId = useId();
  const saveHintId = useId();
  const perp = meta.market_type === "perp";
  // "NEW GRID — SOL" for a perp, "NEW GRID — LIT/USDC" for spot (upper case on screen only).
  const title = `${isNew ? "New grid" : "Edit grid"} — ${perp ? meta.base : meta.symbol}`;
  const blocked = saveBlockers.length > 0;
  return (
    <section
      aria-label="Grid editor"
      className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded border border-border bg-bg px-2 py-1.5"
    >
      <Button onClick={onBack}>← Back</Button>
      <h1 className="m-0 text-[12px] font-semibold tracking-[.06em] whitespace-nowrap uppercase">
        {title}
      </h1>
      <span className="text-[12px]">{venueName(meta.venue)}</span>
      <span className="text-[11px] font-semibold tracking-[.06em] text-muted">
        {perp ? "PERP" : "SPOT"}
      </span>

      {perp ? (
        <span className="inline-flex items-center gap-1">
          <label htmlFor={leverageId} className={LABEL}>
            Leverage
          </label>
          <InfoTip text={GRID_TIPS.leverage} label="About leverage" />
          <span className="relative">
            <input
              id={leverageId}
              type="text"
              inputMode="numeric"
              autoComplete="off"
              // The draft may hold the raw text of an unfinished number (see intFromText).
              value={String(draft.leverage)}
              aria-invalid={leverageError ? true : undefined}
              aria-describedby={leverageError ? `${leverageId}-error` : undefined}
              title={`1 to ${maxLeverageOf(meta)}`}
              onChange={(e) => onLeverage(intFromText(e.target.value, false) as number)}
              className="num h-6 w-14 rounded border border-input-border bg-bg pr-4 pl-1.5 text-[12px] aria-invalid:border-danger"
            />
            <span
              aria-hidden="true"
              className="pointer-events-none absolute top-1/2 right-1.5 -translate-y-1/2 text-[10px] text-muted"
            >
              x
            </span>
          </span>
          {leverageError ? (
            <span id={`${leverageId}-error`} className="text-[11px] text-danger">
              {leverageError}
            </span>
          ) : null}
        </span>
      ) : null}

      <span className="inline-flex items-center gap-1">
        <span className={LABEL}>Account</span>
        <InfoTip text={GRID_TIPS.account} label="About account" />
        <span className="num text-[12px] font-semibold">{draft.account || MAIN_ACCOUNT}</span>
      </span>
      <span className="inline-flex items-center gap-1">
        <span className={LABEL}>Sub-account id</span>
        <InfoTip text={GRID_TIPS.subAccount} label="About sub-account id" />
        <span className="num text-[12px] text-muted">—</span>
      </span>

      <span className="ml-auto inline-flex items-center gap-2">
        <EngineCheckChip check={check} />
        {/* A disabled button shows no tooltip in some browsers: the reasons sit on a wrapper's
            title, and screen readers get them as the button's description. */}
        <span title={blocked ? saveBlockers.join("\n") : GRID_TIPS.save}>
          <Button
            variant="primary"
            disabled={blocked}
            aria-describedby={blocked ? saveHintId : undefined}
            onClick={onSave}
          >
            {saving ? "Saving…" : "Save grid"}
          </Button>
          {blocked ? (
            <span id={saveHintId} className="sr-only">
              {saveBlockers.join(" ")}
            </span>
          ) : null}
        </span>
        <InfoTip text={GRID_TIPS.save} label="About save grid" />
      </span>
    </section>
  );
}
