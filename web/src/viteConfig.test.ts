// @vitest-environment node
// Checks the dev / preview server settings the security model relies on, by resolving the real
// vite.config.ts the way `vite` and `vite preview` do (no server is started).

import { resolveConfig } from "vite";
import { describe, expect, it } from "vitest";

describe("vite.config.ts", () => {
  it("disables Vite's built-in CORS for dev and preview (single origin, D-005)", async () => {
    // Vite's default CORS would answer any localhost origin, also for the proxied /api.
    const serve = await resolveConfig(
      { configFile: "vite.config.ts", logLevel: "silent" },
      "serve",
    );
    expect(serve.server.cors).toBe(false);
    expect(serve.preview.cors).toBe(false);
  });

  it("binds the dev server to 127.0.0.1 only", async () => {
    const serve = await resolveConfig(
      { configFile: "vite.config.ts", logLevel: "silent" },
      "serve",
    );
    expect(serve.server.host).toBe("127.0.0.1");
    expect(serve.server.strictPort).toBe(true);
  });
});
