// "You have unsaved changes": the in-app navigation guard (Phase 3 §11.7, DECISIONS D-090).
//
// React Router's useBlocker only works with a data router, and this app uses the declarative
// BrowserRouter, so the guard is a tiny store instead. The grid editor keeps `dirty` up to date;
// the app's own links (the editor's Back, the sidebar) call requestNavigation() before leaving,
// and LeaveGuardDialog (in AppShell) asks "Leave without saving?" when it says no.
//
// What it does not cover, on purpose: the browser's own back button (the draft is kept in
// sessionStorage, so nothing is lost) and reloading or closing the tab (the editor registers a
// `beforeunload` listener for those while it is dirty).

import { create } from "zustand";

export const LEAVE_MESSAGE = "Your changes are kept as a draft in this tab.";

export interface NavGuardState {
  /** True while a page holds unsaved changes. */
  dirty: boolean;
  /** The sentence the confirm dialog shows. */
  message: string;
  /** Where the user asked to go while dirty; the dialog is open while this is set. */
  pendingTo: string | null;
}

const initial: NavGuardState = { dirty: false, message: LEAVE_MESSAGE, pendingTo: null };

export const useNavGuard = create<NavGuardState>(() => ({ ...initial }));

/** The editor reports whether it has unsaved changes (and what to tell the user). */
export function setNavGuard(dirty: boolean, message: string = LEAVE_MESSAGE): void {
  const s = useNavGuard.getState();
  if (s.dirty !== dirty || s.message !== message) useNavGuard.setState({ dirty, message });
}

/** Nothing to protect any more (the editor closed, or the user chose to leave). */
export function resetNavGuard(): void {
  useNavGuard.setState({ ...initial });
}

/**
 * A link wants to go to `to`. Returns true when it may go now; false when there are unsaved
 * changes, in which case the confirm dialog opens and the link must not navigate.
 */
export function requestNavigation(to: string): boolean {
  if (!useNavGuard.getState().dirty) return true;
  useNavGuard.setState({ pendingTo: to });
  return false;
}

/** "Stay": close the dialog and keep the page. */
export function cancelNavigation(): void {
  useNavGuard.setState({ pendingTo: null });
}

/**
 * "Leave": the target to navigate to, with the guard switched off so the page being left cannot
 * ask again on its way out. null when no navigation was pending.
 */
export function confirmNavigation(): string | null {
  const to = useNavGuard.getState().pendingTo;
  useNavGuard.setState({ ...initial });
  return to;
}
