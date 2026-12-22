import { useEffect, useState, type ReactNode } from "react";
import { Navigate, useLocation } from "react-router";
import { ApiError } from "../api/client";
import { useMe } from "../api/queries";
import { isEngineReportedError, isEngineUnreachable } from "../lib/apiErrorText";
import { loginPathFor } from "../lib/redirect";
import { Button } from "./ui/Button";

/** How often the error screen asks the engine again on its own. */
export const AUTH_RETRY_MS = 5000;

/**
 * Headline + detail for the error screen. A beginner must be pointed at the right thing: the
 * engine being down is not the same as the engine being up but reporting a problem (e.g. its
 * database is unavailable), and a proxy's raw "Bad Gateway" means nothing to them.
 */
function describeError(error: unknown): { headline: string; detail: string } {
  if (isEngineUnreachable(error)) {
    return {
      headline: "Cannot reach the engine.",
      detail: `Is the engine running? This page retries on its own every ${AUTH_RETRY_MS / 1000} s.`,
    };
  }
  if (isEngineReportedError(error)) {
    return { headline: "The engine reported a problem.", detail: error.message };
  }
  return {
    headline: "Unexpected error.",
    detail: error instanceof Error ? error.message : String(error),
  };
}

/** Renders its children only for a signed-in operator; otherwise sends them to /login. */
export function RequireAuth({ children }: { children: ReactNode }) {
  const me = useMe();
  const { refetch } = me;
  const location = useLocation();
  const unauthorized = me.error instanceof ApiError && me.error.status === 401;

  // The error screen is for "no usable answer" (a 401 redirects instead). React Query clears
  // `error` while it asks again (with no data yet the query goes back to "pending"), so remember
  // the last failure: the screen then stays up during retries instead of flashing "Loading…"
  // every 5 s. (Setting state during render behind a "did it change?" check is React's
  // documented way to keep a value derived from changing input.)
  const [lastFailure, setLastFailure] = useState<unknown>(null);
  let failure: unknown = lastFailure;
  if (me.data || unauthorized) failure = null;
  else if (me.isError) failure = me.error;
  if (failure !== lastFailure) setLastFailure(failure);
  const failing = failure !== null;

  // While the error screen is up, keep asking, so the app comes back by itself once the engine
  // is back (e.g. after `docker compose restart engine`) without anyone clicking Retry.
  useEffect(() => {
    if (!failing) return;
    const id = window.setInterval(() => void refetch(), AUTH_RETRY_MS);
    return () => window.clearInterval(id);
  }, [failing, refetch]);

  // Wait for an in-flight re-check before redirecting, so a stale 401 from before signing in
  // cannot bounce the user straight back to the login page.
  if (unauthorized && !me.isFetching) {
    return <Navigate to={loginPathFor(location.pathname + location.search)} replace />;
  }
  if (me.data && !unauthorized) return <>{children}</>;

  if (failing) {
    const { headline, detail } = describeError(failure);
    // The screen stays up during the automatic retries: no flash of "Loading…" every 5 s, and
    // the alert is not removed and re-added (screen readers would announce it every time).
    // Retry stays enabled so keyboard focus is never dropped by a button turning disabled.
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2">
        <div role="alert" className="flex flex-col items-center gap-1 text-center">
          <div className="font-medium">{headline}</div>
          <div className="max-w-md text-muted">{detail}</div>
        </div>
        <Button onClick={() => void refetch()}>Retry</Button>
      </div>
    );
  }

  return (
    <div className="flex h-full items-center justify-center text-muted" role="status">
      Loading…
    </div>
  );
}
