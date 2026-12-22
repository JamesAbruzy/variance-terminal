import { beforeEach, describe, expect, it } from "vitest";
import {
  LEAVE_MESSAGE,
  cancelNavigation,
  confirmNavigation,
  requestNavigation,
  resetNavGuard,
  setNavGuard,
  useNavGuard,
} from "./navGuard";

describe("navGuard", () => {
  beforeEach(() => resetNavGuard());

  it("lets a link go at once when nothing is unsaved", () => {
    expect(requestNavigation("/market")).toBe(true);
    expect(useNavGuard.getState().pendingTo).toBeNull();
  });

  it("holds a link while dirty: Stay keeps the page, Leave returns the target and switches off", () => {
    setNavGuard(true);
    expect(useNavGuard.getState()).toMatchObject({ dirty: true, message: LEAVE_MESSAGE });
    expect(requestNavigation("/market")).toBe(false);
    expect(useNavGuard.getState().pendingTo).toBe("/market");

    cancelNavigation();
    expect(useNavGuard.getState()).toMatchObject({ dirty: true, pendingTo: null });

    expect(requestNavigation("/system")).toBe(false);
    expect(confirmNavigation()).toBe("/system");
    expect(useNavGuard.getState()).toMatchObject({ dirty: false, pendingTo: null });
    expect(confirmNavigation()).toBeNull(); // nothing pending any more
  });

  it("carries the page's own message", () => {
    setNavGuard(true, "Unsaved grid.");
    expect(useNavGuard.getState().message).toBe("Unsaved grid.");
    setNavGuard(false);
    expect(useNavGuard.getState()).toMatchObject({ dirty: false, message: LEAVE_MESSAGE });
  });
});
