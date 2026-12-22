import { beforeEach, describe, expect, it } from "vitest";
import type { WsGridsRuntime } from "../api/types";
import { makeGridsRuntimeMessage, makeRunningRuntime, makeRuntime } from "../test/fixtures";
import { applyGridsRuntime, resetEngineStore, useEngineStore } from "./engine";

describe("engine store (grids_runtime)", () => {
  beforeEach(() => resetEngineStore());

  it("starts empty", () => {
    expect(useEngineStore.getState().gridsRuntime).toBeNull();
  });

  it("keeps the latest message as a whole: a grid missing from it was deleted", () => {
    applyGridsRuntime(
      makeGridsRuntimeMessage([
        { id: 1, enabled: true, runtime: makeRunningRuntime() },
        { id: 2, enabled: false, runtime: makeRuntime() },
      ]),
      1000,
    );
    expect(Object.keys(useEngineStore.getState().gridsRuntime!.byId)).toEqual(["1", "2"]);

    applyGridsRuntime(
      makeGridsRuntimeMessage([{ id: 2, enabled: true, runtime: makeRunningRuntime() }]),
      2000,
    );
    const snapshot = useEngineStore.getState().gridsRuntime!;
    expect(snapshot.receivedAt).toBe(2000);
    expect(Object.keys(snapshot.byId)).toEqual(["2"]);
    expect(snapshot.byId[2]!.enabled).toBe(true);
  });

  it("skips entries that are not well formed, and messages without a grid list", () => {
    const msg = {
      type: "grids_runtime",
      server_time: "2026-10-11T12:00:00.000Z",
      grids: [
        { id: 1, enabled: true, status: "running", runtime: makeRunningRuntime() },
        { id: "2", enabled: true, status: "running", runtime: makeRunningRuntime() },
        { id: 3, enabled: true, status: "running", runtime: null },
        null,
      ],
    } as unknown as WsGridsRuntime;
    applyGridsRuntime(msg, 1000);
    expect(Object.keys(useEngineStore.getState().gridsRuntime!.byId)).toEqual(["1"]);

    applyGridsRuntime({ type: "grids_runtime", server_time: "x" } as unknown as WsGridsRuntime, 5);
    // Unchanged: a message without a list is ignored, not read as "every grid deleted".
    expect(useEngineStore.getState().gridsRuntime!.receivedAt).toBe(1000);
  });

  it("reset forgets everything", () => {
    applyGridsRuntime(makeGridsRuntimeMessage([]), 1000);
    resetEngineStore();
    expect(useEngineStore.getState().gridsRuntime).toBeNull();
  });
});
