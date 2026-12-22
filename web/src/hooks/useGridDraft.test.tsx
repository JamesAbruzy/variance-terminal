import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { SOL_GRID_CONFIG } from "../test/fixtures";
import {
  DRAFT_WRITE_DELAY_MS,
  draftStorageKey,
  readStoredDraft,
  useGridDraft,
} from "./useGridDraft";

const KEY = draftStorageKey(1, "lighter", "SOL-PERP");

// Before, not after: the test framework unmounts a hook after the test file's own afterEach, and
// unmounting flushes a pending draft to storage (on purpose).
beforeEach(() => window.sessionStorage.clear());

describe("draft storage", () => {
  it("keys a saved grid by its id and a new grid by its market", () => {
    expect(KEY).toBe("tt.gridDraft.v1:1");
    expect(draftStorageKey(null, "lighter", "SOL-PERP")).toBe(
      "tt.gridDraft.v1:new:lighter:SOL-PERP",
    );
  });

  it("reads back only a well-formed draft of the same market", () => {
    const store = (value: unknown) => window.sessionStorage.setItem(KEY, JSON.stringify(value));
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)).toBeNull();
    store({ savedAt: 5, config: SOL_GRID_CONFIG });
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)).toEqual({ savedAt: 5, config: SOL_GRID_CONFIG });
    store({ savedAt: 5, config: { ...SOL_GRID_CONFIG, symbol: "BTC-PERP" } });
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)).toBeNull();
    store({ savedAt: "5", config: SOL_GRID_CONFIG });
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)).toBeNull();
    store({ savedAt: 5, config: { ...SOL_GRID_CONFIG, schema_version: 2 } });
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)).toBeNull();
    window.sessionStorage.setItem(KEY, "{broken");
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)).toBeNull();
  });
});

describe("useGridDraft", () => {
  it("is clean until an edit, and an edit back to the saved values is clean again", () => {
    const { result } = renderHook(() =>
      useGridDraft({ storageKey: KEY, baseline: SOL_GRID_CONFIG, isNew: false }),
    );
    expect(result.current.dirty).toBe(false);
    act(() => result.current.setDraft({ ...SOL_GRID_CONFIG, take_profit_bps: "12" }));
    expect(result.current.dirty).toBe(true);
    // "10.0" is the same number as "10": not a change.
    act(() => result.current.setDraft({ ...SOL_GRID_CONFIG, take_profit_bps: "10.0" }));
    expect(result.current.dirty).toBe(false);
  });

  it("a new grid is dirty from its first edit", () => {
    const { result } = renderHook(() =>
      useGridDraft({ storageKey: KEY, baseline: SOL_GRID_CONFIG, isNew: true }),
    );
    expect(result.current.dirty).toBe(false);
    act(() => result.current.setDraft({ ...SOL_GRID_CONFIG }));
    expect(result.current.dirty).toBe(true);
  });

  it("writes the draft once typing pauses, and flushes it when the editor closes", () => {
    vi.useFakeTimers();
    const { result, unmount } = renderHook(() =>
      useGridDraft({ storageKey: KEY, baseline: SOL_GRID_CONFIG, isNew: false }),
    );
    act(() => result.current.setDraft({ ...SOL_GRID_CONFIG, take_profit_bps: "12" }));
    act(() => vi.advanceTimersByTime(DRAFT_WRITE_DELAY_MS - 1));
    expect(window.sessionStorage.getItem(KEY)).toBeNull();
    act(() => vi.advanceTimersByTime(1));
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)?.config.take_profit_bps).toBe("12");

    act(() => result.current.setDraft({ ...SOL_GRID_CONFIG, take_profit_bps: "13" }));
    unmount(); // before the pause: written at once
    expect(readStoredDraft(KEY, SOL_GRID_CONFIG)?.config.take_profit_bps).toBe("13");
  });

  it("offers a stored draft that differs; Restore uses it, Discard removes it, Save clears it", () => {
    window.sessionStorage.setItem(
      KEY,
      JSON.stringify({ savedAt: 1, config: { ...SOL_GRID_CONFIG, total_usd: "600" } }),
    );
    const { result } = renderHook(() =>
      useGridDraft({ storageKey: KEY, baseline: SOL_GRID_CONFIG, isNew: false }),
    );
    expect(result.current.offer?.config.total_usd).toBe("600");
    act(() => result.current.restore());
    expect(result.current.draft.total_usd).toBe("600");
    expect(result.current.offer).toBeNull();
    expect(result.current.dirty).toBe(true);

    act(() => result.current.markSaved());
    expect(window.sessionStorage.getItem(KEY)).toBeNull();
    expect(result.current.draft).toBe(SOL_GRID_CONFIG);
    expect(result.current.dirty).toBe(false);
  });

  it("does not offer a stored draft equal to the saved grid", () => {
    window.sessionStorage.setItem(KEY, JSON.stringify({ savedAt: 1, config: SOL_GRID_CONFIG }));
    const { result } = renderHook(() =>
      useGridDraft({ storageKey: KEY, baseline: SOL_GRID_CONFIG, isNew: false }),
    );
    expect(result.current.offer).toBeNull();
    act(() => result.current.discard());
    expect(window.sessionStorage.getItem(KEY)).toBeNull();
  });
});
