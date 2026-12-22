// Runs as a classic, render-blocking script from <head>, so a saved dark theme is on <html>
// before the first paint (no white flash while the app bundle loads). It is a file, not inline
// code, because the CSP only allows scripts from 'self'. Keep the key in sync with
// THEME_STORAGE_KEY in src/store/ui.ts (src/themeInit.test.ts checks it).
try {
  if (localStorage.getItem("tt.theme") === "dark") {
    document.documentElement.classList.add("dark");
  }
} catch {
  // Storage blocked (private window etc.): stay on the light default.
}
