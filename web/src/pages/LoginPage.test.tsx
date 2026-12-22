import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes, type InitialEntry } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setUnauthorizedHandler } from "../api/client";
import { SESSION_ENDED_STATE } from "../lib/redirect";
import { ME, errorResponse, jsonResponse, mockFetch, noContent } from "../test/fixtures";
import { LocationProbe } from "../test/LocationProbe";
import { renderWithProviders } from "../test/render";
import { LoginPage, SESSION_ENDED_NOTICE, SIGNED_IN_CHECK_GRACE_MS } from "./LoginPage";

type FakeEngine = Parameters<typeof mockFetch>[0];
type FetchMock = ReturnType<typeof mockFetch>;

/** GET /api/auth/me for a visitor without a session (what the real engine answers). */
const SIGNED_OUT: FakeEngine = {
  "GET /api/auth/me": () =>
    errorResponse(401, "not_authenticated", "Not signed in or session expired."),
};

const SIGNED_IN: FakeEngine = { "GET /api/auth/me": () => jsonResponse(200, ME) };

/**
 * Render /login against a fake engine. By default nobody is signed in, so the page's
 * "already signed in?" check gets a 401 and the form appears.
 */
function renderLogin(route: InitialEntry = "/login", engine: FakeEngine = {}) {
  const fetchMock = mockFetch({ ...SIGNED_OUT, ...engine });
  const result = renderWithProviders(
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="*" element={<LocationProbe />} />
    </Routes>,
    { route },
  );
  return { fetchMock, ...result };
}

/** The `init` of every call to "METHOD /path" so far. */
function callsTo(fetchMock: FetchMock, method: string, path: string) {
  return fetchMock.mock.calls
    .filter(([url, init]) => url === path && (init?.method ?? "GET").toUpperCase() === method)
    .map(([, init]) => init);
}

async function submit(password = "correct horse battery") {
  const user = userEvent.setup();
  // The form appears once the "already signed in?" check has answered.
  await user.type(await screen.findByLabelText("Password"), password);
  await user.click(screen.getByRole("button", { name: "Sign in" }));
}

afterEach(() => setUnauthorizedHandler(null));

describe("LoginPage", () => {
  it("renders the TERMINAL card with a focused password field", async () => {
    renderLogin();
    expect(screen.getByText("TERMINAL")).toBeInTheDocument();
    const input = await screen.findByLabelText("Password");
    expect(input).toHaveAttribute("type", "password");
    expect(input).toHaveAttribute("autocomplete", "current-password");
    expect(input).toHaveFocus();
    // Its border is the only thing that shows where the field is: the 3:1 input-border token.
    expect(input).toHaveClass("border-input-border");
    expect(screen.getByRole("button", { name: "Sign in" })).toBeDisabled(); // empty password
    expect(document.title).toBe("Sign in · Terminal");
  });

  it("explains why the user is here when their session ended", () => {
    renderLogin({ pathname: "/login", search: "?next=%2Fgrids", state: SESSION_ENDED_STATE });
    expect(screen.getByRole("status")).toHaveTextContent(SESSION_ENDED_NOTICE);
    expect(screen.getByLabelText("Password")).toHaveAccessibleDescription(SESSION_ENDED_NOTICE);
  });

  it("shows no 'session ended' notice on a normal visit", async () => {
    renderLogin("/login?next=%2Fgrids");
    expect(await screen.findByLabelText("Password")).not.toHaveAttribute("aria-describedby");
    expect(screen.queryByText(SESSION_ENDED_NOTICE)).not.toBeInTheDocument();
  });

  it("replaces the notice with the error once a sign-in attempt fails", async () => {
    renderLogin(
      { pathname: "/login", state: SESSION_ENDED_STATE },
      { "POST /api/auth/login": () => errorResponse(401, "invalid_password", "Wrong password.") },
    );
    await submit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Wrong password.");
    expect(screen.queryByText(SESSION_ENDED_NOTICE)).not.toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toHaveAccessibleDescription("Wrong password.");
  });

  it("401 -> Wrong password.", async () => {
    renderLogin("/login", {
      "POST /api/auth/login": () => errorResponse(401, "invalid_password", "Wrong password."),
    });
    await submit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Wrong password.");
  });

  it("429 -> Too many attempts with the Retry-After seconds", async () => {
    renderLogin("/login", {
      "POST /api/auth/login": () =>
        errorResponse(
          429,
          "too_many_attempts",
          "Too many failed sign-in attempts. Try again in 42 seconds.",
          { "Retry-After": "42" },
        ),
    });
    await submit();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Too many attempts. Try again in 42 s.",
    );
  });

  it("503 -> shows the server's message", async () => {
    // Verbatim MSG_PASSWORD_NOT_CONFIGURED from engine/app/core/errors.py.
    const message =
      'Operator password is not configured. Run the hash-password command (README, "Troubleshooting sign-in") and set OPERATOR_PASSWORD_HASH.';
    renderLogin("/login", {
      "POST /api/auth/login": () => errorResponse(503, "operator_password_not_configured", message),
    });
    await submit();
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
  });

  it("network failure -> Cannot reach the engine.", async () => {
    renderLogin("/login", {
      "POST /api/auth/login": () => Promise.reject(new TypeError("Failed to fetch")),
    });
    await submit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Cannot reach the engine.");
  });

  it("bare proxy 502 -> Cannot reach the engine. (not 'Bad Gateway')", async () => {
    renderLogin("/login", {
      "POST /api/auth/login": () => new Response(null, { status: 502, statusText: "Bad Gateway" }),
    });
    await submit();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Cannot reach the engine.");
    expect(alert).not.toHaveTextContent("Bad Gateway");
  });

  it("sends the password as JSON and goes to a safe ?next= on success", async () => {
    const { fetchMock } = renderLogin("/login?next=%2Fsystem", {
      "POST /api/auth/login": () => noContent(),
    });
    await submit("my long password");

    expect(await screen.findByTestId("location")).toHaveTextContent("/system");
    const [init] = callsTo(fetchMock, "POST", "/api/auth/login");
    expect(init?.body).toBe(JSON.stringify({ password: "my long password" }));
    expect(new Headers(init?.headers).get("Content-Type")).toBe("application/json");
    expect(init?.credentials).toBe("same-origin");
  });

  it("with a real engine (/me turns 200 after sign-in) still lands exactly on ?next=", async () => {
    // Signing in refreshes every query, so the page's own check also sees the new session and
    // redirects. Both routes must agree on the destination.
    let signedIn = false;
    renderLogin("/login?next=%2Fsystem", {
      "GET /api/auth/me": () =>
        signedIn
          ? jsonResponse(200, ME)
          : errorResponse(401, "not_authenticated", "Not signed in or session expired."),
      "POST /api/auth/login": () => {
        signedIn = true;
        return noContent();
      },
    });
    await submit();
    expect(await screen.findByTestId("location")).toHaveTextContent(/^\/system$/);
  });

  it("ignores an off-site ?next= and goes to /grids", async () => {
    renderLogin("/login?next=%2F%2Fevil.example", { "POST /api/auth/login": () => noContent() });
    await submit();
    expect(await screen.findByTestId("location")).toHaveTextContent("/grids");
  });
});

describe("LoginPage when a session may already exist", () => {
  it("signed in: goes straight to the validated ?next=, no password, no second session", async () => {
    const { fetchMock } = renderLogin("/login?next=%2Fsystem", SIGNED_IN);
    expect(await screen.findByTestId("location")).toHaveTextContent("/system");
    expect(callsTo(fetchMock, "POST", "/api/auth/login")).toHaveLength(0);
  });

  it("signed in with an off-site ?next=: goes to /grids, never off the site", async () => {
    renderLogin("/login?next=%2F%2Fevil.example", SIGNED_IN);
    expect(await screen.findByTestId("location")).toHaveTextContent("/grids");
  });

  it("not signed in: shows the form without firing the app-wide signed-out handler", async () => {
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);
    const { fetchMock } = renderLogin("/login?next=%2Fgrids");

    expect(await screen.findByLabelText("Password")).toBeInTheDocument();
    // A 401 here is the expected "no", not "your session ended": nothing is cleared or
    // redirected, and the engine is asked once, not in a loop.
    expect(onUnauthorized).not.toHaveBeenCalled();
    expect(callsTo(fetchMock, "GET", "/api/auth/me")).toHaveLength(1);
    expect(screen.queryByTestId("location")).not.toBeInTheDocument();
  });

  it("engine unreachable: shows the form (signing in then reports the real error)", async () => {
    renderLogin("/login", {
      "GET /api/auth/me": () => Promise.reject(new TypeError("Failed to fetch")),
    });
    expect(await screen.findByLabelText("Password")).toBeInTheDocument();
  });

  it("shows 'Checking sign-in…' instead of flashing the form while the check runs", () => {
    renderLogin("/login", { "GET /api/auth/me": () => new Promise<Response>(() => {}) });
    expect(screen.getByRole("status")).toHaveTextContent("Checking sign-in…");
    expect(screen.getByText("TERMINAL")).toBeInTheDocument();
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
    expect(document.title).toBe("Sign in · Terminal");
  });

  it("shows the form anyway if the check hangs", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderLogin("/login", { "GET /api/auth/me": () => new Promise<Response>(() => {}) });
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();

    await act(() => vi.advanceTimersByTimeAsync(SIGNED_IN_CHECK_GRACE_MS));
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
  });

  it("does not ask when it was sent here because the session ended", () => {
    const { fetchMock } = renderLogin({ pathname: "/login", state: SESSION_ENDED_STATE });
    // The form is there at once and /api/auth/me is never called, so no redirect loop is
    // possible even if the engine answered /me with 200 while other calls got 401.
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    expect(callsTo(fetchMock, "GET", "/api/auth/me")).toHaveLength(0);
  });
});
