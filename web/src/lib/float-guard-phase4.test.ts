// The float guard for the Phase 4 views (Part 4 §0 rule 4, Part 5 §12.6): the grid runtime, the
// engine controls, the paper accounts, positions, orders and fills show the engine's decimal
// strings and never turn money into a JS number. Like the grid library's guard
// (src/lib/grid/float-guard.test.ts), it reads the source and fails on the usual ways a decimal
// string slips into a float. Pixel widths are the one allowed use (`// pixel-number-ok`); none of
// these files needs one.

import { describe, expect, it } from "vitest";

const sources = import.meta.glob(
  [
    "./gridRuntime.ts",
    "./engineUi.ts",
    "./trading.ts",
    "../store/engine.ts",
    "../components/engine/*.tsx",
    "../components/trading/*.tsx",
    "../pages/LiveDashboardPage.tsx",
    "!../**/*.test.*",
  ],
  { query: "?raw", import: "default", eager: true },
) as Record<string, string>;

const FORBIDDEN = [
  "parseFloat(",
  "Number.parseFloat(",
  "parseInt(",
  "Math.round(",
  "Math.floor(",
  "Math.ceil(",
  "Math.pow(",
  "toFixed(",
];

function findings(file: string, source: string): string[] {
  const found: string[] = [];
  source.split("\n").forEach((line, i) => {
    const where = `${file}:${i + 1}: ${line.trim()}`;
    if (FORBIDDEN.some((token) => line.includes(token))) found.push(where);
    // "Number(" also catches "toNumber(" (decimal.js); Number.isNaN / Number.isInteger are fine.
    if (line.includes("Number(") && !line.trimEnd().endsWith("// pixel-number-ok")) {
      found.push(where);
    }
    // Unary plus on a value (`+price`) is another way to make a float.
    if (/[=(,:?]\s*\+[a-zA-Z_]/.test(line)) found.push(where);
  });
  return found;
}

describe("Phase 4 float guard", () => {
  it("reads every Phase 4 money view", () => {
    const names = Object.keys(sources).map((p) => p.split("/").pop());
    for (const name of [
      "gridRuntime.ts",
      "engineUi.ts",
      "trading.ts",
      "engine.ts",
      "EnginePanels.tsx",
      "EngineMonitoring.tsx",
      "KillSwitch.tsx",
      "PaperAccounts.tsx",
      "TradingTables.tsx",
      "LiveDashboardPage.tsx",
    ]) {
      expect(names).toContain(name);
    }
    expect(names.some((n) => n?.includes(".test."))).toBe(false);
  });

  it("finds no float conversion or float rounding in them", () => {
    const all = Object.entries(sources).flatMap(([file, source]) => findings(file, source));
    expect(all).toEqual([]);
  });

  it("catches each forbidden pattern (a self-check of the guard)", () => {
    for (const token of FORBIDDEN) {
      expect(findings("x.ts", `const a = ${token}"1")`)).toHaveLength(1);
    }
    expect(findings("x.ts", "const a = Number(price);")).toHaveLength(1);
    expect(findings("x.ts", "const a = new GD(x).toNumber();")).toHaveLength(1);
    expect(findings("x.ts", "const a = +price;")).toHaveLength(1);
    expect(findings("x.ts", "Number.isInteger(n) && Number.isNaN(m)")).toEqual([]);
    expect(findings("x.ts", "const width = Number(px); // pixel-number-ok")).toEqual([]);
  });
});
