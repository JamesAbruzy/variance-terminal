// public/theme-init.js sets a saved dark theme before the first paint (no white flash). These
// tests run the real file and check that index.html loads it the right way.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import html from "../index.html?raw";
import themeInitSource from "../public/theme-init.js?raw";
import { THEME_STORAGE_KEY } from "./store/ui";

/** Run the script the way the browser does: plain code in the page's global scope. */
const runThemeInit = () => new Function(themeInitSource)();

describe("public/theme-init.js", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.classList.remove("dark");
  });
  afterEach(() => document.documentElement.classList.remove("dark"));

  it("reads the same storage key as the theme store", () => {
    expect(themeInitSource).toContain(`localStorage.getItem("${THEME_STORAGE_KEY}")`);
  });

  it("puts the dark class on <html> when dark was saved", () => {
    window.localStorage.setItem(THEME_STORAGE_KEY, "dark");
    runThemeInit();
    expect(document.documentElement).toHaveClass("dark");
  });

  it("stays light by default and for any other saved value", () => {
    runThemeInit();
    expect(document.documentElement).not.toHaveClass("dark");
    window.localStorage.setItem(THEME_STORAGE_KEY, "light");
    runThemeInit();
    expect(document.documentElement).not.toHaveClass("dark");
  });

  it("does not throw when storage is blocked", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    expect(runThemeInit).not.toThrow();
    expect(document.documentElement).not.toHaveClass("dark");
  });
});

describe("index.html", () => {
  const head = html.slice(html.indexOf("<head>"), html.indexOf("</head>"));

  it("loads theme-init.js in <head> as a classic blocking script, before the app module", () => {
    const tag = /<script\b[^>]*\bsrc="\/theme-init\.js"[^>]*><\/script>/.exec(head)?.[0];
    expect(tag).toBeDefined();
    // type="module", defer or async would let the first paint happen before it runs.
    expect(tag).not.toMatch(/\b(type|defer|async)\b/);
    expect(html.indexOf("/theme-init.js")).toBeLessThan(html.indexOf("/src/main.tsx"));
  });

  it("has no inline script (the CSP only allows same-origin script files)", () => {
    for (const tag of html.match(/<script\b[^>]*>/g) ?? []) expect(tag).toMatch(/\bsrc="/);
    expect(html).not.toMatch(/<script\b[^>]*>\s*[^<\s]/);
  });
});
