import { describe, expect, it } from "vitest";
import { makeEngineControl } from "../test/fixtures";
import {
  LEASE_FALLBACK,
  NO_PAPER_ACCOUNTS_LIVE,
  NO_PAPER_ACCOUNTS_READING,
  NO_PAPER_ACCOUNTS_STARTUP,
  NO_PAPER_ACCOUNTS_UNKNOWN,
  RATE_BUDGET_TIP,
  SETTINGS_NEED_LEASE,
  accountLabel,
  clockUtc,
  controlKillReach,
  engineStateWord,
  haltedText,
  killPendingLines,
  killReach,
  leaseMessage,
  leaseNotHeld,
  noPaperAccountsText,
  parkBpsError,
  rateBudgetLines,
  rateBudgetTip,
  rearmThisStartText,
  restingAfterRestartText,
  restingFromBeforeRestart,
  usedByText,
  windowLabel,
} from "./engineUi";

describe("engineStateWord", () => {
  it("names every arm state, ARMED in the warning colour", () => {
    expect(engineStateWord("disarmed", "idle")).toEqual({ text: "DISARMED", tone: "plain" });
    expect(engineStateWord("arming", "idle")).toEqual({ text: "ARMING…", tone: "plain" });
    expect(engineStateWord("armed", "done")).toEqual({ text: "ARMED", tone: "warn" });
    expect(engineStateWord("disarming", null)).toEqual({ text: "DISARMING…", tone: "plain" });
  });

  it("a running kill switch wins over every arm state, in the danger colour", () => {
    for (const arm of ["disarmed", "armed", "arming", "disarming", null] as const) {
      expect(engineStateWord(arm, "running")).toEqual({ text: "KILLING…", tone: "danger" });
    }
  });

  it("unknown is unknown (null), never a guessed DISARMED", () => {
    expect(engineStateWord(null, null)).toBeNull();
    expect(engineStateWord(null, "idle")).toBeNull();
  });
});

describe("order budgets", () => {
  it("labels windows and accounts", () => {
    expect(windowLabel(60)).toBe("min");
    expect(windowLabel(10)).toBe("10 s");
    expect(accountLabel("hyperliquid", "main")).toBe("Hyperliquid main");
  });

  it("lists every window of every gate in the RATE BUDGET tip", () => {
    const budgets = makeEngineControl().rate_budgets;
    expect(rateBudgetLines(budgets)).toEqual([
      "Lighter main requests: 26/30 per min",
      "Lighter main single_cancels: 39/40 per min",
    ]);
    expect(rateBudgetTip(budgets)).toBe(
      `${RATE_BUDGET_TIP} Lighter main requests: 26/30 per min; Lighter main single_cancels: 39/40 per min.`,
    );
    expect(rateBudgetTip(undefined)).toBe(RATE_BUDGET_TIP);
    expect(rateBudgetTip([])).toBe(RATE_BUDGET_TIP);
    expect(usedByText(budgets[0]!.windows[0]!)).toBe("orders 2 · cancels 1 · reads 1");
  });
});

describe("killPendingLines", () => {
  it("names every account that is not done, with the engine's reason", () => {
    const control = makeEngineControl();
    control.kill.accounts = [
      {
        venue: "lighter",
        account: "main",
        state: "cancelling",
        open_orders: 1,
        in_flight: 0,
        unresolved: 1,
        last_error: null,
        reason: "1 order(s) with an unknown outcome",
      },
      {
        venue: "binance",
        account: "main",
        state: "done",
        open_orders: 0,
        in_flight: 0,
        unresolved: 0,
        last_error: null,
        reason: null,
      },
      {
        venue: "hyperliquid",
        account: "main",
        state: "error",
        open_orders: 2,
        in_flight: 0,
        unresolved: 0,
        last_error: "connection reset",
        reason: null,
      },
      {
        venue: "hyperliquid",
        account: "sub1",
        state: "cancelling",
        open_orders: 0,
        in_flight: 0,
        unresolved: 0,
        last_error: null,
        reason: null,
      },
    ];
    expect(killPendingLines(control)).toEqual([
      "Lighter main: 1 order(s) with an unknown outcome",
      "Hyperliquid main: connection reset",
      "Hyperliquid sub1: cancelling",
    ]);
    expect(killPendingLines(undefined)).toEqual([]);
  });
});

describe("re-arm after a restart", () => {
  it("says what this start did", () => {
    const base = { decided_at: "2026-10-11T12:00:41.000Z", checks: [] };
    expect(rearmThisStartText({ ...base, result: "off", reasons: [] })).toBe("This start: off");
    expect(rearmThisStartText({ ...base, result: "pending", reasons: [] })).toBe(
      "This start: checking…",
    );
    expect(rearmThisStartText({ ...base, result: "rearmed", reasons: [] })).toBe(
      "This start: re-armed at 12:00:41 UTC",
    );
    expect(
      rearmThisStartText({ ...base, result: "stayed_disarmed", reasons: ["One.", "Two."] }),
    ).toBe("This start: stayed disarmed: One.; Two.");
    expect(rearmThisStartText(null)).toBe("This start: checking…");
  });

  it("clockUtc shows a UTC time of day, — without one", () => {
    expect(clockUtc("2026-10-11T12:05:00.000Z")).toBe("12:05:00 UTC");
    expect(clockUtc(null)).toBe("—");
    expect(clockUtc("not a time")).toBe("—");
  });
});

describe("parkBpsError", () => {
  it.each(["0", "800", "12.5", "12.34", "10000", "10000.00", "9999"])("accepts %s", (text) =>
    expect(parkBpsError(text)).toBeNull(),
  );

  it.each([
    ["", "Enter a number of bps (0 turns parking off)."],
    ["   ", "Enter a number of bps (0 turns parking off)."],
    ["12.345", "Use a number of bps with at most 2 decimals, e.g. 800."],
    ["-1", "Use a number of bps with at most 2 decimals, e.g. 800."],
    ["1e3", "Use a number of bps with at most 2 decimals, e.g. 800."],
    [".5", "Use a number of bps with at most 2 decimals, e.g. 800."],
    ["5.", "Use a number of bps with at most 2 decimals, e.g. 800."],
    ["800 bps", "Use a number of bps with at most 2 decimals, e.g. 800."],
    ["10000.01", "At most 10000 bps."],
    ["99999", "At most 10000 bps."],
  ])("refuses %j", (text, message) => expect(parkBpsError(text)).toBe(message));
});

describe("the Grid Trading page's banners", () => {
  it("names a halted paper venue and its reason", () => {
    expect(haltedText("lighter", "database is locked")).toBe(
      "Paper Lighter is halted: database is locked. It reloads by itself; orders there are not matched meanwhile.",
    );
  });

  it("counts orders resting from before a restart, and says they can still fill while DISARMED", () => {
    // The paper venue keeps matching them whatever the arm state: bids can fill and build a
    // position while DISARMED, with no take-profit until the engine is armed (Phase 4 review).
    expect(restingAfterRestartText(3)).toBe(
      "3 orders are still resting from before the restart and can still fill. While DISARMED the engine places no take-profits or new bids; a stop loss only cancels the grid's orders, and selling waits until you arm. Arm to resume, or switch the grids off (or use the kill switch) to cancel them.",
    );
    expect(restingAfterRestartText(1)).toMatch(
      /^1 order is still resting from before the restart and can still fill\. /,
    );
  });

  it("only while DISARMED, no kill or disarm is cancelling, and orders are still open", () => {
    const boot = { ...makeEngineControl().boot, orders_from_previous_run: 3 };
    expect(restingFromBeforeRestart(makeEngineControl({ boot, open_orders: 3 }))).toBe(3);
    // Some were cancelled since (the grid was switched off): fewer still rest.
    expect(restingFromBeforeRestart(makeEngineControl({ boot, open_orders: 1 }))).toBe(1);
    // New orders after an arm are not "from before the restart".
    expect(restingFromBeforeRestart(makeEngineControl({ boot, open_orders: 9 }))).toBe(3);
    expect(
      restingFromBeforeRestart(makeEngineControl({ boot, open_orders: 3, arm_state: "armed" })),
    ).toBe(0);
    expect(
      restingFromBeforeRestart(
        makeEngineControl({ boot, open_orders: 3, disarm: { cancelling: 2 } }),
      ),
    ).toBe(0);
    const killing = makeEngineControl({ boot, open_orders: 3 });
    killing.kill.state = "running";
    expect(restingFromBeforeRestart(killing)).toBe(0);
    expect(restingFromBeforeRestart(makeEngineControl({ open_orders: 3 }))).toBe(0);
  });
});

describe("killReach: can this engine's kill switch reach any order?", () => {
  it("reaches while the lease is held, or lost and being retried (cancels are not permit-gated)", () => {
    expect(killReach({ leaseHeld: true, leaseLost: false })).toBe("reaches");
    expect(killReach({ leaseHeld: true, leaseLost: undefined })).toBe("reaches");
    expect(killReach({ leaseHeld: false, leaseLost: true })).toBe("reaches");
  });

  it("no_lease only when the engine says it never held the lease", () => {
    expect(killReach({ leaseHeld: false, leaseLost: false })).toBe("no_lease");
  });

  it("unknown when the engine did not say: the kill stays available (fails toward available)", () => {
    expect(killReach({ leaseHeld: false, leaseLost: undefined })).toBe("unknown");
    expect(killReach({ leaseHeld: false, leaseLost: null })).toBe("unknown");
    expect(killReach({ leaseHeld: null, leaseLost: false })).toBe("unknown");
    expect(killReach({ leaseHeld: undefined, leaseLost: undefined })).toBe("unknown");
  });

  it("the engine's own kill_allowed wins over the lease fields", () => {
    expect(killReach({ leaseHeld: true, leaseLost: false, killAllowed: false })).toBe("no_lease");
    expect(killReach({ leaseHeld: false, leaseLost: false, killAllowed: true })).toBe("reaches");
    expect(killReach({ leaseHeld: false, leaseLost: false, killAllowed: null })).toBe("no_lease");
  });

  it("reads GET /api/engine's lease (and kill.kill_allowed) the same way", () => {
    expect(controlKillReach(undefined)).toBe("unknown");
    expect(controlKillReach(makeEngineControl())).toBe("reaches");
    const lease = (lost: boolean | undefined) =>
      makeEngineControl({ lease: { held: false, kind: "sqlite_file", message: "x", lost } });
    expect(controlKillReach(lease(false))).toBe("no_lease");
    expect(controlKillReach(lease(true))).toBe("reaches");
    expect(controlKillReach(lease(undefined))).toBe("unknown");
    const allowed = makeEngineControl();
    allowed.kill = { ...allowed.kill, kill_allowed: false };
    expect(controlKillReach(allowed)).toBe("no_lease");
  });
});

describe("the trading lease", () => {
  const OTHER =
    "This engine does not hold the trading lease: another engine is running on this database.";

  it("counts the lease as held only when the engine says so (fails closed)", () => {
    expect(leaseNotHeld(makeEngineControl())).toBe(false);
    expect(
      leaseNotHeld(
        makeEngineControl({ lease: { held: false, kind: "sqlite_file", message: OTHER } }),
      ),
    ).toBe(true);
    // An answer without a readable `held` is not trusted as held.
    const odd = makeEngineControl();
    (odd.lease as { held: unknown }).held = "yes";
    expect(leaseNotHeld(odd)).toBe(true);
  });

  it("uses the engine's own sentence, else the plain fallback", () => {
    expect(
      leaseMessage(
        makeEngineControl({ lease: { held: false, kind: "sqlite_file", message: OTHER } }),
      ),
    ).toBe(OTHER);
    for (const message of [null, "", "  "]) {
      expect(
        leaseMessage(makeEngineControl({ lease: { held: false, kind: "memory", message } })),
      ).toBe(LEASE_FALLBACK);
    }
    expect(SETTINGS_NEED_LEASE).toBe("Settings changed here do not reach the engine that trades.");
  });
});

// Phase 4 review: GET /api/positions answers an empty list for every cause, and the dashboard
// always blamed TRADING_MODE or MARKET_DATA_ENABLED, also without the lease or after a missing
// migration.
describe("noPaperAccountsText", () => {
  it("live mode: paper accounts exist only in PAPER mode", () => {
    expect(noPaperAccountsText(makeEngineControl({ trading_mode: "live" }))).toBe(
      NO_PAPER_ACCOUNTS_LIVE,
    );
    expect(NO_PAPER_ACCOUNTS_LIVE).toBe(
      "No paper accounts: paper accounts exist only in PAPER mode (TRADING_MODE=paper).",
    );
  });

  it("no trading lease: the engine's lease sentence, not a setting", () => {
    const message =
      "This engine does not hold the trading lease: another engine is running on this database.";
    expect(
      noPaperAccountsText(
        makeEngineControl({ lease: { held: false, kind: "postgres_advisory", message } }),
      ),
    ).toBe(
      `No paper accounts in this window. ${message} Paper accounts exist only on the engine that holds the trading lease.`,
    );
    expect(
      noPaperAccountsText(
        makeEngineControl({ lease: { held: false, kind: "memory", message: null } }),
      ),
    ).toBe(
      `No paper accounts in this window. ${LEASE_FALLBACK} Paper accounts exist only on the engine that holds the trading lease.`,
    );
  });

  it("paper mode with the lease: every start-up cause, like the engine's arm refusal", () => {
    expect(noPaperAccountsText(makeEngineControl())).toBe(NO_PAPER_ACCOUNTS_STARTUP);
    expect(NO_PAPER_ACCOUNTS_STARTUP).toBe(
      "No paper accounts: market data is off (MARKET_DATA_ENABLED), no market-data venue is enabled (MARKET_DATA_VENUES), or the paper venues did not start (see the engine log; is the database migrated? README, Running grids on paper).",
    );
  });

  it("the engine's state not read yet, or unreadable: never a guessed cause", () => {
    expect(noPaperAccountsText(undefined)).toBe(NO_PAPER_ACCOUNTS_READING);
    expect(noPaperAccountsText(null)).toBe(NO_PAPER_ACCOUNTS_READING);
    // A failed latest poll: old values are not trusted.
    expect(noPaperAccountsText(makeEngineControl(), true)).toBe(NO_PAPER_ACCOUNTS_UNKNOWN);
    expect(noPaperAccountsText(undefined, true)).toBe(NO_PAPER_ACCOUNTS_UNKNOWN);
  });
});
