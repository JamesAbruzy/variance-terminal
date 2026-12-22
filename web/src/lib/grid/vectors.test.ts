// The golden vectors (Phase 3 contract §8): the engine generates shared/grid-vectors/ from its
// own maths, and the browser must give exactly the same preview for every one of them, to the
// last digit. A mismatch here is a TypeScript bug unless the engine departs from §5 or §7.

import { describe, expect, it } from "vitest";

import { buildLadder, previewFromLadder, previewGrid } from "./preview";
import type { GoldenVector } from "./types";

const MIN_VECTORS = 46;

const files = import.meta.glob("../../../../shared/grid-vectors/*.json", {
  eager: true,
  import: "default",
}) as Record<string, GoldenVector>;

const vectors = Object.entries(files)
  .map(([path, vector]) => ({ file: path.split("/").pop() ?? path, vector }))
  .sort((a, b) => a.file.localeCompare(b.file));

describe("golden vectors", () => {
  it(`there are at least ${MIN_VECTORS}, each named after its file`, () => {
    if (vectors.length < MIN_VECTORS) {
      throw new Error(
        "No golden vectors yet: the ENGINE builder generates shared/grid-vectors/ (Phase 3 contract §8).",
      );
    }
    for (const { file, vector } of vectors) {
      expect(vector.format).toBe(1);
      expect(`${vector.name}.json`).toBe(file);
    }
    expect(new Set(vectors.map((v) => v.vector.name)).size).toBe(vectors.length);
  });

  describe.each(vectors)("$file", ({ vector }) => {
    const { config, market } = vector.input;

    it("previewGrid gives the expected result", () => {
      expect(previewGrid(config, market)).toStrictEqual(vector.expected);
    });

    it("previewFromLadder(buildLadder(...)) gives the same", () => {
      const ladder = buildLadder(config, market.meta, market.venue_order_cap, market.maker_fee);
      expect(previewFromLadder(ladder, market.book, market.ticker)).toStrictEqual(vector.expected);
    });
  });
});
