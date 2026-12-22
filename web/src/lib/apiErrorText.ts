// Shared reading of API errors, so the login form and the "signed in?" gate (RequireAuth) tell
// the same story about the same failure.

import { ApiError, NETWORK_ERROR_CODE } from "../api/client";

/**
 * True when the engine could not be reached at all: fetch itself failed (engine or tunnel down),
 * or the proxy in front of it (Vite in dev, nginx in compose) answered with a bare 5xx such as
 * "502 Bad Gateway". Those carry no engine error envelope, so their code is "http_error".
 *
 * False for errors the engine itself sent (they carry its envelope and a useful message, e.g.
 * 503 database_unavailable), and for anything that is not an ApiError.
 */
export function isEngineUnreachable(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  if (error.code === NETWORK_ERROR_CODE) return true;
  return error.status >= 500 && error.code === "http_error";
}

/** True when the engine itself answered with its JSON error envelope (code is not "http_error"). */
export function isEngineReportedError(error: unknown): error is ApiError {
  return (
    error instanceof ApiError && error.code !== NETWORK_ERROR_CODE && error.code !== "http_error"
  );
}
