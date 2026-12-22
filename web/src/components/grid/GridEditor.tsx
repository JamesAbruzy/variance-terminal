// The grid editor for one market (Phase 3 §11.4 – §11.8): the draft, its live preview against
// the market's order book, the engine check, Save, and the unsaved-changes guard. Phase 4
// (§12.5): a running grid's live rung states while the draft is unchanged, and a warning that
// saving applies at once.
//
// Safety: Save only stores settings (POST / PUT /api/grids). Saving a grid that is switched on
// makes the engine reload it (D-127: its bids are cancelled, and re-placed from the new ladder
// only while the engine is armed; held positions keep their take-profits); the editor itself
// never places, amends or cancels an order.

import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router";
import { ApiError } from "../../api/client";
import { useCreateGrid, useGridRuntime, useGrids, useUpdateGrid } from "../../api/queries";
import type {
  BookSnapshot,
  DecimalString,
  GridConfig,
  GridOut,
  GridStatus,
  Issue,
  MarketListing,
  PreviewResult,
  TickerPrices,
} from "../../api/types";
import { useEngineCheck } from "../../hooks/useEngineCheck";
import { draftStorageKey, useGridDraft, type GridDraft } from "../../hooks/useGridDraft";
import { useBook, useTickerStreams } from "../../hooks/useMarketStream";
import { formatAgo } from "../../lib/format";
import {
  BOOK_DEPTH_MAX,
  advancedSetCount,
  applyRangeEdit,
  blockingIssues,
  buildLadder,
  configsEqual,
  defaultGridConfig,
  previewFromLadder,
  referencePrice,
  validateDraft,
  type FieldError,
  type RangeEdit,
} from "../../lib/grid";
import {
  readSectionOpen,
  writeSectionOpen,
  type EditorSectionId,
  type SectionOpen,
} from "../../lib/gridEditorPrefs";
import {
  bannerEngineState,
  runningBannerText,
  runningCounts,
  runningLine,
  runtimeOverlayRungs,
  runtimeSplit,
  stoppedStatusText,
} from "../../lib/gridRuntime";
import { engineFieldErrors, statusTone } from "../../lib/gridUi";
import { tickerKey } from "../../lib/markets";
import { useArmState, useFeedGreen } from "../../lib/useEngineView";
import { useNow } from "../../lib/useNow";
import { requestNavigation, resetNavGuard, setNavGuard } from "../../store/navGuard";
import { PageTitle } from "../PageTitle";
import { Button } from "../ui/Button";
import { EditorTopBar } from "./EditorTopBar";
import { GridChart, type RuntimeChartView } from "./GridChart";
import { GridSettings } from "./GridSettings";
import { IssuesList, PreviewStats, STALE_TITLE, SummaryChips } from "./PreviewPanels";
import { RangeControls } from "./RangeControls";

/** The switched-off status banner's colours, by the status pill's tone. */
function statusBannerTone(status: GridStatus): string {
  switch (statusTone(status)) {
    case "danger":
      return "border-danger/40 bg-danger/10 text-danger";
    case "warn":
      return "border-warn/40 bg-warn/10 text-warn";
    default:
      return "border-border bg-panel text-muted";
  }
}

/**
 * Field paths the editor shows a message under (each matches an `errorOf(...)` call in the
 * editor's sections). A message for any other path, from validateDraft (a structural mistake the
 * editor cannot normally make) or from the engine's refusal, goes to the issues list instead, so
 * a disabled Save or a refused one is never left unexplained.
 */
const SHOWN_FIELDS: ReadonlySet<string> = new Set([
  "leverage",
  "range",
  "range.min_price",
  "range.max_price",
  "bins",
  "bins.anchor_price",
  "bins.bin_step_bps",
  "dynamic.trailing_trigger_bps",
  "dynamic.exit_grace_seconds",
  "dynamic.schedule_minutes",
  "dynamic.schedule_min_move_bps",
  "dynamic.cooldown_seconds",
  "dynamic.max_rebalances_per_day",
  "ladder.rungs",
  "ladder.spacing_bps",
  "take_profit_bps",
  "total_usd",
  "signals.indicators",
  "risk.stop_loss_bps",
  "risk.max_position_usd",
  "risk.max_open_orders",
  "risk.activation_band_bps",
  "risk.post_only_cushion_bps",
  "risk.park_far_exits_bps",
]);

/** The feedback line when the engine refuses fields the browser had accepted. */
export const ENGINE_REFUSED_FIELDS =
  "The engine refused these settings: its reasons are under the fields marked in red, or in the issues list.";

/** The line after a successful Save. */
export const SAVED_RUNNING = "Saved. The running grid now uses these settings.";
export const SAVED_STOPPED = "Saved. Switch it on in the grid list to run it.";

/** Why Save is off while the engine check found a difference. */
export const ENGINE_DIFFERS_BLOCKER =
  "The engine's preview differs from this one (see the engine check), so it cannot be saved.";

/** The first value seen that is not null, kept from then on (a new grid's first price). */
function useFirstNonNull<T>(value: T | null): T | null {
  const [first, setFirst] = useState<T | null>(value);
  // Setting state while rendering is React's documented way to remember a previous value.
  if (first === null && value !== null) setFirst(value);
  return first ?? value;
}

/** `value` while it is valid; otherwise the last valid value (null if there never was one). */
function useLastValid<T>(value: T, valid: boolean): T | null {
  const [last, setLast] = useState<T | null>(valid ? value : null);
  if (valid && last !== value) setLast(value);
  return valid ? value : last;
}

type SaveFeedback =
  | { kind: "saved" }
  | { kind: "conflict"; message: string }
  | { kind: "error"; message: string }
  // The engine's 409 grid_stop_would_fire: saving these settings would fire the running grid's
  // stop loss at once and sell what it holds at market. "Save anyway" re-sends exactly `about`
  // with confirm_stop=true, and only while the draft is still those settings.
  | { kind: "stop"; message: string; about: GridConfig };

/** The button that confirms a save the engine said would fire the stop loss at once. */
export const SAVE_ANYWAY = "Save anyway";

/**
 * The banner over a switched-on grid: what saving does now. Whether the new bids are placed at
 * once depends on the engine's arm state (a disarmed engine places nothing until the arm), read
 * here on its own (heartbeat or status poll, no per-second clock) so the editor is not redrawn
 * by it.
 */
function RunningBanner({ status, reason }: { status: GridStatus; reason: string | null }) {
  const { armState, killState } = useArmState(useFeedGreen());
  return (
    <div
      role="status"
      data-testid="running-banner"
      className="rounded border border-warn/40 bg-warn/10 px-2 py-1 text-[12px] text-warn"
    >
      {runningBannerText(status, reason, bannerEngineState(armState, killState))}
    </div>
  );
}

/** "You have unsaved changes from 3m ago." with Restore and Discard (its own clock, D-090). */
function RestoreBanner({ draft }: { draft: GridDraft }) {
  const now = useNow(1000);
  if (!draft.offer) return null;
  return (
    <div
      role="status"
      className="flex flex-wrap items-center gap-2 rounded border border-primary/40 bg-primary-soft px-2 py-1 text-[12px]"
    >
      <span>You have unsaved changes from {formatAgo(now - draft.offer.savedAt)}.</span>
      <Button variant="primary" onClick={draft.restore}>
        Restore
      </Button>
      <Button onClick={draft.discard}>Discard</Button>
    </div>
  );
}

export interface GridEditorProps {
  meta: MarketListing;
  /** The saved grid being edited; null for a new grid. */
  saved: GridOut | null;
  /** The venue's open-order cap per market for this account tier (Lighter), or null. */
  venueOrderCap: number | null;
  /** The maker fee this account pays (a fraction; Lighter: from the tier), or null when unknown. */
  makerFee: DecimalString | null;
  /** The page was opened right after creating this grid. */
  justSaved: boolean;
  /** Fetch the saved grid again (after a 409 conflict); resolves to the fresh grid. */
  reload: () => Promise<GridOut | undefined>;
}

export function GridEditor({
  meta,
  saved: opened,
  venueOrderCap,
  makerFee,
  justSaved,
  reload,
}: GridEditorProps) {
  const navigate = useNavigate();
  const { venue, symbol } = meta;
  // The saved grid as this editor last saw it: the version it opened, then each answer to its
  // own Save or Reload. Background refetches are ignored on purpose: an update must name the
  // revision the edits started from, so another tab's save gives a 409 instead of being
  // silently overwritten.
  const [saved, setSaved] = useState<GridOut | null>(opened);

  // ---- live market data: the book (up to 50 levels) and the ticker -------------------------
  const { book } = useBook(venue, symbol);
  const tickers = useTickerStreams([{ venue, symbol }]);
  const ticker = tickers[tickerKey(venue, symbol)];
  const bookSnap: BookSnapshot | null = useMemo(
    () =>
      book
        ? { bids: book.bids.slice(0, BOOK_DEPTH_MAX), asks: book.asks.slice(0, BOOK_DEPTH_MAX) }
        : null,
    [book],
  );
  // Only the three prices matter: a new ticker object with the same prices changes nothing.
  const hasTicker = ticker !== undefined;
  const mid = ticker?.mid ?? null;
  const last = ticker?.last ?? null;
  const mark = ticker?.mark ?? null;
  const tickerPrices: TickerPrices | null = useMemo(
    () => (hasTicker ? { mid, last, mark } : null),
    [hasTicker, mid, last, mark],
  );
  const refPrice = useMemo(() => referencePrice(bookSnap, tickerPrices), [bookSnap, tickerPrices]);

  // ---- the draft ---------------------------------------------------------------------------
  // A new grid starts from the defaults around the first price seen (the ±5 % preset).
  const firstRef = useFirstNonNull(refPrice);
  const newBaseline = useMemo(() => defaultGridConfig(meta, firstRef), [meta, firstRef]);
  const baseline = saved?.config ?? newBaseline;
  const draftState = useGridDraft({
    storageKey: draftStorageKey(saved?.id ?? null, venue, symbol),
    baseline,
    isNew: saved === null,
  });
  const { draft, dirty, setDraft } = draftState;
  const update = useCallback((next: GridConfig) => setDraft(next), [setDraft]);

  // ---- what the engine said when it refused a Save -----------------------------------------
  // Its grid-maths issues (422 grid_invalid) or field errors (422 validation_error), shown while
  // the draft is still the one it refused.
  const [refusal, setRefusal] = useState<{
    about: GridConfig;
    issues: Issue[];
    fields: FieldError[];
    /** Messages for the issues list, e.g. a 409 grid_busy (the stop loss is finishing). */
    messages: string[];
  } | null>(null);
  const refused = refusal !== null && refusal.about === draft ? refusal : null;

  // ---- the preview -------------------------------------------------------------------------
  const fieldErrors = useMemo(() => validateDraft(draft), [draft]);
  const valid = fieldErrors.length === 0;
  const errorOf = useCallback(
    (path: string) =>
      fieldErrors.find((e) => e.field === path)?.message ??
      refused?.fields.find((e) => e.field === path)?.message ??
      null,
    [fieldErrors, refused],
  );
  // While a field is half typed the last valid preview stays on screen, dimmed.
  const previewDraft = useLastValid(draft, valid);
  // The expensive part (every exp and ln) runs only when the draft changes; the cheap part on
  // every book or ticker update.
  const ladder = useMemo(() => {
    if (previewDraft === null) return null;
    try {
      return buildLadder(previewDraft, meta, venueOrderCap, makerFee);
    } catch (err) {
      console.error("Grid preview failed", err);
      return null;
    }
  }, [previewDraft, meta, venueOrderCap, makerFee]);
  const preview: PreviewResult | null = useMemo(() => {
    if (ladder === null) return null;
    try {
      return previewFromLadder(ladder, bookSnap, tickerPrices);
    } catch (err) {
      console.error("Grid preview failed", err);
      return null;
    }
  }, [ladder, bookSnap, tickerPrices]);
  const current = valid && preview !== null; // the preview is of the draft itself
  // On screen but about an earlier draft: everything drawn from it is faded, so its numbers are
  // never read as the draft's (the split bar's total included: it is the previewed settings').
  const stale = preview !== null && !current;

  // The fee check (contract §7.6 row 12) is about the take-profit itself, so its error also
  // shows under the Take profit field, for the preview of the draft on screen only.
  const feeError =
    valid && preview !== null && preview.issues.some((i) => i.code === "take_profit_below_fees")
      ? `Does not cover the maker fee: about ${preview.stats.round_trip_fee_bps ?? "?"} bps a cycle.`
      : null;
  const settingsErrorOf = useCallback(
    (path: string) => errorOf(path) ?? (path === "take_profit_bps" ? feeError : null),
    [errorOf, feeError],
  );

  const check = useEngineCheck({
    draft,
    valid,
    meta,
    venueOrderCap,
    makerFee,
    book: bookSnap,
    ticker: tickerPrices,
  });

  // ---- the running grid (Phase 4 §12.5) ------------------------------------------------------
  // Whether the grid is switched on, from the grid list (polled every 3 s), which is newer than
  // the version this editor opened; a new grid has none.
  const savedId = saved?.id ?? null;
  const gridList = useGrids(savedId !== null);
  const listed = gridList.data?.grids.find((g) => g.id === savedId) ?? saved;
  const running = listed?.enabled === true;
  const runtime = useGridRuntime(savedId, running);
  const runtimeDetail = running ? (runtime.data ?? null) : null;
  const runningStatus =
    runtimeDetail?.summary.status ?? listed?.runtime?.status ?? listed?.status ?? "running";
  // The engine's one-sentence reason for that status ("open the grid to see why", the legend
  // says): from the same summary the status came from.
  const statusReason = runtimeDetail
    ? runtimeDetail.summary.status_reason
    : (listed?.runtime?.status_reason ?? null);
  // A switched-off grid whose status still says something (a stop loss that fired, an error,
  // orders still being cancelled): the same reason, in its own banner.
  const stoppedText =
    !running && listed?.runtime
      ? stoppedStatusText(listed.runtime.status, listed.runtime.status_reason)
      : null;
  // The live rungs are shown while the draft is exactly what the engine runs; once it differs,
  // the chart shows the draft's preview again (as in Phase 3).
  const draftIsRunning = listed !== null && configsEqual(draft, listed.config);
  const runtimeView: RuntimeChartView | null = useMemo(() => {
    if (!draftIsRunning || runtimeDetail === null || listed === null) return null;
    return {
      rungs: runtimeOverlayRungs(runtimeDetail),
      rangeMin: runtimeDetail.summary.range_min,
      rangeMax: runtimeDetail.summary.range_max,
      refPrice: runtimeDetail.summary.ref_price,
      split: runtimeSplit(runtimeDetail, listed.config.total_usd),
      line: runningLine(runningCounts(runtimeDetail)),
    };
  }, [draftIsRunning, runtimeDetail, listed]);

  // ---- saving ------------------------------------------------------------------------------
  const create = useCreateGrid();
  const updateGrid = useUpdateGrid();
  const saving = create.isPending || updateGrid.isPending;
  const [feedback, setFeedback] = useState<SaveFeedback | null>(
    justSaved ? { kind: "saved" } : null,
  );

  const previewErrors = current ? blockingIssues(preview) : [];
  const saveBlockers: string[] = [];
  // A saved grid needs a change before Save. A new grid has nothing saved to compare with, so
  // its defaults can be saved as they are (the leave guard still waits for the first edit).
  if (!dirty && saved !== null) saveBlockers.push("No changes to save yet.");
  if (!valid) saveBlockers.push("Fix the settings marked in red.");
  if (valid && preview === null) saveBlockers.push("The preview is not ready yet.");
  if (previewErrors.length > 0) saveBlockers.push("Fix the errors in the issues list.");
  // The engine decides and will run the grid: a preview it does not agree with promises
  // something the grid would not do (D-083), so it cannot be saved.
  if (check.state === "differs") saveBlockers.push(ENGINE_DIFFERS_BLOCKER);
  if (saving) saveBlockers.push("Saving…");

  const onSave = () => {
    if (saveBlockers.length > 0) return;
    const config = draft;
    setFeedback(null);
    setRefusal(null);
    const onError = (err: unknown) => {
      if (err instanceof ApiError && err.code === "grid_stop_would_fire") {
        setFeedback({ kind: "stop", message: err.message, about: config });
        return;
      }
      if (err instanceof ApiError && err.code === "grid_conflict") {
        setFeedback({ kind: "conflict", message: err.message });
        return;
      }
      if (err instanceof ApiError && err.code === "grid_busy") {
        // The grid is finishing its stop loss or switching off (D-127): the message goes to the
        // issues list and the draft stays as it is, to be saved again once it has finished.
        setRefusal({ about: config, issues: [], fields: [], messages: [err.message] });
        return;
      }
      const issues = err instanceof ApiError ? (err.issues ?? []) : [];
      const fields = err instanceof ApiError && err.fields ? engineFieldErrors(err.fields) : [];
      if (issues.length > 0 || fields.length > 0) {
        setRefusal({ about: config, issues, fields, messages: [] });
      }
      // A field error from the engine reads "Invalid request." on its own: say where to look.
      const message =
        fields.length > 0
          ? ENGINE_REFUSED_FIELDS
          : err instanceof Error
            ? err.message
            : String(err);
      setFeedback({ kind: "error", message });
    };
    if (saved === null) {
      create.mutate(config, {
        onSuccess: (grid) => {
          draftState.markSaved();
          resetNavGuard();
          navigate(`/grids/${grid.id}`, { replace: true, state: { justSaved: true } });
        },
        onError,
      });
    } else {
      updateGrid.mutate(
        { id: saved.id, revision: saved.revision, config },
        {
          onSuccess: (grid) => {
            setSaved(grid);
            draftState.markSaved();
            setFeedback({ kind: "saved" });
          },
          onError,
        },
      );
    }
  };

  // The operator read the engine's stop warning and saves those very settings anyway.
  const onSaveAnyway = (about: GridConfig) => {
    if (saved === null || saving || !configsEqual(draft, about)) return;
    setFeedback(null);
    updateGrid.mutate(
      { id: saved.id, revision: saved.revision, config: about, confirmStop: true },
      {
        onSuccess: (grid) => {
          setSaved(grid);
          draftState.markSaved();
          setFeedback({ kind: "saved" });
        },
        onError: (err) => {
          if (err instanceof ApiError && err.code === "grid_conflict") {
            setFeedback({ kind: "conflict", message: err.message });
            return;
          }
          setFeedback({ kind: "error", message: err instanceof Error ? err.message : String(err) });
        },
      },
    );
  };

  const onReload = async () => {
    const fresh = await reload();
    if (!fresh) return;
    // The edits stay in sessionStorage: the restore banner offers them against the new revision.
    setSaved(fresh);
    draftState.reloadFrom(fresh.config);
    setFeedback(null);
  };

  // ---- leaving (D-090) ---------------------------------------------------------------------
  useEffect(() => {
    setNavGuard(dirty);
  }, [dirty]);
  useEffect(() => () => resetNavGuard(), []);
  useEffect(() => {
    if (!dirty) return;
    // Reloading or closing the tab: the browser asks "Leave site?" (the draft is also stored).
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = ""; // older browsers need this as well as preventDefault()
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [dirty]);
  const onBack = () => {
    if (requestNavigation("/grids")) navigate("/grids");
  };

  // ---- sections ------------------------------------------------------------------------------
  const [open, setOpen] = useState<SectionOpen>(readSectionOpen);
  const toggleSection = (id: EditorSectionId) => {
    const next = { ...open, [id]: !open[id] };
    setOpen(next);
    writeSectionOpen(next);
  };

  // A chart gesture (drag, arrow key): the maths snaps it to the price step or the bins.
  const onRangeEdit = useCallback(
    (edit: RangeEdit) => setDraft(applyRangeEdit(draft, edit, meta)),
    [draft, meta, setDraft],
  );

  const outsideRange = preview?.issues.find((i) => i.code === "price_outside_range") ?? null;
  const shownIssues = useMemo(() => {
    const list = [...(preview?.issues ?? [])];
    // The engine's own issues from a refused Save join the list (no duplicates).
    for (const issue of refused?.issues ?? []) {
      if (!list.some((i) => i.code === issue.code && i.rung === issue.rung)) list.push(issue);
    }
    return list;
  }, [preview, refused]);
  const unshownFieldErrors = [
    ...(refused?.messages ?? []),
    ...[...fieldErrors, ...(refused?.fields ?? [])]
      .filter((e) => !SHOWN_FIELDS.has(e.field))
      .map((e) => `${e.field}: ${e.message}`),
  ];
  const pageTitle =
    saved === null
      ? `New grid · ${meta.market_type === "perp" ? meta.base : meta.symbol}`
      : `Edit grid · ${meta.symbol}`;

  return (
    <div className="flex flex-col gap-2">
      <PageTitle title={pageTitle} />
      <EditorTopBar
        draft={draft}
        meta={meta}
        isNew={saved === null}
        onBack={onBack}
        onLeverage={(leverage) => update({ ...draft, leverage })}
        leverageError={errorOf("leverage")}
        check={check}
        saveBlockers={saveBlockers}
        saving={saving}
        onSave={onSave}
      />

      {running ? <RunningBanner status={runningStatus} reason={statusReason} /> : null}
      {stoppedText && listed?.runtime ? (
        <div
          role="status"
          data-testid="status-banner"
          className={`rounded border px-2 py-1 text-[12px] ${statusBannerTone(listed.runtime.status)}`}
        >
          {stoppedText}
        </div>
      ) : null}
      <RestoreBanner draft={draftState} />
      {feedback?.kind === "conflict" ? (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded border border-danger/40 bg-danger/10 px-2 py-1 text-[12px] text-danger"
        >
          <span>{feedback.message}</span>
          <Button onClick={() => void onReload()}>Reload</Button>
        </div>
      ) : null}
      {feedback?.kind === "stop" ? (
        <div
          role="alert"
          data-testid="stop-would-fire"
          className="flex flex-wrap items-center gap-2 rounded border border-danger/40 bg-danger/10 px-2 py-1 text-[12px] text-danger"
        >
          <span>{feedback.message}</span>
          {configsEqual(draft, feedback.about) ? (
            <>
              <Button
                variant="danger"
                disabled={saving}
                onClick={() => onSaveAnyway(feedback.about)}
              >
                {saving ? "Saving…" : SAVE_ANYWAY}
              </Button>
              <Button onClick={() => setFeedback(null)}>Keep editing</Button>
            </>
          ) : (
            <span className="text-muted">The settings changed since: Save checks them again.</span>
          )}
        </div>
      ) : null}
      {feedback?.kind === "error" ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          {feedback.message}
        </p>
      ) : null}
      {feedback?.kind === "saved" && !dirty ? (
        <p role="status" className="m-0 text-[12px] text-ok">
          {running ? SAVED_RUNNING : SAVED_STOPPED}
        </p>
      ) : null}
      {outsideRange ? (
        <div
          data-testid="outside-range-banner"
          role="status"
          title={stale ? STALE_TITLE : undefined}
          className={`rounded border border-warn/40 bg-warn/10 px-2 py-1 text-[12px] text-warn ${
            stale ? "opacity-50" : ""
          }`}
        >
          {outsideRange.message}
        </div>
      ) : null}

      <div className="flex flex-col gap-2 lg:flex-row lg:items-start">
        <div className="flex min-w-0 flex-col gap-2 rounded border border-border bg-bg p-2 lg:basis-[60%]">
          <GridChart
            meta={meta}
            preview={preview}
            // The previewed settings' total, so resting + waiting adds up to it.
            totalUsd={preview === null ? null : (previewDraft?.total_usd ?? null)}
            dimmed={stale}
            onEdit={onRangeEdit}
            runtime={runtimeView}
          />
          <RangeControls
            draft={draft}
            update={update}
            meta={meta}
            refPrice={refPrice}
            saved={saved?.config ?? null}
            errorOf={errorOf}
          />
          <PreviewStats preview={preview} meta={meta} dimmed={stale} />
          <IssuesList issues={shownIssues} extra={unshownFieldErrors} dimmed={stale} />
          {preview === null ? (
            <p className="m-0 text-[12px] text-muted">
              {refPrice === null && saved === null
                ? "Waiting for a price to place the default range…"
                : "Fix the settings marked in red to see the preview."}
            </p>
          ) : null}
        </div>
        <div className="flex min-w-0 flex-col gap-2 lg:basis-[40%]">
          <SummaryChips draft={draft} preview={current ? preview : null} />
          <GridSettings
            draft={draft}
            update={update}
            errorOf={settingsErrorOf}
            preview={preview}
            meta={meta}
            open={open}
            onToggle={toggleSection}
            setCount={advancedSetCount(draft)}
          />
        </div>
      </div>
    </div>
  );
}
