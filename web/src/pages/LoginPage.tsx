import { useEffect, useId, useState, type FormEvent } from "react";
import { Navigate, useLocation, useNavigate, useSearchParams } from "react-router";
import { ApiError } from "../api/client";
import { useLogin, useSignedInCheck } from "../api/queries";
import { Button } from "../components/ui/Button";
import { isEngineUnreachable } from "../lib/apiErrorText";
import { pageTitle } from "../lib/pageTitle";
import { isSessionEndedState, safeNextPath } from "../lib/redirect";

/** Turn a failed login into the one-line message shown under the form. */
function loginErrorMessage(error: unknown): string {
  if (!(error instanceof ApiError)) return "Unexpected error. Try again.";
  // Network failure, or a bare 5xx from the proxy in front of the engine: the engine is down.
  if (isEngineUnreachable(error)) return "Cannot reach the engine.";
  if (error.status === 401) return "Wrong password.";
  if (error.status === 429) {
    const seconds = error.retryAfter ?? 60;
    return `Too many attempts. Try again in ${seconds} s.`;
  }
  // Anything else came from the engine itself (e.g. a 503 explaining that no password hash is
  // set): its message says what is wrong, so show it.
  return error.message;
}

export const SESSION_ENDED_NOTICE =
  "Your session ended (expired or revoked). The engine was not affected. Sign in again.";

/**
 * How long the page waits for its "already signed in?" check before showing the form anyway.
 * The check normally answers in milliseconds; this only matters if the engine hangs, and then
 * the operator must still be able to try signing in (and see the real error) instead of
 * staring at "Checking sign-in…".
 */
export const SIGNED_IN_CHECK_GRACE_MS = 3000;

const CARD_CLASSES =
  "flex w-full max-w-[300px] flex-col gap-3 rounded border border-border bg-bg p-4";

export function LoginPage() {
  const [password, setPassword] = useState("");
  const login = useLogin();
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams] = useSearchParams();
  const passwordId = useId();
  const errorId = useId();
  const noticeId = useId();
  const nextPath = safeNextPath(searchParams.get("next"));

  // Set by App's UnauthorizedBridge only when a real session was cut off, so a first visit (or a
  // manual log out) never sees it. Without it, a beginner bounced here cannot tell whether they
  // were signed out, the engine restarted, or something broke.
  const sessionEnded = isSessionEndedState(location.state);

  // Already signed in (a bookmarked /login, a second tab)? Then go straight to the app: asking
  // for the password again would start a second session, and the old one would stay valid on
  // the server until it timed out. Not asked when we were sent here because the session just
  // ended: the answer is known, and if the engine ever disagreed with itself (/me fine, another
  // call 401) asking would bounce the operator between the app and this page forever.
  const check = useSignedInCheck(!sessionEnded);
  const checking = !sessionEnded && check.isPending;
  const [gaveUpWaiting, setGaveUpWaiting] = useState(false);
  useEffect(() => {
    if (!checking) return;
    const id = window.setTimeout(() => setGaveUpWaiting(true), SIGNED_IN_CHECK_GRACE_MS);
    return () => window.clearTimeout(id);
  }, [checking]);

  const onSubmit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (!password || login.isPending) return;
    login.mutate(password, {
      onSuccess: () => {
        setPassword("");
        // Only same-site paths are honoured (open-redirect guard); default is Grid Trading.
        navigate(nextPath, { replace: true });
      },
    });
  };

  // Signed in already: same validated destination as after a successful sign-in.
  if (check.data) return <Navigate to={nextPath} replace />;

  const error = login.isError ? loginErrorMessage(login.error) : null;
  const showSessionEnded = !error && sessionEnded;
  const heading = (
    <h1 className="m-0 text-[11px] font-semibold tracking-[.12em] text-muted uppercase">
      TERMINAL
    </h1>
  );

  if (checking && !gaveUpWaiting) {
    // A muted line instead of the form while the check runs, so a signed-in operator never sees
    // a password form flash up before being sent on.
    return (
      <main className="flex h-full items-center justify-center bg-panel p-4">
        <title>{pageTitle("Sign in")}</title>
        <div className={CARD_CLASSES}>
          {heading}
          <p role="status" className="m-0 text-[12px] text-muted">
            Checking sign-in…
          </p>
        </div>
      </main>
    );
  }

  return (
    <main className="flex h-full items-center justify-center bg-panel p-4">
      <title>{pageTitle("Sign in")}</title>
      <form onSubmit={onSubmit} className={CARD_CLASSES} aria-label="Sign in">
        {heading}
        {showSessionEnded ? (
          <p id={noticeId} role="status" className="m-0 text-[12px] text-muted">
            {SESSION_ENDED_NOTICE}
          </p>
        ) : null}
        <div className="flex flex-col gap-1">
          <label
            htmlFor={passwordId}
            className="text-[11px] font-semibold tracking-[.06em] text-muted"
          >
            Password
          </label>
          <input
            id={passwordId}
            type="password"
            autoComplete="current-password"
            // The login page has one job, so putting the cursor in the field is expected here.
            autoFocus
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            aria-invalid={error ? true : undefined}
            // The field gets focus straight away, so link the error (or the "session ended"
            // notice) to it: a screen reader then reads it out together with the field.
            aria-describedby={error ? errorId : showSessionEnded ? noticeId : undefined}
            // border-input-border (not border-border): with no fill or placeholder, the border is
            // the only thing that shows where the field is, so it needs 3:1 contrast (WCAG
            // 1.4.11). The ring adds to the border colour change so keyboard focus is easy to see.
            className="h-7 rounded border border-input-border bg-bg px-2 outline-none focus:border-primary focus-visible:ring-1 focus-visible:ring-primary"
          />
        </div>
        {error ? (
          <div id={errorId} role="alert" className="text-[12px] text-danger">
            {error}
          </div>
        ) : null}
        <Button
          type="submit"
          variant="primary"
          disabled={!password || login.isPending}
          className="h-7 justify-center"
        >
          {login.isPending ? "Signing in…" : "Sign in"}
        </Button>
      </form>
    </main>
  );
}
