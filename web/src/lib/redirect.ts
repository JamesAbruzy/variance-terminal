// Where to go after signing in. The `next` value comes from the URL, which anyone can craft, so it
// is only trusted if it is a path on this same site (an "open redirect" guard).

export const DEFAULT_PATH = "/grids";

/**
 * Accept only same-site paths: they must start with "/" but not "//" or "/\" (browsers treat
 * both of those as "another website"). Anything else falls back to the Grid Trading page.
 */
export function safeNextPath(raw: string | null | undefined): string {
  if (!raw || !raw.startsWith("/")) return DEFAULT_PATH;
  if (raw.startsWith("//") || raw.startsWith("/\\")) return DEFAULT_PATH;
  // Control characters (tabs, newlines) are stripped by URL parsers and can hide a "//".
  if ([...raw].some((ch) => ch.charCodeAt(0) < 0x20 || ch.charCodeAt(0) === 0x7f)) {
    return DEFAULT_PATH;
  }
  if (raw === "/login" || raw.startsWith("/login?")) return DEFAULT_PATH;
  return raw;
}

/**
 * Router state sent along to /login when a session that existed has ended on its own (expired,
 * revoked, or the engine forgot it), so the login page can say why the user is there. It travels
 * in router state, not in the URL, so nobody can craft a link that shows the message.
 */
export const SESSION_ENDED_STATE = { reason: "session-ended" } as const;

export function isSessionEndedState(state: unknown): boolean {
  return (
    typeof state === "object" &&
    state !== null &&
    (state as { reason?: unknown }).reason === SESSION_ENDED_STATE.reason
  );
}

/** "/login?next=%2Fsystem" for the page the user was on. */
export function loginPathFor(currentPath: string): string {
  if (!currentPath || currentPath === "/" || currentPath.startsWith("/login")) return "/login";
  return `/login?next=${encodeURIComponent(currentPath)}`;
}
