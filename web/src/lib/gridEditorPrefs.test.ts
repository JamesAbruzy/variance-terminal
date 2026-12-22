import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_SECTION_OPEN,
  GRID_EDITOR_PREFS_KEY,
  readSectionOpen,
  writeSectionOpen,
} from "./gridEditorPrefs";

afterEach(() => window.localStorage.clear());

describe("grid editor section prefs", () => {
  it("opens every section by default", () => {
    expect(readSectionOpen()).toEqual(DEFAULT_SECTION_OPEN);
    expect(Object.values(DEFAULT_SECTION_OPEN).every(Boolean)).toBe(true);
    expect(GRID_EDITOR_PREFS_KEY).toBe("tt.gridEditor.v1");
  });

  it("remembers what was closed", () => {
    writeSectionOpen({ ...DEFAULT_SECTION_OPEN, signals: false, advanced: false });
    expect(readSectionOpen()).toEqual({ ...DEFAULT_SECTION_OPEN, signals: false, advanced: false });
  });

  it("ignores unreadable or hand-edited values field by field", () => {
    window.localStorage.setItem(GRID_EDITOR_PREFS_KEY, "{not json");
    expect(readSectionOpen()).toEqual(DEFAULT_SECTION_OPEN);
    window.localStorage.setItem(
      GRID_EDITOR_PREFS_KEY,
      JSON.stringify({ risk: "no", ladder: false }),
    );
    expect(readSectionOpen()).toEqual({ ...DEFAULT_SECTION_OPEN, ladder: false });
    window.localStorage.setItem(GRID_EDITOR_PREFS_KEY, "null");
    expect(readSectionOpen()).toEqual(DEFAULT_SECTION_OPEN);
  });

  it("works when storage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(readSectionOpen()).toEqual(DEFAULT_SECTION_OPEN);
    expect(() => writeSectionOpen(DEFAULT_SECTION_OPEN)).not.toThrow();
  });
});
