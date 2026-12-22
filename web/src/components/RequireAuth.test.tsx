import { act, screen } from "@testing-library/react";
import { Route, Routes } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { errorResponse, jsonResponse, ME, mockFetch } from "../test/fixtures";
import { LocationProbe } from "../test/LocationProbe";
import { renderWithProviders } from "../test/render";
import { AUTH_RETRY_MS, RequireAuth } from "./RequireAuth";

/** An empty 502, like Vite's proxy or nginx send while the engine is down. */
const proxy502 = () => new Response(null, { status: 502, statusText: "Bad Gateway" });

function renderAt(route: string) {
  return renderWithProviders(
    <Routes>
      <Route path="/login" element={<LocationProbe />} />
      <Route
        path="*"
        element={
          <RequireAuth>
            <div>protected content</div>
          </RequireAuth>
        }
      />
    </Routes>,
    { route },
  );
}

describe("RequireAuth", () => {
  it("redirects to /login?next=<current path> on a 401", async () => {
    mockFetch({
      "GET /api/auth/me": () =>
        errorResponse(401, "not_authenticated", "Not signed in or session expired."),
    });
    renderAt("/system?view=venues");

    expect(await screen.findByTestId("location")).toHaveTextContent(
      "/login?next=%2Fsystem%3Fview%3Dvenues",
    );
    expect(screen.queryByText("protected content")).not.toBeInTheDocument();
  });

  it("shows a loading line, then the page, for a signed-in operator", async () => {
    mockFetch({ "GET /api/auth/me": () => jsonResponse(200, ME) });
    renderAt("/grids");

    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(await screen.findByText("protected content")).toBeInTheDocument();
  });

  it("says the engine is unreachable (instead of redirecting) on network errors", async () => {
    mockFetch({
      "GET /api/auth/me": () => Promise.reject(new TypeError("Failed to fetch")),
    });
    renderAt("/grids");

    expect(await screen.findByText("Cannot reach the engine.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByTestId("location")).not.toBeInTheDocument();
  });

  it("explains a proxy 502 in plain words, never the raw 'Bad Gateway'", async () => {
    // What Vite / nginx answer while the engine is down: an empty 502.
    mockFetch({ "GET /api/auth/me": () => proxy502() });
    renderAt("/grids");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Cannot reach the engine.");
    expect(alert).toHaveTextContent(
      "Is the engine running? This page retries on its own every 5 s.",
    );
    expect(alert).not.toHaveTextContent("Bad Gateway");
  });

  it("says the engine reported a problem (not 'cannot reach') for the engine's own 503", async () => {
    const message =
      "The engine cannot use its database: check DATABASE_URL and run the migrations.";
    mockFetch({
      "GET /api/auth/me": () => errorResponse(503, "database_unavailable", message),
    });
    renderAt("/grids");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The engine reported a problem.");
    expect(alert).toHaveTextContent(message);
    expect(alert).not.toHaveTextContent("Cannot reach the engine.");
  });

  it("retries on its own every 5 s and shows the page once the engine is back", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let answer: () => Promise<Response> = () => Promise.resolve(proxy502());
    const fetchMock = mockFetch({ "GET /api/auth/me": () => answer() });
    renderAt("/grids");
    expect(await screen.findByText("Cannot reach the engine.")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // The next answer hangs until we release it: the error screen must stay up meanwhile (no
    // "Loading…" flash, and the alert is not re-announced).
    let release: (r: Response) => void = () => {};
    answer = () => new Promise<Response>((resolve) => (release = resolve));
    await act(() => vi.advanceTimersByTimeAsync(AUTH_RETRY_MS));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("alert")).toHaveTextContent("Cannot reach the engine.");
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();

    // The engine is back: no click on Retry needed.
    await act(async () => release(jsonResponse(200, ME)));
    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    // Signed in now: the automatic retries stop.
    await act(() => vi.advanceTimersByTimeAsync(3 * AUTH_RETRY_MS));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
