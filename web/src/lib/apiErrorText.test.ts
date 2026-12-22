import { describe, expect, it } from "vitest";
import { ApiError, NETWORK_ERROR_CODE } from "../api/client";
import { isEngineReportedError, isEngineUnreachable } from "./apiErrorText";

const network = new ApiError(0, NETWORK_ERROR_CODE, "Cannot reach the engine.");
const proxy502 = new ApiError(502, "http_error", "Bad Gateway");
const proxy504 = new ApiError(504, "http_error", "Gateway Timeout");
const engine503 = new ApiError(503, "database_unavailable", "The engine cannot use its database.");
const notFound = new ApiError(404, "http_error", "Not Found");

describe("isEngineUnreachable", () => {
  it("is true for a failed fetch and for a bare proxy 5xx", () => {
    expect(isEngineUnreachable(network)).toBe(true);
    expect(isEngineUnreachable(proxy502)).toBe(true);
    expect(isEngineUnreachable(proxy504)).toBe(true);
  });

  it("is false for the engine's own errors, 4xx and non-API errors", () => {
    expect(isEngineUnreachable(engine503)).toBe(false);
    expect(isEngineUnreachable(notFound)).toBe(false);
    expect(isEngineUnreachable(new Error("boom"))).toBe(false);
    expect(isEngineUnreachable(undefined)).toBe(false);
  });
});

describe("isEngineReportedError", () => {
  it("is true only when the engine sent its error envelope", () => {
    expect(isEngineReportedError(engine503)).toBe(true);
    expect(isEngineReportedError(network)).toBe(false);
    expect(isEngineReportedError(proxy502)).toBe(false);
    expect(isEngineReportedError(new Error("boom"))).toBe(false);
  });
});
