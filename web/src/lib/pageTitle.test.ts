import { describe, expect, it } from "vitest";
import { APP_NAME, pageTitle } from "./pageTitle";

describe("pageTitle", () => {
  it("names the page first, then the app", () => {
    expect(pageTitle("Grid trading")).toBe("Grid trading · Terminal");
    expect(pageTitle("Sign in", null)).toBe("Sign in · Terminal");
  });

  it("puts LIVE in front only in live mode", () => {
    expect(pageTitle("Grid trading", "live")).toBe("LIVE · Grid trading · Terminal");
    expect(pageTitle("Grid trading", "paper")).toBe("Grid trading · Terminal");
  });

  it("uses the same app name as the static <title> in index.html", async () => {
    const html = (await import("../../index.html?raw")).default;
    expect(html).toContain(`<title>${APP_NAME}</title>`);
  });
});
