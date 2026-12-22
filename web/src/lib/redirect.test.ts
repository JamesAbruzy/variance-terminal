import { describe, expect, it } from "vitest";
import { SESSION_ENDED_STATE, isSessionEndedState, loginPathFor, safeNextPath } from "./redirect";

describe("safeNextPath (open-redirect guard)", () => {
  it("keeps same-site paths, including query strings", () => {
    expect(safeNextPath("/system")).toBe("/system");
    expect(safeNextPath("/grids?tab=all")).toBe("/grids?tab=all");
  });

  it.each([
    ["missing", null],
    ["undefined", undefined],
    ["empty", ""],
    ["protocol-relative URL", "//evil.example"],
    ["backslash trick", "/\\evil.example"],
    ["absolute URL", "https://evil.example/grids"],
    ["javascript: URL", "javascript:alert(1)"],
    ["relative path", "grids"],
    ["tab hiding a second slash", "/\t/evil.example"],
    ["loop back to login", "/login?next=%2Fgrids"],
  ])("falls back to /grids for %s", (_name, raw) => {
    expect(safeNextPath(raw)).toBe("/grids");
  });
});

describe("loginPathFor", () => {
  it("encodes the current path as ?next=", () => {
    expect(loginPathFor("/system?x=1")).toBe("/login?next=%2Fsystem%3Fx%3D1");
  });

  it("drops next for the root and the login page itself", () => {
    expect(loginPathFor("/")).toBe("/login");
    expect(loginPathFor("/login?next=%2Fgrids")).toBe("/login");
  });
});

describe("isSessionEndedState", () => {
  it("recognises only the state the app itself sends", () => {
    expect(isSessionEndedState(SESSION_ENDED_STATE)).toBe(true);
    expect(isSessionEndedState({ reason: "session-ended", extra: 1 })).toBe(true);
    expect(isSessionEndedState(null)).toBe(false);
    expect(isSessionEndedState(undefined)).toBe(false);
    expect(isSessionEndedState("session-ended")).toBe(false);
    expect(isSessionEndedState({ reason: "other" })).toBe(false);
  });
});
