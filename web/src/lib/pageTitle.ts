// Browser tab titles. Each page names its own tab ("Grid trading · Terminal"), so several open
// tabs and their history entries can be told apart (WCAG 2.4.2 Page Titled).

import type { TradingMode } from "../api/types";

/** Same as the static <title> in index.html, which shows until React has loaded. */
export const APP_NAME = "Terminal";

/**
 * "Grid trading · Terminal". In live mode "LIVE · " goes in front, as an extra safety cue in the
 * browser's tab strip. An unknown mode (null) adds nothing: the title never claims a mode the
 * engine has not reported.
 */
export function pageTitle(title: string, mode: TradingMode | null = null): string {
  const prefix = mode === "live" ? "LIVE · " : "";
  return `${prefix}${title} · ${APP_NAME}`;
}
