// UI preferences. Right now just the colour theme.

import { create } from "zustand";
import { safeGet, safeSet } from "../lib/storage";

export type Theme = "light" | "dark";

// public/theme-init.js reads the same key before the first paint; src/themeInit.test.ts checks
// that the two stay in sync.
export const THEME_STORAGE_KEY = "tt.theme";

/** Light is the default regardless of the OS setting; only an explicit choice switches to dark. */
export function readStoredTheme(): Theme {
  return safeGet(THEME_STORAGE_KEY) === "dark" ? "dark" : "light";
}

/** Tailwind's dark: variant is keyed on a `dark` class on <html> (see index.css). */
export function applyTheme(theme: Theme): void {
  document.documentElement.classList.toggle("dark", theme === "dark");
}

interface UiState {
  theme: Theme;
  setTheme: (theme: Theme) => void;
  toggleTheme: () => void;
}

export const useUiStore = create<UiState>((set, get) => ({
  theme: readStoredTheme(),
  setTheme: (theme) => {
    applyTheme(theme);
    safeSet(THEME_STORAGE_KEY, theme);
    set({ theme });
  },
  toggleTheme: () => get().setTheme(get().theme === "dark" ? "light" : "dark"),
}));
