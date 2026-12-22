// The float guard (Phase 3 contract §10): money in the grid library never goes through a JS
// number. This test reads the library's source and fails on the usual ways a decimal string
// slips into a float. A JS number is allowed only for pixels and whole counts, and the one place
// a chart number may become a price is marked `// pixel-number-ok`.

import { describe, expect, it } from "vitest";

const sources = import.meta.glob(["./*.ts", "!./*.test.ts"], {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

const FORBIDDEN = [
  "parseFloat(",
  "Number.parseFloat(",
  "Math.round(",
  "Math.floor(",
  "Math.ceil(",
  "Math.pow(",
];

/** Every forbidden use in one file's source, as "file:line: text". */
function findings(file: string, source: string): string[] {
  const found: string[] = [];
  source.split("\n").forEach((line, i) => {
    const where = `${file}:${i + 1}: ${line.trim()}`;
    if (FORBIDDEN.some((token) => line.includes(token))) found.push(where);
    if (line.includes("Number(") && !line.trimEnd().endsWith("// pixel-number-ok")) {
      found.push(where);
    }
  });
  return found;
}

describe("float guard", () => {
  it("reads every source file of the library", () => {
    const names = Object.keys(sources).map((p) => p.replace("./", ""));
    for (const name of [
      "decimal.ts",
      "defaults.ts",
      "draft.ts",
      "edit.ts",
      "index.ts",
      "preview.ts",
      "prices.ts",
      "bins.ts",
      "types.ts",
    ]) {
      expect(names).toContain(name);
    }
    expect(names.some((n) => n.endsWith(".test.ts"))).toBe(false);
  });

  it("finds no float conversion or float rounding in them", () => {
    const all = Object.entries(sources).flatMap(([file, source]) => findings(file, source));
    expect(all).toEqual([]);
  });

  it("catches each forbidden pattern (a self-check of the guard)", () => {
    for (const token of FORBIDDEN) {
      expect(findings("x.ts", `const a = ${token}"1")`)).toHaveLength(1);
    }
    expect(findings("x.ts", 'const a = Number("1.5");')).toHaveLength(1);
    expect(findings("x.ts", "const a = b.toNumber();")).toHaveLength(1);
    expect(findings("x.ts", "const y = Number(px); // pixel-number-ok")).toEqual([]);
    expect(findings("x.ts", "Number.isInteger(n)")).toEqual([]);
  });
});
