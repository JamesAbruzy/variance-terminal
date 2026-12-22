// localStorage can throw (private windows, blocked site data, storage quota), so every access is
// wrapped. The app must keep working without it; storage only remembers small preferences.

export function safeGet(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function safeSet(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Ignore: the preference just will not survive a reload.
  }
}

export function safeRemove(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Ignore: nothing was stored, or storage is unavailable.
  }
}

// sessionStorage lives as long as the browser tab, which is exactly the life of an unsaved grid
// draft (Phase 3, D-090). It can throw for the same reasons as localStorage.

export function sessionGet(key: string): string | null {
  try {
    return window.sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

export function sessionSet(key: string, value: string): void {
  try {
    window.sessionStorage.setItem(key, value);
  } catch {
    // Ignore: the draft just will not survive a reload of this tab.
  }
}

export function sessionRemove(key: string): void {
  try {
    window.sessionStorage.removeItem(key);
  } catch {
    // Ignore.
  }
}
