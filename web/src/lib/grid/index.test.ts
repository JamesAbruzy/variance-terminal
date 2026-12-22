// The library's public names are part of the Phase 3 contract (§10): WEB-UI codes against them.
// This pins the runtime exports, so a rename or a missing export fails here, not in the editor.

import { describe, expect, it } from "vitest";

import * as grid from "./index";

describe("src/lib/grid exports", () => {
  it("exports exactly §10's values", () => {
    expect(Object.keys(grid).sort()).toEqual(
      [
        "GD",
        "canon",
        "roundForDisplay",
        "isPlainPositiveDecimal",
        "MIN_RUNGS",
        "MAX_RUNGS",
        "MAX_RANGE_RATIO",
        "BOOK_DEPTH_MAX",
        "ENGINE_ASSUMED_EXIT_SLIPPAGE_BPS",
        "GRID_LIMITS",
        "DEFAULT_DYNAMIC",
        "DEFAULT_SIGNALS",
        "DEFAULT_ADAPTATION",
        "DEFAULT_RISK",
        "ADVANCED_FIELDS",
        "defaultGridConfig",
        "defaultIndicator",
        "validateDraft",
        "referencePrice",
        "buildLadder",
        "previewFromLadder",
        "previewGrid",
        "blockingIssues",
        "advancedSetCount",
        "configsEqual",
        "rangePreset",
        "pctFrom",
        "priceFromChart",
        "binPrice",
        "nearestBin",
        "binsFromRange",
        "shiftBins",
        "addEdgeBin",
        "removeEdgeBin",
        "applyRangeEdit",
        "convertGridType",
        "switchSpacing",
      ].sort(),
    );
  });
});
