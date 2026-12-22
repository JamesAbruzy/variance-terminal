/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// The browser only ever talks to this one origin. In dev, Vite forwards /api and /ws to the
// engine so there is no CORS (see docs/DECISIONS.md D-005).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    // Vite's default CORS answers any localhost / 127.0.0.1 origin, and it runs before the
    // proxy, so it would also cover the proxied /api: a page on another local port could then
    // read login results and trip the login throttle. The app is same-origin and never needs it.
    cors: false,
    proxy: {
      // 127.0.0.1, not "localhost": Node may resolve localhost to ::1 where uvicorn is not listening.
      // changeOrigin stays false (the default) so the browser's Origin header reaches the engine
      // unchanged; the engine checks it against ALLOWED_ORIGINS.
      "/api": { target: "http://127.0.0.1:8000" },
      "/ws": { target: "ws://127.0.0.1:8000", ws: true },
    },
  },
  // `vite preview` would inherit server.cors anyway; stated here so nobody has to know that.
  preview: { cors: false },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    // CSS is skipped in tests (empty modules), except index.css so theme.test.ts can read the
    // colour tokens through `?raw` and check their contrast.
    css: { include: [/\/src\/index\.css/] },
    restoreMocks: true,
    // The page tests (the grid editor above all) type into a full page that recomputes its
    // preview on every keystroke, so they are CPU-bound. Vitest's default of one jsdom worker per
    // core but one starved them: on a busy machine they ran past the 5 s default and failed on
    // time, never on an assertion. Half the cores is as fast in practice (the CPU is the limit),
    // and 20 s per test leaves room on a busy machine; a test that really hangs still fails.
    maxWorkers: "50%",
    testTimeout: 20_000,
  },
});
