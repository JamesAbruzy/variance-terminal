import { afterEach, describe, expect, it, vi } from "vitest";
import { errorResponse, jsonResponse, mockFetch, noContent } from "../test/fixtures";
import { ApiError, NETWORK_ERROR_CODE, apiFetch, setUnauthorizedHandler } from "./client";
import { shouldRetry } from "./queries";

afterEach(() => setUnauthorizedHandler(null));

async function catchError(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise;
  } catch (err) {
    if (err instanceof ApiError) return err;
    throw err;
  }
  throw new Error("expected the request to fail");
}

describe("apiFetch", () => {
  it("parses JSON and always sends Accept and same-origin credentials", async () => {
    const fetchMock = mockFetch({
      "GET /api/health": () => jsonResponse(200, { status: "ok", version: "0.1.0" }),
    });
    await expect(apiFetch("/api/health")).resolves.toEqual({ status: "ok", version: "0.1.0" });

    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/api/health");
    expect(init?.credentials).toBe("same-origin");
    expect(new Headers(init?.headers).get("Accept")).toBe("application/json");
    expect(new Headers(init?.headers).get("Content-Type")).toBeNull(); // no body, no content type
  });

  it("resolves a 204 to undefined", async () => {
    mockFetch({ "POST /api/auth/logout": () => noContent() });
    await expect(apiFetch("/api/auth/logout", { method: "POST" })).resolves.toBeUndefined();
  });

  it("turns the error envelope into an ApiError, with Retry-After", async () => {
    mockFetch({
      "POST /api/auth/login": () =>
        errorResponse(429, "too_many_attempts", "Too many failed sign-in attempts.", {
          "Retry-After": "17",
        }),
    });
    const err = await catchError(
      apiFetch("/api/auth/login", { method: "POST", json: { password: "x" } }),
    );
    expect(err).toMatchObject({ status: 429, code: "too_many_attempts", retryAfter: 17 });
    expect(err.message).toBe("Too many failed sign-in attempts.");
    expect(err.issues).toBeNull(); // no grid issues in this envelope
  });

  it("keeps the grid issues of a 422 grid_invalid envelope (Phase 3 §9.5)", async () => {
    const issue = {
      code: "rung_below_min_notional",
      severity: "error",
      field: "capital",
      rung: 0,
      message: "Rung 1 at 104.15 would be a $4.16 order, below the minimum order value of $10.",
    };
    mockFetch({
      "POST /api/grids": () =>
        jsonResponse(422, {
          error: {
            code: "grid_invalid",
            message: `This grid cannot be saved: ${issue.message}`,
            issues: [issue],
          },
        }),
    });
    const err = await catchError(apiFetch("/api/grids", { method: "POST", json: {} }));
    expect(err).toMatchObject({ status: 422, code: "grid_invalid" });
    expect(err.issues).toEqual([issue]);
    expect(err.fields).toBeNull();
  });

  it("keeps the fields of a 422 validation_error envelope", async () => {
    const fields = [
      { loc: ["body", "config", "total_usd"], msg: "Value error, decimal out of range" },
      { loc: ["body", "config", "signals", "indicators", 0, "ema", "fast"], msg: "too small" },
    ];
    mockFetch({
      "POST /api/grids": () =>
        jsonResponse(422, {
          error: { code: "validation_error", message: "Invalid request.", fields },
        }),
    });
    const err = await catchError(apiFetch("/api/grids", { method: "POST", json: {} }));
    expect(err).toMatchObject({ status: 422, code: "validation_error" });
    expect(err.fields).toEqual(fields);
  });

  it.each([
    ["not a list", "oops"],
    ["an item without loc", [{ msg: "x" }]],
    ["a loc that is not a list", [{ loc: "total_usd", msg: "x" }]],
    ["a loc part that is neither text nor a number", [{ loc: ["body", null], msg: "x" }]],
    ["a message that is not text", [{ loc: ["body"], msg: 5 }]],
  ])("ignores fields that are %s", async (_name, fields) => {
    mockFetch({
      "POST /api/grids": () =>
        jsonResponse(422, {
          error: { code: "validation_error", message: "Invalid request.", fields },
        }),
    });
    const err = await catchError(apiFetch("/api/grids", { method: "POST", json: {} }));
    expect(err.fields).toBeNull();
  });

  it("keeps the reasons of a Phase 4 refusal (409 grid_cannot_start, paper_reset_refused)", async () => {
    const reasons = ["The engine must be DISARMED.", "Switch every grid off first."];
    mockFetch({
      "POST /api/paper/reset": () =>
        jsonResponse(409, {
          error: { code: "paper_reset_refused", message: "Cannot reset now.", reasons },
        }),
    });
    const err = await catchError(apiFetch("/api/paper/reset", { method: "POST", json: {} }));
    expect(err).toMatchObject({ status: 409, code: "paper_reset_refused" });
    expect(err.reasons).toEqual(reasons);
  });

  it.each([
    ["missing", undefined],
    ["not a list", "The engine must be DISARMED."],
    ["a list with something that is not text", ["ok", 5]],
  ])("ignores reasons that are %s", async (_name, reasons) => {
    mockFetch({
      "POST /api/engine/arm": () =>
        jsonResponse(409, { error: { code: "engine_busy", message: "Busy.", reasons } }),
    });
    const err = await catchError(apiFetch("/api/engine/arm", { method: "POST", json: {} }));
    expect(err.reasons).toBeNull();
  });

  it("uses http_error and the status text when the body is not an envelope", async () => {
    mockFetch({
      "GET /api/venues": () =>
        new Response("<html>Bad Gateway</html>", { status: 502, statusText: "Bad Gateway" }),
    });
    const err = await catchError(apiFetch("/api/venues"));
    expect(err).toMatchObject({ status: 502, code: "http_error", message: "Bad Gateway" });
  });

  it("reports a network failure as status 0 / network_error", async () => {
    mockFetch({ "GET /api/venues": () => Promise.reject(new TypeError("Failed to fetch")) });
    const err = await catchError(apiFetch("/api/venues"));
    expect(err).toMatchObject({ status: 0, code: NETWORK_ERROR_CODE });
  });

  it("calls the signed-out hook on a 401 from any route except the login form", async () => {
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);
    mockFetch({
      "GET /api/system/status": () =>
        errorResponse(401, "not_authenticated", "Not signed in or session expired."),
      "POST /api/auth/login": () => errorResponse(401, "invalid_password", "Wrong password."),
    });

    await catchError(apiFetch("/api/auth/login", { method: "POST", json: { password: "x" } }));
    expect(onUnauthorized).not.toHaveBeenCalled();

    const err = await catchError(apiFetch("/api/system/status"));
    expect(err.code).toBe("not_authenticated");
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("skipUnauthorizedHook: a 401 is only an error, and the option never reaches fetch", async () => {
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);
    const fetchMock = mockFetch({
      "GET /api/auth/me": () =>
        errorResponse(401, "not_authenticated", "Not signed in or session expired."),
    });

    const err = await catchError(apiFetch("/api/auth/me", { skipUnauthorizedHook: true }));
    expect(err).toMatchObject({ status: 401, code: "not_authenticated" });
    expect(onUnauthorized).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls[0]![1]).not.toHaveProperty("skipUnauthorizedHook");
  });
});

describe("shouldRetry", () => {
  it("never retries a 4xx", () => {
    expect(shouldRetry(0, new ApiError(401, "not_authenticated", "x"))).toBe(false);
    expect(shouldRetry(0, new ApiError(404, "not_found", "x"))).toBe(false);
  });

  it("retries other failures at most twice", () => {
    const err = new ApiError(500, "internal_error", "x");
    expect(shouldRetry(0, err)).toBe(true);
    expect(shouldRetry(1, err)).toBe(true);
    expect(shouldRetry(2, err)).toBe(false);
    expect(shouldRetry(0, new ApiError(0, NETWORK_ERROR_CODE, "x"))).toBe(true);
  });
});
