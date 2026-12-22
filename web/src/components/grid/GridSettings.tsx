// The grid editor's right column: the Advisor, THE GRID, the Advanced row and the advanced
// sections LADDER, CAPITAL, SIGNALS, ADAPTATION and RISK (Phase 3 §11.4, §11.6).
//
// Every control edits the draft through `update`; nothing here talks to the engine. Signals and
// adaptation are saved with the grid but only act from Phase 9 (each section says so).

import { useId, useState } from "react";
import type { GridConfig, MarketListing, PreviewResult, Timeframe } from "../../api/types";
import {
  GRID_LIMITS,
  convertGridType,
  defaultIndicator,
  switchSpacing,
  type Agreement,
  type CapitalShape,
  type DynamicMode,
  type GridDynamic,
  type GridType,
  type IndicatorKind,
  type SignalIndicator,
  type WhenNotBullish,
} from "../../lib/grid";
import { GRID_TIPS } from "../../lib/gridTips";
import {
  adaptationReadout,
  indicatorChips,
  intFromText,
  placementReadout,
  weightingReadout,
} from "../../lib/gridUi";
import type { EditorSectionId, SectionOpen } from "../../lib/gridEditorPrefs";
import { TIMEFRAMES } from "../../lib/timeframes";
import { Button } from "../ui/Button";
import { InfoTip } from "../ui/InfoTip";
import { EditorSection } from "./EditorSection";
import {
  CheckboxField,
  DecimalField,
  IntField,
  SelectField,
  SliderField,
  type SelectOption,
} from "./fields";

/** The first message validateDraft gave for a field path, or null. */
export type FieldErrorOf = (path: string) => string | null;

export interface SettingsProps {
  draft: GridConfig;
  update: (next: GridConfig) => void;
  errorOf: FieldErrorOf;
  /** The preview on screen (possibly the last valid one, while the draft has errors). */
  preview: PreviewResult | null;
  meta: MarketListing;
}

const PHASE_9_NOTE = "Saved now; takes effect in Phase 9.";
const LABEL = "text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted uppercase";

const GRID_TYPE_OPTIONS: SelectOption<GridType>[] = [
  { value: "static", label: "Static" },
  { value: "dynamic", label: "Dynamic" },
  { value: "bin", label: "Bin" },
];
const DYNAMIC_MODE_OPTIONS: SelectOption<DynamicMode>[] = [
  { value: "trailing", label: "Trailing" },
  { value: "rebalance_on_exit", label: "Rebalance on exit" },
  { value: "schedule", label: "Schedule" },
];
const SHAPE_OPTIONS: SelectOption<CapitalShape>[] = [
  { value: "spot", label: "Spot" },
  { value: "curve", label: "Curve" },
  { value: "bid_ask", label: "Bid Ask" },
];
const WHEN_OPTIONS: SelectOption<WhenNotBullish>[] = [
  { value: "pause_buys", label: "Pause buys while bearish" },
  { value: "ignore", label: "Ignore" },
];
const AGREEMENT_OPTIONS: SelectOption<Agreement>[] = [
  { value: "any", label: "Any" },
  { value: "majority", label: "Majority" },
  { value: "all", label: "All" },
];
const TIMEFRAME_OPTIONS: SelectOption<Timeframe>[] = TIMEFRAMES.map((tf) => ({
  value: tf,
  label: tf,
}));
const INDICATOR_KIND_OPTIONS: SelectOption<IndicatorKind>[] = [
  { value: "ema", label: "EMA" },
  { value: "rsi", label: "RSI" },
  { value: "atr", label: "ATR" },
  { value: "regime", label: "Trend regime" },
];

// ---------------------------------------------------------------------------------------------
// Advisor (D-088: not in Phase 3)
// ---------------------------------------------------------------------------------------------

export function AdvisorSection() {
  const hintId = useId();
  return (
    <section
      aria-label="Advisor"
      className="flex items-center gap-1 rounded border border-border bg-bg px-2 py-1"
    >
      <h3 className="m-0 text-[11px] font-semibold tracking-[.06em] text-text uppercase">
        Advisor
      </h3>
      <InfoTip text={GRID_TIPS.advisor} label="About advisor" />
      {/* A disabled button shows no tooltip in some browsers: the title sits on a wrapper. */}
      <span className="ml-auto" title={GRID_TIPS.advisor}>
        <Button disabled aria-describedby={hintId}>
          Analyse market
        </Button>
        <span id={hintId} className="sr-only">
          {GRID_TIPS.advisor}
        </span>
      </span>
    </section>
  );
}

// ---------------------------------------------------------------------------------------------
// THE GRID
// ---------------------------------------------------------------------------------------------

function DynamicFields({ draft, update, errorOf }: SettingsProps) {
  const dyn = draft.dynamic;
  if (!dyn) return null;
  const set = <K extends keyof GridDynamic>(key: K, value: GridDynamic[K]) =>
    update({ ...draft, dynamic: { ...dyn, [key]: value } });
  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
      <SelectField
        label="Mode"
        tip={GRID_TIPS.dynamicMode}
        value={dyn.mode}
        options={DYNAMIC_MODE_OPTIONS}
        onChange={(mode) => set("mode", mode)}
      />
      {dyn.mode === "trailing" ? (
        <DecimalField
          label="Trailing trigger"
          tip={GRID_TIPS.trailingTrigger}
          unit="bps"
          value={dyn.trailing_trigger_bps}
          onChange={(v) => set("trailing_trigger_bps", v ?? "")}
          error={errorOf("dynamic.trailing_trigger_bps")}
        />
      ) : null}
      {dyn.mode === "rebalance_on_exit" ? (
        <IntField
          label="Exit grace"
          tip={GRID_TIPS.exitGrace}
          unit="s"
          value={dyn.exit_grace_seconds}
          onChange={(v) => set("exit_grace_seconds", v ?? 0)}
          error={errorOf("dynamic.exit_grace_seconds")}
        />
      ) : null}
      {dyn.mode === "schedule" ? (
        <>
          <IntField
            label="Schedule"
            tip={GRID_TIPS.schedule}
            unit="min"
            value={dyn.schedule_minutes}
            onChange={(v) => set("schedule_minutes", v ?? 0)}
            error={errorOf("dynamic.schedule_minutes")}
          />
          <DecimalField
            label="Min move"
            tip={GRID_TIPS.minMove}
            unit="bps"
            value={dyn.schedule_min_move_bps}
            onChange={(v) => set("schedule_min_move_bps", v ?? "")}
            error={errorOf("dynamic.schedule_min_move_bps")}
          />
        </>
      ) : null}
      <IntField
        label="Cooldown"
        tip={GRID_TIPS.cooldown}
        unit="s"
        value={dyn.cooldown_seconds}
        onChange={(v) => set("cooldown_seconds", v ?? 0)}
        error={errorOf("dynamic.cooldown_seconds")}
      />
      <IntField
        label="Max rebalances / day"
        tip={GRID_TIPS.maxRebalances}
        value={dyn.max_rebalances_per_day}
        onChange={(v) => set("max_rebalances_per_day", v ?? 0)}
        error={errorOf("dynamic.max_rebalances_per_day")}
      />
    </div>
  );
}

export function TheGridSection(props: SettingsProps & { open: boolean; onToggle: () => void }) {
  const { draft, update, errorOf, preview, meta, open, onToggle } = props;
  // A refused grid-type change, remembered with the draft it was refused for: the note goes away
  // as soon as anything changes.
  const [refused, setRefused] = useState<{ to: GridType; draft: GridConfig } | null>(null);
  // With manual spacing or bins the rung count follows from the range: shown, not typed.
  const derived = draft.grid_type === "bin" || draft.ladder.spacing === "manual";
  const changeType = (to: GridType) => {
    const next = convertGridType(draft, to, meta);
    // The maths refuses a conversion it cannot make from the current values (a range still
    // being typed, say); say so instead of silently ignoring the choice.
    setRefused(next === draft && to !== draft.grid_type ? { to, draft } : null);
    update(next);
  };
  return (
    <EditorSection title="The grid" tip={GRID_TIPS.theGrid} open={open} onToggle={onToggle}>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <SelectField
          label="Grid type"
          tip={GRID_TIPS.gridType}
          value={draft.grid_type}
          options={GRID_TYPE_OPTIONS}
          onChange={changeType}
        />
        <IntField
          label="Rungs"
          tip={GRID_TIPS.rungsInput}
          value={derived ? (preview?.ladder.rungs ?? null) : draft.ladder.rungs}
          readOnly={derived}
          nullable
          onChange={(rungs) => {
            if (!derived) update({ ...draft, ladder: { ...draft.ladder, rungs } });
          }}
          error={derived ? null : errorOf("ladder.rungs")}
        />
        <DecimalField
          label="Take profit"
          tip={GRID_TIPS.takeProfit}
          unit="bps"
          value={draft.take_profit_bps}
          onChange={(v) => update({ ...draft, take_profit_bps: v ?? "" })}
          error={errorOf("take_profit_bps")}
        />
        <DecimalField
          label="Total size"
          tip={GRID_TIPS.totalSize}
          unit="USD"
          value={draft.total_usd}
          onChange={(v) => update({ ...draft, total_usd: v ?? "" })}
          error={errorOf("total_usd")}
        />
      </div>
      {refused && refused.draft === draft ? (
        <p role="alert" className="m-0 text-[11px] text-danger">
          Cannot switch to {refused.to} from these values: fix the range and the ladder first.
        </p>
      ) : null}
      {draft.grid_type === "dynamic" ? <DynamicFields {...props} /> : null}
      {draft.grid_type === "dynamic" ? (
        <p className="m-0 text-[11px] text-muted">
          The preview shows the saved range. Once the grid runs, the engine moves the range by
          itself as set here; the grid list counts the moves (↻).
        </p>
      ) : null}
    </EditorSection>
  );
}

// ---------------------------------------------------------------------------------------------
// The Advanced row
// ---------------------------------------------------------------------------------------------

export function AdvancedRow({
  open,
  onToggle,
  setCount,
}: {
  open: boolean;
  onToggle: () => void;
  setCount: number;
}) {
  return (
    <div className="flex items-center gap-1.5 rounded border border-border bg-bg px-2 py-1 text-[12px]">
      <button
        type="button"
        aria-expanded={open}
        onClick={onToggle}
        className="inline-flex items-center gap-1 font-semibold"
      >
        <span aria-hidden="true" className="text-muted">
          {open ? "▾" : "▸"}
        </span>
        Advanced
      </button>
      <InfoTip text={GRID_TIPS.advanced} label="About advanced" />
      <span className="truncate text-[11px] text-muted">
        rung placement · capital shape · signals · adaptation · risk
      </span>
      <span data-testid="advanced-set" className="num ml-auto text-[11px] whitespace-nowrap">
        {setCount} set
      </span>
    </div>
  );
}

// ---------------------------------------------------------------------------------------------
// LADDER
// ---------------------------------------------------------------------------------------------

export function LadderSection(props: SettingsProps & { open: boolean; onToggle: () => void }) {
  const { draft, update, errorOf, preview, meta, open, onToggle } = props;
  const { ladder } = draft;
  const isBin = draft.grid_type === "bin";
  const manual = ladder.spacing === "manual";
  const gap = preview?.ladder.gap_bps ?? null;
  return (
    <EditorSection title="Ladder" tip={GRID_TIPS.ladder} open={open} onToggle={onToggle}>
      {manual ? (
        <div className="flex items-end gap-2">
          <DecimalField
            className="w-40"
            label="Rung spacing"
            tip={GRID_TIPS.rungSpacing}
            unit="bps"
            value={ladder.spacing_bps}
            onChange={(v) => update({ ...draft, ladder: { ...ladder, spacing_bps: v } })}
            error={errorOf("ladder.spacing_bps")}
          />
          <Button
            aria-label="Auto spacing: set the rung count instead"
            onClick={() => update(switchSpacing(draft, "auto", meta))}
          >
            auto
          </Button>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-1">
          <span className={LABEL}>Rung spacing</span>
          <InfoTip text={GRID_TIPS.rungSpacing} label="About rung spacing" />
          <span data-testid="rung-spacing" className="num ml-1 text-[12px]">
            {isBin ? `bins · ${draft.bins?.bin_step_bps ?? "—"} bps` : `auto · ${gap ?? "—"} bps`}
          </span>
          {isBin ? null : (
            <Button
              aria-label="Set the rung spacing in bps"
              onClick={() => update(switchSpacing(draft, "manual", meta))}
            >
              set
            </Button>
          )}
        </div>
      )}
      <SliderField
        label="Rung placement"
        tip={GRID_TIPS.rungPlacement}
        value={ladder.placement}
        min={GRID_LIMITS.placement.min}
        max={GRID_LIMITS.placement.max}
        readout={placementReadout(ladder.placement)}
        ends={["packed low", "even", "packed high"]}
        disabled={manual || isBin}
        note={
          isBin
            ? "Bins sit at fixed prices, so placement does not apply."
            : manual
              ? "With a set spacing every gap is the same, so placement does not apply."
              : undefined
        }
        onChange={(placement) => update({ ...draft, ladder: { ...ladder, placement } })}
      />
    </EditorSection>
  );
}

// ---------------------------------------------------------------------------------------------
// CAPITAL
// ---------------------------------------------------------------------------------------------

export function CapitalSection(props: SettingsProps & { open: boolean; onToggle: () => void }) {
  const { draft, update, open, onToggle } = props;
  const { capital } = draft;
  return (
    <EditorSection title="Capital" tip={GRID_TIPS.capital} open={open} onToggle={onToggle}>
      <SelectField
        className="w-40"
        label="Shape"
        tip={GRID_TIPS.shape}
        value={capital.shape}
        options={SHAPE_OPTIONS}
        onChange={(shape) => update({ ...draft, capital: { ...capital, shape } })}
      />
      <SliderField
        label="Capital weighting"
        tip={GRID_TIPS.capitalWeighting}
        value={capital.weighting}
        min={GRID_LIMITS.weighting.min}
        max={GRID_LIMITS.weighting.max}
        readout={weightingReadout(capital.weighting)}
        ends={["toward the bottom", "even", "toward the top"]}
        onChange={(weighting) => update({ ...draft, capital: { ...capital, weighting } })}
      />
      <SliderField
        label="Concentration"
        tip={GRID_TIPS.concentration}
        value={capital.concentration}
        min={GRID_LIMITS.concentration.min}
        max={GRID_LIMITS.concentration.max}
        readout={`${capital.concentration}%`}
        ends={["wide", "focused", "tight"]}
        disabled={capital.shape === "spot"}
        note={capital.shape === "spot" ? "Spot gives every rung the same capital." : undefined}
        onChange={(concentration) => update({ ...draft, capital: { ...capital, concentration } })}
      />
    </EditorSection>
  );
}

// ---------------------------------------------------------------------------------------------
// SIGNALS
// ---------------------------------------------------------------------------------------------

/** The numeric fields of one indicator, by kind: [key, visible label]. */
const INDICATOR_FIELDS: Record<IndicatorKind, [string, string][]> = {
  ema: [
    ["fast", "fast"],
    ["slow", "slow"],
  ],
  rsi: [
    ["period", "period"],
    ["bullish_above", "bullish above"],
  ],
  atr: [["period", "period"]],
  regime: [["lookback", "lookback"]],
};

const SMALL_INPUT =
  "num h-6 rounded border border-input-border bg-bg px-1 text-[12px] text-text aria-invalid:border-danger";

function IndicatorRow({
  indicator,
  index,
  defaultTimeframe,
  onChange,
  onRemove,
}: {
  indicator: SignalIndicator;
  index: number;
  defaultTimeframe: Timeframe;
  onChange: (next: SignalIndicator) => void;
  onRemove: () => void;
}) {
  const n = index + 1;
  const values = indicator as unknown as Record<string, number>;
  return (
    <li
      data-testid="indicator"
      className="flex flex-wrap items-center gap-1.5 rounded border border-border px-1.5 py-1"
    >
      <select
        aria-label={`Indicator ${n} kind`}
        value={indicator.kind}
        onChange={(e) => {
          // A new kind starts from its own defaults, keeping the chosen timeframe.
          const kind = e.target.value as IndicatorKind;
          onChange({ ...defaultIndicator(kind), timeframe: indicator.timeframe });
        }}
        className="h-6 rounded border border-input-border bg-bg px-1 text-[12px]"
      >
        {INDICATOR_KIND_OPTIONS.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
      <select
        aria-label={`Indicator ${n} timeframe`}
        value={indicator.timeframe ?? ""}
        onChange={(e) =>
          onChange({
            ...indicator,
            timeframe: e.target.value === "" ? null : (e.target.value as Timeframe),
          })
        }
        className="h-6 rounded border border-input-border bg-bg px-1 text-[12px]"
      >
        <option value="">default ({defaultTimeframe})</option>
        {TIMEFRAMES.map((tf) => (
          <option key={tf} value={tf}>
            {tf}
          </option>
        ))}
      </select>
      {INDICATOR_FIELDS[indicator.kind].map(([key, label]) => (
        <label key={key} className="inline-flex items-center gap-1 text-[11px] text-muted">
          {label}
          <input
            type="text"
            inputMode="numeric"
            aria-label={`Indicator ${n} ${label}`}
            value={String(values[key] ?? "")}
            onChange={(e) =>
              onChange({
                ...indicator,
                [key]: intFromText(e.target.value, false),
              } as SignalIndicator)
            }
            className={`${SMALL_INPUT} w-12`}
          />
        </label>
      ))}
      <Button
        variant="ghost"
        className="ml-auto"
        aria-label={`Remove indicator ${n}`}
        onClick={onRemove}
      >
        Remove
      </Button>
    </li>
  );
}

export function SignalsSection(props: SettingsProps & { open: boolean; onToggle: () => void }) {
  const { draft, update, errorOf, open, onToggle } = props;
  const { signals } = draft;
  const set = (patch: Partial<GridConfig["signals"]>) =>
    update({ ...draft, signals: { ...signals, ...patch } });
  const setIndicators = (indicators: SignalIndicator[]) => set({ indicators });
  const chips = indicatorChips(signals.indicators);
  const full = signals.indicators.length >= GRID_LIMITS.indicators.max;
  const listError = errorOf("signals.indicators");
  return (
    <EditorSection
      title="Signals — trend & momentum"
      tip={GRID_TIPS.signals}
      open={open}
      onToggle={onToggle}
    >
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <SelectField
          label="When the panel is not bullish"
          tip={GRID_TIPS.whenNotBullish}
          value={signals.when_not_bullish}
          options={WHEN_OPTIONS}
          onChange={(when_not_bullish) => set({ when_not_bullish })}
        />
        <SelectField
          label="Default timeframe"
          tip={GRID_TIPS.defaultTimeframe}
          value={signals.timeframe}
          options={TIMEFRAME_OPTIONS}
          onChange={(timeframe) => set({ timeframe })}
        />
        <SelectField
          label="Agreement needed"
          tip={GRID_TIPS.agreement}
          value={signals.agreement}
          options={AGREEMENT_OPTIONS}
          onChange={(agreement) => set({ agreement })}
        />
        <CheckboxField
          label="Follow the regime"
          tip={GRID_TIPS.followRegime}
          checked={signals.follow_regime}
          onChange={(follow_regime) => set({ follow_regime })}
          hint="pick the panel automatically as the market changes"
        />
      </div>
      <div className="flex flex-wrap gap-1 text-[11px]">
        {[
          ["Trend", chips.trend],
          ["Momentum", chips.momentum],
          ["Volatility", chips.volatility],
        ].map(([name, value]) => (
          <span key={name} className="rounded border border-border bg-panel px-1.5 py-0.5">
            {name} · {value}
          </span>
        ))}
      </div>
      <div className="flex items-center gap-1">
        <span className={LABEL}>Indicators</span>
        <InfoTip text={GRID_TIPS.indicators} label="About indicators" />
      </div>
      {signals.indicators.length === 0 ? (
        <p className="m-0 text-center text-[11px] text-muted">
          No indicators: the grid buys every rung it reaches. Add one to gate entries.
        </p>
      ) : (
        <ul className="m-0 flex list-none flex-col gap-1 p-0">
          {signals.indicators.map((indicator, i) => (
            <IndicatorRow
              key={i}
              indicator={indicator}
              index={i}
              defaultTimeframe={signals.timeframe}
              onChange={(next) =>
                setIndicators(signals.indicators.map((old, j) => (j === i ? next : old)))
              }
              onRemove={() => setIndicators(signals.indicators.filter((_, j) => j !== i))}
            />
          ))}
        </ul>
      )}
      {listError ? <p className="m-0 text-[11px] text-danger">{listError}</p> : null}
      <div className="flex items-center gap-2">
        <Button
          disabled={full}
          title={full ? `At most ${GRID_LIMITS.indicators.max} indicators.` : undefined}
          onClick={() => setIndicators([...signals.indicators, defaultIndicator("ema")])}
        >
          + Add indicator
        </Button>
        <span className="text-[11px] text-muted">{PHASE_9_NOTE}</span>
      </div>
    </EditorSection>
  );
}

// ---------------------------------------------------------------------------------------------
// ADAPTATION
// ---------------------------------------------------------------------------------------------

const ADAPTATION_SLIDERS = [
  ["spacing_from_volatility", "Spacing from volatility", GRID_TIPS.spacingFromVolatility],
  ["spacing_from_regime", "Spacing from regime", GRID_TIPS.spacingFromRegime],
  ["capital_from_regime", "Capital from regime", GRID_TIPS.capitalFromRegime],
  ["weighting_from_momentum", "Weighting from momentum", GRID_TIPS.weightingFromMomentum],
  ["take_profit_from_regime", "Take-profit from regime", GRID_TIPS.takeProfitFromRegime],
] as const;

export function AdaptationSection(props: SettingsProps & { open: boolean; onToggle: () => void }) {
  const { draft, update, open, onToggle } = props;
  const a = draft.adaptation;
  return (
    <EditorSection
      title="Adaptation — volatility & regime"
      tip={GRID_TIPS.adaptation}
      open={open}
      onToggle={onToggle}
    >
      <CheckboxField
        label="Let the market reshape this grid"
        tip={GRID_TIPS.adaptationEnabled}
        checked={a.enabled}
        onChange={(enabled) => update({ ...draft, adaptation: { ...a, enabled } })}
      />
      {ADAPTATION_SLIDERS.map(([key, label, tip]) => (
        <SliderField
          key={key}
          label={label}
          tip={tip}
          value={a[key]}
          min={GRID_LIMITS.adaptation.min}
          max={GRID_LIMITS.adaptation.max}
          readout={adaptationReadout(a[key])}
          disabled={!a.enabled}
          onChange={(value) => update({ ...draft, adaptation: { ...a, [key]: value } })}
        />
      ))}
      <p className="m-0 text-[11px] text-muted">{PHASE_9_NOTE}</p>
    </EditorSection>
  );
}

// ---------------------------------------------------------------------------------------------
// RISK
// ---------------------------------------------------------------------------------------------

export function RiskSection(props: SettingsProps & { open: boolean; onToggle: () => void }) {
  const { draft, update, errorOf, open, onToggle } = props;
  const r = draft.risk;
  const set = (patch: Partial<GridConfig["risk"]>) =>
    update({ ...draft, risk: { ...r, ...patch } });
  return (
    <EditorSection title="Risk" tip={GRID_TIPS.risk} open={open} onToggle={onToggle}>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <DecimalField
          label="Stop loss"
          tip={GRID_TIPS.stopLoss}
          unit="bps"
          placeholder="none"
          nullable
          value={r.stop_loss_bps}
          onChange={(stop_loss_bps) => set({ stop_loss_bps })}
          error={errorOf("risk.stop_loss_bps")}
        />
        <DecimalField
          label="Max position"
          tip={GRID_TIPS.maxPosition}
          unit="USD"
          placeholder="none"
          nullable
          value={r.max_position_usd}
          onChange={(max_position_usd) => set({ max_position_usd })}
          error={errorOf("risk.max_position_usd")}
        />
        <IntField
          label="Max open orders"
          tip={GRID_TIPS.maxOpenOrders}
          placeholder="none"
          nullable
          value={r.max_open_orders}
          onChange={(max_open_orders) => set({ max_open_orders })}
          error={errorOf("risk.max_open_orders")}
        />
        <DecimalField
          label="Activation band"
          tip={GRID_TIPS.activationBand}
          unit="bps"
          placeholder="none"
          nullable
          value={r.activation_band_bps}
          onChange={(activation_band_bps) => set({ activation_band_bps })}
          error={errorOf("risk.activation_band_bps")}
        />
        <DecimalField
          label="Post-only cushion"
          tip={GRID_TIPS.postOnlyCushion}
          unit="bps"
          value={r.post_only_cushion_bps}
          onChange={(v) => set({ post_only_cushion_bps: v ?? "" })}
          error={errorOf("risk.post_only_cushion_bps")}
        />
        <DecimalField
          label="Park far exits"
          tip={GRID_TIPS.parkFarExits}
          unit="bps"
          placeholder="engine default"
          nullable
          value={r.park_far_exits_bps}
          onChange={(park_far_exits_bps) => set({ park_far_exits_bps })}
          error={errorOf("risk.park_far_exits_bps")}
        />
      </div>
    </EditorSection>
  );
}

/** The right column's sections in order, with their open / closed state. */
export function GridSettings({
  open,
  onToggle,
  setCount,
  ...props
}: SettingsProps & {
  open: SectionOpen;
  onToggle: (id: EditorSectionId) => void;
  setCount: number;
}) {
  const toggle = (id: EditorSectionId) => () => onToggle(id);
  return (
    <div className="flex flex-col gap-2">
      <AdvisorSection />
      <TheGridSection {...props} open={open.grid} onToggle={toggle("grid")} />
      <AdvancedRow open={open.advanced} onToggle={toggle("advanced")} setCount={setCount} />
      {open.advanced ? (
        <>
          <LadderSection {...props} open={open.ladder} onToggle={toggle("ladder")} />
          <CapitalSection {...props} open={open.capital} onToggle={toggle("capital")} />
          <SignalsSection {...props} open={open.signals} onToggle={toggle("signals")} />
          <AdaptationSection {...props} open={open.adaptation} onToggle={toggle("adaptation")} />
          <RiskSection {...props} open={open.risk} onToggle={toggle("risk")} />
        </>
      ) : null}
    </div>
  );
}
