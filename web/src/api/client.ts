// The one place the web app talks HTTP to the engine.
//
// Every call uses a relative URL ("/api/..."), so the browser only ever talks to the origin it
// loaded the page from. Vite (dev) or nginx (compose) forwards /api to the engine. The session
// lives in an HttpOnly cookie the browser sends automatically; this code never sees it.

import type { ApiErrorBody, ApiFieldError, Issue } from "./types";

/** Thrown for every failed request, so callers handle errors with one code path. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryAfter?: number;
  /**
   * The grid maths' issues from the engine's envelope (a 422 `grid_invalid` lists every one, so
   * the editor can show them all); null when the error carries none.
   */
  readonly issues: Issue[] | null;
  /**
   * Which request fields were wrong, from a 422 `validation_error` (Part 2 §5.2): each with its
   * location (`["body", "config", "total_usd"]`) and pydantic's message. null when none.
   */
  readonly fields: ApiFieldError[] | null;
  /**
   * Phase 4: every reason behind a refusal, one sentence each (a 409 `grid_cannot_start`,
   * `paper_reset_refused`, an arm refusal). null when the error carries none.
   */
  readonly reasons: string[] | null;

  constructor(
    status: number,
    code: string,
    message: string,
    retryAfter?: number,
    issues: Issue[] | null = null,
    fields: ApiFieldError[] | null = null,
    reasons: string[] | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
    this.issues = issues;
    this.fields = fields;
    this.reasons = reasons;
  }
}

/** The envelope's `reasons` when it is a list of strings; anything else is ignored. */
function readReasons(value: unknown): string[] | null {
  if (!Array.isArray(value)) return null;
  const list = value as unknown[];
  return list.every((item) => typeof item === "string") ? (list as string[]) : null;
}

/** The envelope's `fields` when it is a well-formed list; anything else is ignored. */
function readFields(value: unknown): ApiFieldError[] | null {
  if (!Array.isArray(value)) return null;
  const fields: ApiFieldError[] = [];
  for (const item of value as unknown[]) {
    if (typeof item !== "object" || item === null) return null;
    const { loc, msg } = item as { loc?: unknown; msg?: unknown };
    if (!Array.isArray(loc) || typeof msg !== "string") return null;
    if (!loc.every((part) => typeof part === "string" || typeof part === "number")) return null;
    fields.push({ loc: loc as (string | number)[], msg });
  }
  return fields;
}

/** Code used when fetch itself fails (engine or proxy unreachable, offline). Status is 0. */
export const NETWORK_ERROR_CODE = "network_error";

// ---------------------------------------------------------------------------------------------
// "Signed out" hook. The app registers a handler once (see App.tsx) that clears cached data,
// stops the WebSocket feed and sends the user to /login. Keeping it as a registered callback
// means this module does not need to import React, the router or the feed.
// ---------------------------------------------------------------------------------------------

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

/** Called on any 401 (and by the WS feed on close code 4401). Safe to call when none is set. */
export function notifyUnauthorized(): void {
  unauthorizedHandler?.();
}

// ---------------------------------------------------------------------------------------------

export interface ApiRequestInit extends Omit<RequestInit, "body"> {
  /** A value to send as a JSON body. Sets Content-Type: application/json. */
  json?: unknown;
  body?: BodyInit | null;
  /**
   * Treat a 401 as a plain answer ("not signed in") instead of "the session just ended": throw
   * the ApiError as usual but do not call notifyUnauthorized. For checks where signed out is an
   * expected result, e.g. the login page asking whether a session already exists. Without this,
   * the app-wide handler would clear every cached query on each such check.
   */
  skipUnauthorizedHook?: boolean;
}

const LOGIN_PATH = "/api/auth/login";

/**
 * Fetch a JSON endpoint of the engine.
 * - 2xx with a body resolves to the parsed JSON; 204 resolves to undefined.
 * - Anything else throws ApiError with the envelope's code and message.
 */
export async function apiFetch<T>(path: string, init: ApiRequestInit = {}): Promise<T> {
  const { json, headers: extraHeaders, skipUnauthorizedHook = false, ...rest } = init;
  const headers = new Headers(extraHeaders);
  headers.set("Accept", "application/json");

  let body = rest.body;
  if (json !== undefined) {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify(json);
  }

  let response: Response;
  try {
    response = await fetch(path, {
      ...rest,
      body,
      headers,
      // Send the session cookie, but only to our own origin.
      credentials: "same-origin",
    });
  } catch (err) {
    // An abort is a deliberate cancel (React Query does this), not a network failure.
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, NETWORK_ERROR_CODE, "Cannot reach the engine.");
  }

  if (response.ok) {
    if (response.status === 204) return undefined as T;
    const text = await response.text();
    return (text ? JSON.parse(text) : undefined) as T;
  }

  const error = await toApiError(response);
  const method = (rest.method ?? "GET").toUpperCase();
  // A 401 from the login form just means "wrong password"; everywhere else it means the
  // session is gone, so the whole app should go back to the login page.
  if (
    error.status === 401 &&
    !skipUnauthorizedHook &&
    !(method === "POST" && path === LOGIN_PATH)
  ) {
    notifyUnauthorized();
  }
  throw error;
}

async function toApiError(response: Response): Promise<ApiError> {
  const retryAfter = parseRetryAfter(response.headers.get("Retry-After"));
  try {
    const parsed = (await response.json()) as Partial<ApiErrorBody>;
    const err = parsed.error;
    if (err && typeof err.code === "string" && typeof err.message === "string") {
      // Only a real list counts; anything else from a misbehaving proxy is ignored.
      const issues = Array.isArray(err.issues) ? err.issues : null;
      return new ApiError(
        response.status,
        err.code,
        err.message,
        retryAfter ?? err.retry_after,
        issues,
        readFields(err.fields),
        readReasons(err.reasons),
      );
    }
  } catch {
    // Not JSON (for example a proxy error page). Fall through to the generic error below.
  }
  const message = response.statusText || `HTTP ${response.status}`;
  return new ApiError(response.status, "http_error", message, retryAfter);
}

function parseRetryAfter(value: string | null): number | undefined {
  if (value === null || value.trim() === "") return undefined;
  const seconds = Number(value);
  return Number.isFinite(seconds) && seconds >= 0 ? Math.ceil(seconds) : undefined;
}
