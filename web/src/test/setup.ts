import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

// Tests must never touch the network. By default fetch and WebSocket fail loudly; a test that
// needs them installs a fake (mockFetch() / vi.stubGlobal("WebSocket", FakeSocket)).
beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: unknown) =>
      Promise.reject(new Error(`Unmocked fetch in a test: ${String(input)}`)),
    ),
  );
  vi.stubGlobal(
    "WebSocket",
    class {
      constructor(url: string) {
        throw new Error(`Unmocked WebSocket in a test: ${url}`);
      }
    },
  );
});

afterEach(() => {
  // Unmount whatever a test rendered so tests cannot leak DOM into each other.
  cleanup();
  // Undo vi.stubGlobal (fetch, WebSocket) and fake timers so every test starts clean.
  vi.unstubAllGlobals();
  vi.useRealTimers();
});
