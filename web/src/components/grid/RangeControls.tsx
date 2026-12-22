// Under the grid editor's chart: the current price, the range presets and either the MIN / MAX
// PRICE inputs (static and dynamic grids) or the bin controls (bin grids) (Phase 3 §11.4).
//
// Every price change goes through the grid maths' helpers (rangePreset, binsFromRange,
// shiftBins, …), which round to the market's price step; this file never computes a price.

import { useId, useState } from "react";
import type { GridConfig, MarketListing } from "../../api/types";
import {
  addEdgeBin,
  binsFromRange,
  rangePreset,
  removeEdgeBin,
  shiftBins,
  type GridBins,
} from "../../lib/grid";
import { GRID_TIPS } from "../../lib/gridTips";
import { displayPrice } from "../../lib/gridUi";
import { Button } from "../ui/Button";
import { InfoTip } from "../ui/InfoTip";
import { DecimalField, FieldShell, IntField } from "./fields";
import type { FieldErrorOf } from "./GridSettings";

const PRESETS = [2, 5, 10, 20] as const;
type Preset = (typeof PRESETS)[number];

/** The bins covering the ±pct preset range, or the bins unchanged when that cannot be read. */
function presetBins(ref: string, pct: Preset, meta: MarketListing, bins: GridBins): GridBins {
  try {
    const range = rangePreset(ref, pct, meta);
    return binsFromRange(range.min_price, range.max_price, bins);
  } catch {
    return bins;
  }
}

function BinControls({
  draft,
  update,
  meta,
  errorOf,
}: {
  draft: GridConfig;
  update: (next: GridConfig) => void;
  meta: MarketListing;
  errorOf: FieldErrorOf;
}) {
  const shiftId = useId();
  const [shiftText, setShiftText] = useState("1");
  const bins = draft.bins;
  if (!bins) return null;
  const setBins = (next: GridBins) => update({ ...draft, bins: next });
  // Whole bins only; anything else disables the shift buttons.
  const shiftBy = /^\d{1,6}$/.test(shiftText.trim()) ? Number(shiftText.trim()) : null;
  const binsError = errorOf("bins") ?? errorOf("bins.anchor_price");
  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap items-end gap-3">
        <IntField
          className="w-28"
          label="Bin step"
          tip={GRID_TIPS.binStep}
          unit="bps"
          value={bins.bin_step_bps}
          onChange={(v) => setBins({ ...bins, bin_step_bps: v ?? 0 })}
          error={errorOf("bins.bin_step_bps")}
        />
        <div className="flex flex-col gap-0.5">
          <div className="flex items-center gap-1">
            <span className="text-[10px] font-semibold tracking-[.06em] text-muted uppercase">
              Anchor
            </span>
            <InfoTip text={GRID_TIPS.anchor} label="About anchor" />
          </div>
          <span data-testid="bin-anchor" className="num h-6 text-[12px] leading-6">
            {displayPrice(bins.anchor_price, meta.tick_size)}
          </span>
        </div>
        <FieldShell id={shiftId} label="Shift" tip={GRID_TIPS.shift}>
          <div className="flex items-center gap-1">
            <input
              id={shiftId}
              type="text"
              inputMode="numeric"
              value={shiftText}
              onChange={(e) => setShiftText(e.target.value)}
              className="num h-6 w-12 rounded border border-input-border bg-bg px-1.5 text-[12px]"
            />
            <span className="text-[11px] text-muted">bins</span>
            <Button
              aria-label="Shift every bin up"
              disabled={shiftBy === null}
              onClick={() => shiftBy !== null && setBins(shiftBins(bins, shiftBy))}
            >
              ▲
            </Button>
            <Button
              aria-label="Shift every bin down"
              disabled={shiftBy === null}
              onClick={() => shiftBy !== null && setBins(shiftBins(bins, -shiftBy))}
            >
              ▼
            </Button>
          </div>
        </FieldShell>
        <div className="flex flex-col gap-0.5">
          <div className="flex items-center gap-1">
            <span className="text-[10px] font-semibold tracking-[.06em] text-muted uppercase">
              Edges
            </span>
            <InfoTip text={GRID_TIPS.addRemoveBin} label="About adding and removing bins" />
          </div>
          <div className="flex items-center gap-1 text-[11px] text-muted">
            top
            <Button
              aria-label="Add a bin at the top"
              onClick={() => setBins(addEdgeBin(bins, "top"))}
            >
              +
            </Button>
            <Button
              aria-label="Remove the top bin"
              onClick={() => setBins(removeEdgeBin(bins, "top"))}
            >
              −
            </Button>
            <span className="ml-1">bottom</span>
            <Button
              aria-label="Add a bin at the bottom"
              onClick={() => setBins(addEdgeBin(bins, "bottom"))}
            >
              +
            </Button>
            <Button
              aria-label="Remove the bottom bin"
              onClick={() => setBins(removeEdgeBin(bins, "bottom"))}
            >
              −
            </Button>
          </div>
        </div>
      </div>
      <span className="num text-[11px] text-muted">
        bins {bins.lo} … {bins.hi} ({bins.hi - bins.lo + 1} bins)
      </span>
      {binsError ? <p className="m-0 text-[11px] text-danger">{binsError}</p> : null}
    </div>
  );
}

export function RangeControls({
  draft,
  update,
  meta,
  refPrice,
  saved,
  errorOf,
}: {
  draft: GridConfig;
  update: (next: GridConfig) => void;
  meta: MarketListing;
  /** The reference price (canonical string), or null while there is none. */
  refPrice: string | null;
  /** The saved grid's config (Reset returns to it), or null for a new grid. */
  saved: GridConfig | null;
  errorOf: FieldErrorOf;
}) {
  const applyPreset = (pct: Preset) => {
    if (refPrice === null) return;
    if (draft.grid_type === "bin") {
      if (draft.bins) update({ ...draft, bins: presetBins(refPrice, pct, meta, draft.bins) });
      return;
    }
    try {
      update({ ...draft, range: rangePreset(refPrice, pct, meta) });
    } catch {
      // An unreadable reference price: leave the range as it is.
    }
  };
  // Reset: the saved grid's range or bins, or the ±5 % preset for a new grid.
  const reset = () => {
    if (draft.grid_type === "bin") {
      if (saved?.bins) update({ ...draft, bins: saved.bins });
      else applyPreset(5);
    } else if (saved?.range) {
      update({ ...draft, range: saved.range });
    } else {
      applyPreset(5);
    }
  };
  const noPrice = refPrice === null;

  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1 rounded-full border border-border bg-panel px-2 py-0.5 text-[11px] text-muted">
          Current price
          <span data-testid="current-price" className="num font-semibold text-text">
            {displayPrice(refPrice, meta.tick_size)}
          </span>
          <InfoTip text={GRID_TIPS.currentPrice} label="About the current price" />
        </span>
        <span className="inline-flex items-center gap-2 text-[11px] text-muted">
          <span className="inline-flex items-center gap-1">
            <span aria-hidden="true" className="inline-block h-2 w-2 bg-resting" />
            resting
          </span>
          <span className="inline-flex items-center gap-1">
            <span aria-hidden="true" className="inline-block h-2 w-2 bg-waiting" />
            waiting
          </span>
        </span>
        <span
          role="group"
          aria-label="Range presets"
          className="ml-auto inline-flex items-center gap-1"
        >
          {PRESETS.map((pct) => (
            <Button
              key={pct}
              disabled={noPrice}
              title={noPrice ? "Waiting for a current price." : undefined}
              onClick={() => applyPreset(pct)}
            >
              ±{pct}%
            </Button>
          ))}
          <Button onClick={reset} disabled={noPrice && saved === null}>
            Reset
          </Button>
          <InfoTip text={GRID_TIPS.presets} label="About the range presets" />
        </span>
      </div>

      {draft.grid_type === "bin" ? (
        <BinControls draft={draft} update={update} meta={meta} errorOf={errorOf} />
      ) : draft.range ? (
        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-start gap-3">
            <DecimalField
              className="w-36"
              label="Min price"
              tip={GRID_TIPS.minPrice}
              value={draft.range.min_price}
              onChange={(v) => update({ ...draft, range: { ...draft.range!, min_price: v ?? "" } })}
              error={errorOf("range.min_price")}
            />
            <DecimalField
              className="w-36"
              label="Max price"
              tip={GRID_TIPS.maxPrice}
              value={draft.range.max_price}
              onChange={(v) => update({ ...draft, range: { ...draft.range!, max_price: v ?? "" } })}
              error={errorOf("range.max_price")}
            />
          </div>
          {errorOf("range") ? (
            <p className="m-0 text-[11px] text-danger">{errorOf("range")}</p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
