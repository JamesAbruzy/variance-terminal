// The Live Dashboard's paper views (Phase 4 §12.6): fetch is mocked with the contract's shapes.

import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import {
  BELOW_DEFAULT_WARNING,
  LOW_LATENCY_WARNING,
  REALISED_BEFORE_FEES_TIP,
  RESET_TEXT,
  UNREALISED_BEFORE_FEES_TIP,
} from "../components/trading/PaperAccounts";
import {
  NO_PAPER_ACCOUNTS_LIVE,
  NO_PAPER_ACCOUNTS_STARTUP,
  NO_PAPER_ACCOUNTS_UNKNOWN,
} from "../lib/engineUi";
import { resetFeedStore } from "../store/feed";
import {
  P4_TIME,
  callsOf,
  engineRoutes,
  errorResponse,
  jsonResponse,
  makeEngineControl,
  makeFill,
  makeOrder,
  makePaperAccount,
  makeStatus,
  mockFetch,
  sentJson,
} from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { DASHBOARD_NOTE, LiveDashboardPage } from "./LiveDashboardPage";

function renderPage(overrides = {}) {
  const fetchMock = mockFetch({
    "GET /api/system/status": () => jsonResponse(200, makeStatus()),
    ...engineRoutes(),
    ...overrides,
  });
  return { fetchMock, ...renderWithProviders(<LiveDashboardPage />, { route: "/dashboard" }) };
}

/** A table's body rows as their cells' visible text (without ⓘ tooltip text). */
function rows(tableName: string): string[][] {
  const table = screen.getByRole("table", { name: tableName });
  return within(table)
    .getAllByRole("row")
    .slice(1)
    .map((tr) =>
      within(tr)
        .getAllByRole("cell")
        .map((c) => {
          const clone = c.cloneNode(true) as Element;
          clone.querySelectorAll('[role="tooltip"]').forEach((t) => t.remove());
          return clone.textContent ?? "";
        }),
    );
}

describe("LiveDashboardPage", () => {
  beforeEach(() => resetFeedStore());

  it("says it shows the paper accounts until the full dashboard of Phase 9", () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "Live dashboard" })).toBeVisible();
    expect(screen.getByText(DASHBOARD_NOTE)).toBeVisible();
    expect(DASHBOARD_NOTE).toBe(
      "Paper accounts in PAPER mode. The full dashboard arrives in Phase 9.",
    );
    expect(screen.queryByText("Coming in Phase 9")).not.toBeInTheDocument();
  });

  it("paper accounts: equity with its note, PnL, funding, fees, balances and the order budget", async () => {
    renderPage();
    const card = await screen.findByRole("article", { name: "Paper account Lighter main" });
    // As seen on screen: without the hidden text of the ⓘ tooltips.
    const clone = card.cloneNode(true) as Element;
    clone.querySelectorAll('[role="tooltip"]').forEach((t) => t.remove());
    const text = clone.textContent ?? "";
    expect(text).toContain(
      "Equity$10,003.24Equity excludes estimated funding (-$0.01, unverified).",
    );
    // The paper ledger's PnL is before fees (fees are their own figure), unlike a grid's REALISED
    // on the grid list, which is after fees: the labels say so (Phase 4 review).
    expect(text).toContain("Realised (before fees)$3.21");
    expect(text).toContain("Unrealised (before fees)$0.03");
    expect(text).toContain("Funding$0.00");
    expect(text).toContain("Est. funding-$0.01 unverified");
    expect(text).toContain("Fees$0.00");
    expect(text).toContain("order budget 58/60 per min");
    // Each balance exactly as the engine sent it: total and available.
    expect(rows("Lighter main balances")).toEqual([
      ["USDC", "10,003.21", "9,550.00"],
      ["USDT", "10,000", "10,000"],
    ]);
    expect(within(card).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("paper accounts: realised and unrealised explain that they are before fees", async () => {
    renderPage();
    await screen.findByRole("article", { name: "Paper account Lighter main" });
    expect(
      screen.getByRole("button", { name: "About Lighter main's realised PnL" }),
    ).toHaveAccessibleDescription(REALISED_BEFORE_FEES_TIP);
    expect(REALISED_BEFORE_FEES_TIP).toBe(
      "Trading gains before fees; fees are shown separately. The grid list's REALISED is after fees.",
    );
    expect(
      screen.getByRole("button", { name: "About Lighter main's unrealised PnL" }),
    ).toHaveAccessibleDescription(UNREALISED_BEFORE_FEES_TIP);
  });

  it("paper accounts: a halted venue says so in the danger colour", async () => {
    renderPage({
      "GET /api/positions": () =>
        jsonResponse(200, {
          accounts: [makePaperAccount({ halted: "database is locked" })],
          server_time: P4_TIME,
        }),
    });
    const card = await screen.findByRole("article", { name: "Paper account Lighter main" });
    const halted = within(card).getByRole("alert");
    expect(halted).toHaveTextContent("halted: database is locked");
    expect(halted).toHaveClass("text-danger");
  });

  it("the paper fee table tags overrides and warns about fees below the base tier", async () => {
    const control = makeEngineControl();
    control.paper.fees = [
      ...control.paper.fees,
      {
        venue: "binance",
        market_type: "perp",
        maker_bps: "1",
        taker_bps: "4",
        overridden: true,
        below_default: true,
      },
    ];
    renderPage({ "GET /api/engine": () => jsonResponse(200, control) });
    await waitFor(() => expect(rows("Paper fees")).toHaveLength(4));
    expect(rows("Paper fees")).toEqual([
      ["Hyperliquid", "perp", "1.5 bps", "4.5 bps", ""],
      ["Lighter", "perp", "0 bps", "0 bps", ""],
      ["Binance", "spot", "10 bps", "10 bps", ""],
      ["Binance", "perp", "1 bps", "4 bps", "override · below base tier"],
    ]);
    expect(screen.getByText(BELOW_DEFAULT_WARNING)).toBeVisible();
  });

  it("no fee warning when no override is below the base tier", async () => {
    renderPage();
    await waitFor(() => expect(rows("Paper fees")).toHaveLength(3));
    expect(screen.queryByText(BELOW_DEFAULT_WARNING)).not.toBeInTheDocument();
  });

  it("shows the paper latency, and warns when it is below its default", async () => {
    renderPage();
    expect(await screen.findByTestId("paper-latency")).toHaveTextContent("Paper latency 50 ms");
    expect(screen.queryByText(LOW_LATENCY_WARNING)).not.toBeInTheDocument();
  });

  it("warns when PAPER_LATENCY_MS is below its default (the engine's flag)", async () => {
    const control = makeEngineControl();
    control.paper = { ...control.paper, latency_ms: 10, latency_below_default: true };
    renderPage({ "GET /api/engine": () => jsonResponse(200, control) });
    expect(await screen.findByTestId("paper-latency")).toHaveTextContent("Paper latency 10 ms");
    expect(screen.getByText(LOW_LATENCY_WARNING)).toBeVisible();
  });

  it("reset needs RESET typed, sends the chosen venue, and lists every refusal reason", async () => {
    let refuse = true;
    const { fetchMock } = renderPage({
      "POST /api/paper/reset": () =>
        refuse
          ? jsonResponse(409, {
              error: {
                code: "paper_reset_refused",
                message: "The paper accounts cannot be reset now.",
                reasons: [
                  "The engine must be DISARMED.",
                  "Switch every grid off first.",
                  "2 orders are still open or have an unknown outcome.",
                ],
              },
            })
          : jsonResponse(200, { accounts: [makePaperAccount()] }),
    });
    const user = userEvent.setup();
    await screen.findByRole("article", { name: "Paper account Lighter main" });
    await user.click(screen.getByRole("button", { name: "Reset paper accounts…" }));
    const dialog = screen.getByRole("dialog", { name: "Reset paper accounts?" });
    expect(dialog).toHaveTextContent(RESET_TEXT);
    const reset = within(dialog).getByRole("button", { name: "Reset" });
    const input = within(dialog).getByRole("textbox", {
      name: "Type RESET to reset the paper accounts",
    });
    for (const text of ["reset", "RESET ", "RESETS"]) {
      await user.clear(input);
      await user.type(input, text);
      expect(reset).toBeDisabled();
    }
    await user.clear(input);
    await user.type(input, "RESET");
    expect(reset).toBeEnabled();
    await user.click(reset);

    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("The paper accounts cannot be reset now.");
    expect(alert).toHaveTextContent("The engine must be DISARMED.");
    expect(alert).toHaveTextContent("Switch every grid off first.");
    expect(alert).toHaveTextContent("2 orders are still open or have an unknown outcome.");
    expect(sentJson(callsOf(fetchMock, "POST", "/api/paper/reset")[0])).toEqual({
      confirm: "RESET",
      venue: null,
    });

    // One venue only, and this time the engine agrees.
    refuse = false;
    await user.selectOptions(within(dialog).getByRole("combobox"), "lighter");
    await user.click(reset);
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/paper/reset")).toHaveLength(2));
    expect(sentJson(callsOf(fetchMock, "POST", "/api/paper/reset")[1])).toEqual({
      confirm: "RESET",
      venue: "lighter",
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("positions: every open position, with the funding note behind an ⓘ", async () => {
    renderPage();
    await screen.findAllByTestId("position-row");
    // PnL columns say they are before fees, like the account figures.
    const headers = within(screen.getByRole("table", { name: "Positions" }))
      .getAllByRole("columnheader")
      .map((th) => th.textContent);
    expect(headers.slice(6, 8)).toEqual(["Unrealised (before fees)", "Realised (before fees)"]);
    expect(rows("Positions")).toEqual([
      [
        "Lighter",
        "main",
        "SOL-PERP",
        "0.395",
        "105.32",
        "105.40",
        "$0.03",
        "$3.21",
        "-$0.01unverified",
        "Grid 1",
      ],
    ]);
    expect(
      screen.getByRole("button", { name: "About the funding of SOL-PERP on Lighter" }),
    ).toHaveAccessibleDescription(makePaperAccount().positions[0]!.funding_note!);
  });

  it("open orders: tagged when the outcome is unknown or a cancel is under way", async () => {
    renderPage({
      "GET /api/orders": () =>
        jsonResponse(200, {
          orders: [
            makeOrder({ client_id: "17", created_at: "2026-10-11T12:00:30.000Z" }),
            makeOrder({
              client_id: "18",
              side: "sell",
              purpose: "take_profit",
              price: "105.426",
              state: "pending",
              unknown_outcome: true,
              created_at: "2026-10-11T12:00:31.000Z",
            }),
            makeOrder({
              client_id: "19",
              state: "partially_filled",
              filled_size: "0.100",
              cancel_requested: true,
              cancel_reason: "disarm",
              created_at: "2026-10-11T12:00:32.000Z",
            }),
          ],
          server_time: P4_TIME,
        }),
    });
    await waitFor(() => expect(screen.getAllByTestId("order-row")).toHaveLength(3));
    expect(rows("Open orders")).toEqual([
      [
        "12:00:30",
        "Lighter",
        "SOL-PERP",
        "Grid 1",
        "bid",
        "buy",
        "105.320",
        "0.395",
        "0",
        "resting",
      ],
      [
        "12:00:31",
        "Lighter",
        "SOL-PERP",
        "Grid 1",
        "take-profit",
        "sell",
        "105.426",
        "0.395",
        "0",
        "pendingunknown outcome",
      ],
      [
        "12:00:32",
        "Lighter",
        "SOL-PERP",
        "Grid 1",
        "bid",
        "buy",
        "105.320",
        "0.395",
        "0.100",
        "partially filledcancelling",
      ],
    ]);
  });

  it("recent fills: time, venue, grid, purpose, side, price, size, fee and liquidity", async () => {
    renderPage({
      "GET /api/fills": () =>
        jsonResponse(200, {
          fills: [
            makeFill({
              fill_id: "paperfill-lighter-10",
              side: "sell",
              purpose: "take_profit",
              price: "105.426",
              size: "0.394",
              fee: "0.0123",
              ts: "2026-10-11T12:00:50.000Z",
            }),
            makeFill(),
          ],
          server_time: P4_TIME,
        }),
    });
    await waitFor(() => expect(screen.getAllByTestId("fill-row")).toHaveLength(2));
    expect(rows("Recent fills")).toEqual([
      [
        "12:00:50",
        "Lighter",
        "SOL-PERP",
        "Grid 1",
        "take-profit",
        "sell",
        "105.426",
        "0.394",
        "0.0123 USDC",
        "maker",
      ],
      [
        "12:00:45",
        "Lighter",
        "SOL-PERP",
        "Grid 1",
        "bid",
        "buy",
        "105.320",
        "0.395",
        "0 USDC",
        "maker",
      ],
    ]);
  });

  // Phase 4 review: an order resting since yesterday and one placed today at the same time
  // looked the same. A time from another day than the engine's today carries its date.
  it("open orders and fills from another day show their date; the full time is the title", async () => {
    renderPage({
      "GET /api/orders": () =>
        jsonResponse(200, {
          orders: [
            makeOrder({ client_id: "20", created_at: "2026-10-11T12:00:30.000Z" }),
            makeOrder({ client_id: "21", created_at: "2026-10-10T12:00:30.000Z" }),
            makeOrder({ client_id: "22", created_at: "2025-12-31T23:59:59.000Z" }),
          ],
          server_time: P4_TIME,
        }),
      "GET /api/fills": () =>
        jsonResponse(200, {
          fills: [
            makeFill({ fill_id: "paperfill-lighter-11", ts: "2026-10-11T00:00:01.000Z" }),
            makeFill({ fill_id: "paperfill-lighter-12", ts: "2026-10-10T23:59:59.000Z" }),
          ],
          server_time: P4_TIME,
        }),
    });
    await waitFor(() => expect(screen.getAllByTestId("order-row")).toHaveLength(3));
    expect(rows("Open orders").map((r) => r[0])).toEqual([
      "12:00:30",
      "10-10 12:00:30",
      "2025-12-31 23:59:59",
    ]);
    const orderTimes = screen
      .getAllByTestId("order-row")
      .map((row) => within(row).getAllByRole("cell")[0]!.getAttribute("title"));
    expect(orderTimes).toEqual([
      "2026-10-11T12:00:30.000Z",
      "2026-10-10T12:00:30.000Z",
      "2025-12-31T23:59:59.000Z",
    ]);
    await waitFor(() => expect(screen.getAllByTestId("fill-row")).toHaveLength(2));
    expect(rows("Recent fills").map((r) => r[0])).toEqual(["00:00:01", "10-10 23:59:59"]);
    expect(within(screen.getAllByTestId("fill-row")[1]!).getAllByRole("cell")[0]).toHaveAttribute(
      "title",
      "2026-10-10T23:59:59.000Z",
    );
  });

  // Phase 4 review: the page always blamed TRADING_MODE or MARKET_DATA_ENABLED, also on an
  // engine without the trading lease or whose paper venues did not start (a missing migration).
  describe("no paper accounts: says why, from the engine's state", () => {
    const empty = () => jsonResponse(200, { accounts: [], server_time: P4_TIME });
    const noAccounts = () => screen.getByTestId("no-paper-accounts");

    it("paper mode with the lease: market data off, no venue, or the paper venues did not start", async () => {
      renderPage({ "GET /api/positions": empty });
      await waitFor(() => expect(noAccounts()).toHaveTextContent(NO_PAPER_ACCOUNTS_STARTUP));
      expect(noAccounts()).toHaveTextContent("is the database migrated?");
      expect(noAccounts()).not.toHaveTextContent("not in PAPER mode");
    });

    it("no trading lease: the engine's lease sentence", async () => {
      const message =
        "This engine does not hold the trading lease: another engine is running on this database.";
      renderPage({
        "GET /api/positions": empty,
        "GET /api/engine": () =>
          jsonResponse(
            200,
            makeEngineControl({ lease: { held: false, kind: "postgres_advisory", message } }),
          ),
      });
      await waitFor(() =>
        expect(noAccounts()).toHaveTextContent(
          `No paper accounts in this window. ${message} Paper accounts exist only on the engine that holds the trading lease.`,
        ),
      );
      // The paper fee table still shows (GET /api/engine answers it), under the right sentence.
      expect(screen.getByRole("table", { name: "Paper fees" })).toBeInTheDocument();
    });

    it("live mode: paper accounts exist only in PAPER mode", async () => {
      renderPage({
        "GET /api/positions": empty,
        "GET /api/engine": () => jsonResponse(200, makeEngineControl({ trading_mode: "live" })),
      });
      await waitFor(() => expect(noAccounts()).toHaveTextContent(NO_PAPER_ACCOUNTS_LIVE));
    });

    it("the engine's state unreadable: the cause is not guessed", async () => {
      renderPage({
        "GET /api/positions": empty,
        "GET /api/engine": () => errorResponse(503, "database_unavailable", "Database down."),
      });
      await waitFor(() => expect(noAccounts()).toHaveTextContent(NO_PAPER_ACCOUNTS_UNKNOWN));
    });
  });

  it("says when there is nothing to show, and shows the engine's error when a view fails", async () => {
    renderPage({
      "GET /api/fills": () =>
        errorResponse(503, "database_unavailable", "The database is not reachable."),
    });
    expect(await screen.findByText("No open orders.")).toBeVisible();
    expect(await screen.findByText("Could not load: The database is not reachable.")).toBeVisible();
  });
});
