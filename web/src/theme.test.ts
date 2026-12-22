// Guards the colour tokens in index.css against WCAG AA contrast regressions. Small text (this UI
// is 11-13px) needs 4.5:1 against what it sits on; e.g. a too-light green "CONNECTED" or amber
// "STALE" label is hard to read exactly when it matters. The edge that identifies a control (an
// input's border, a switch's off track) needs 3:1 (WCAG 1.4.11, non-text contrast).

import { describe, expect, it } from "vitest";
import css from "./index.css?raw";

/** Every `--color-name: #rrggbb;` in a block of CSS (rgb()/alpha values are skipped). */
function hexTokens(block: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const m of block.matchAll(/--color-([a-z-]+):\s*(#[0-9a-f]{6})\s*;/gi)) {
    out[m[1]!] = m[2]!.toLowerCase();
  }
  return out;
}

function block(re: RegExp): string {
  const match = re.exec(css);
  if (!match?.[1]) throw new Error(`index.css: block ${re} not found`);
  return match[1];
}

const light = hexTokens(block(/@theme static \{([\s\S]*?)\n\}/));
const dark = { ...light, ...hexTokens(block(/\n\.dark \{([\s\S]*?)\n\}/)) };

/** WCAG 2.x relative luminance of a #rrggbb colour. */
function luminance(hex: string): number {
  const channel = (i: number) => {
    const v = parseInt(hex.slice(i, i + 2), 16) / 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(1) + 0.7152 * channel(3) + 0.0722 * channel(5);
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

/** sRGB mix of `fg` at `alpha` over an opaque `bg`, like the browser paints `bg-danger/10`. */
function over(fg: string, alpha: number, bg: string): string {
  const mix = (i: number) =>
    Math.round(
      alpha * parseInt(fg.slice(i, i + 2), 16) + (1 - alpha) * parseInt(bg.slice(i, i + 2), 16),
    );
  return `#${[1, 3, 5].map((i) => mix(i).toString(16).padStart(2, "0")).join("")}`;
}

const AA_TEXT = 4.5;
/** WCAG 1.4.11: boundaries and states of controls (not text) need 3:1. */
const NON_TEXT = 3;
const TEXT_TOKENS = ["text", "muted", "ok", "warn", "danger"];

describe.each([
  ["light", light],
  ["dark", dark],
])("%s theme tokens", (_name, t) => {
  it.each(TEXT_TOKENS)("--color-%s is readable as small text on bg and panel", (token) => {
    expect(contrast(t[token]!, t.bg!)).toBeGreaterThanOrEqual(AA_TEXT);
    expect(contrast(t[token]!, t.panel!)).toBeGreaterThanOrEqual(AA_TEXT);
  });

  it.each(["primary-fill", "danger-fill"])(
    "white button text is readable on --color-%s",
    (token) => {
      expect(contrast("#ffffff", t[token]!)).toBeGreaterThanOrEqual(AA_TEXT);
    },
  );

  it("--color-input-border meets 3:1 (WCAG 1.4.11) on bg and panel", () => {
    expect(contrast(t["input-border"]!, t.bg!)).toBeGreaterThanOrEqual(NON_TEXT);
    expect(contrast(t["input-border"]!, t.panel!)).toBeGreaterThanOrEqual(NON_TEXT);
  });

  it("the Toggle's off knob (--color-muted) stands out from its panel track by 3:1", () => {
    expect(contrast(t.muted!, t.panel!)).toBeGreaterThanOrEqual(NON_TEXT);
  });

  it("the running grid's amber holding bars (--color-holding) stand out 3:1 from bg", () => {
    // A bar colour, never text (WCAG 1.4.11). The editor's chart and split bar sit on bg; the
    // contract pins the colour (#d97706 light, #f59e0b dark), so this guards it against drift.
    expect(contrast(t.holding!, t.bg!)).toBeGreaterThanOrEqual(NON_TEXT);
  });

  it("LIVE TRADING red text stays readable on its 10% red tint (the header sits on bg)", () => {
    // Pill.tsx uses bg-danger/10; a stronger tint (e.g. 15%) would fail AA in the dark theme.
    expect(contrast(t.danger!, over(t.danger!, 0.1, t.bg!))).toBeGreaterThanOrEqual(AA_TEXT);
  });
});

it("parses the tokens it checks (so a renamed token cannot silently skip the test)", () => {
  for (const t of [light, dark]) {
    for (const token of [
      ...TEXT_TOKENS,
      "bg",
      "panel",
      "primary-fill",
      "danger-fill",
      "input-border",
      "holding",
    ]) {
      expect(t[token], token).toMatch(/^#[0-9a-f]{6}$/);
    }
  }
  // The dark block really overrides the light values.
  expect(dark.bg).not.toBe(light.bg);
  expect(dark["primary-fill"]).not.toBe(light["primary-fill"]);
  expect(dark["input-border"]).not.toBe(light["input-border"]);
});

it("over() mixes like the browser: 0% keeps the background, 100% is the colour", () => {
  expect(over("#b91c1c", 0, "#ffffff")).toBe("#ffffff");
  expect(over("#b91c1c", 1, "#ffffff")).toBe("#b91c1c");
  expect(over("#000000", 0.5, "#ffffff")).toBe("#808080");
});

it("the PAPER badge text is readable on its fill (light theme)", () => {
  expect(contrast(light["paper-fg"]!, light["paper-bg"]!)).toBeGreaterThanOrEqual(AA_TEXT);
});
