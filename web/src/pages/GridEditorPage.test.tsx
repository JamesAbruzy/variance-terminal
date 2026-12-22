// The grid editor, end to end in the browser: fetch is mocked, the WebSocket is a fake, the
// chart library is the recording stand-in, and the grid maths is the real library (never mocked).

import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router";
import type { GridConfig, GridOut, GridPreviewRequest } from "../api/types";
import {
  ENGINE_DIFFERS_BLOCKER,
  ENGINE_REFUSED_FIELDS,
  SAVE_ANYWAY,
  SAVED_RUNNING,
  SAVED_STOPPED,
} from "../components/grid/GridEditor";
import { LeaveGuardDialog } from "../components/LeaveGuardDialog";
import { Sidebar } from "../components/layout/Sidebar";
import { DRAFT_KEY_PREFIX, DRAFT_WRITE_DELAY_MS } from "../hooks/useGridDraft";
import { roundForDisplay } from "../lib/grid";
import { GRID_EDITOR_PREFS_KEY } from "../lib/gridEditorPrefs";
import { GRID_TIPS } from "../lib/gridTips";
import { resetFeedStore } from "../store/feed";
import { resetMarketStore } from "../store/market";
import { resetNavGuard } from "../store/navGuard";
import {
  FakeSocket,
  LIT_BIN_CONFIG,
  SAVED_GRIDS,
  SOL_GRID_CONFIG,
  VENUE_INFO,
  callsTo,
  enginePreviewResponse,
  errorResponse,
  gridRoutes,
  jsonResponse,
  makeGridOut,
  makeMarketTicker,
  makeRunningRuntime,
  makeRuntime,
  makeRuntimeDetail,
  makeSolBook,
  makeStatus,
  marketRoutes,
  mockFetch,
} from "../test/fixtures";
import { LocationProbe } from "../test/LocationProbe";
import { lastFakeChart, resetFakeCharts } from "../test/lightweightChartsMock";
import { renderWithProviders } from "../test/render";
import { getFeedClient } from "../ws/feed";
import { GridEditorPage } from "./GridEditorPage";

vi.mock("lightweight-charts", () => import("../test/lightweightChartsMock"));

const NEW_SOL = "/grids/new?venue=lighter&symbol=SOL-PERP";
const HELLO = {
  type: "hello",
  version: "0.3.0",
  server_time: "2026-10-11T09:00:00.000Z",
  heartbeat_interval_ms: 1000,
};
/** The engine check waits 800 ms after the last change, then asks the engine. */
const CHECK_WAIT = { timeout: 3000 };

function routes(overrides = {}) {
  return {
    "GET /api/system/status": () => jsonResponse(200, makeStatus()),
    "GET /api/venues": () => jsonResponse(200, VENUE_INFO),
    ...marketRoutes(),
    ...gridRoutes(SAVED_GRIDS),
    ...overrides,
  };
}

function renderEditor(route = NEW_SOL) {
  return renderWithProviders(
    <>
      <Sidebar />
      <Routes>
        <Route path="/grids" element={<div>grid list</div>} />
        <Route path="/market" element={<div>market overview</div>} />
        <Route path="/grids/new" element={<GridEditorPage />} />
        <Route path="/grids/:gridId" element={<GridEditorPage />} />
      </Routes>
      <LeaveGuardDialog />
      <LocationProbe />
    </>,
    { route },
  );
}

/** The shared feed on a fake socket, already past `hello`, so subscriptions go out at once. */
function startFeed(): FakeSocket {
  getFeedClient().start();
  const socket = FakeSocket.instances[FakeSocket.instances.length - 1]!;
  act(() => {
    socket.open();
    socket.receive(HELLO);
  });
  return socket;
}

const sent = (socket: FakeSocket) =>
  socket.sent.map((text) => JSON.parse(text) as Record<string, unknown>);

/** A stat's value by its label, as on screen (without its ⓘ text). */
function stat(label: string): string {
  const cell = screen
    .getAllByTestId("stat")
    .find((c) => c.firstElementChild?.firstElementChild?.textContent === label);
  if (!cell) throw new Error(`no stat ${label}`);
  return cell.lastElementChild?.textContent ?? "";
}

async function setText(user: ReturnType<typeof userEvent.setup>, label: string, text: string) {
  const input = screen.getByLabelText(label);
  await user.clear(input);
  if (text !== "") await user.type(input, text);
}

/** Open a new Lighter SOL-PERP grid with the worked example's book (mid 110.2995). */
async function openNewSol() {
  const socket = startFeed();
  const view = renderEditor();
  await screen.findByRole("heading", { name: "New grid — SOL" });
  act(() => socket.receive(makeSolBook()));
  await waitFor(() => expect(screen.getByLabelText("Min price")).toHaveValue("104.784"));
  return { socket, user: userEvent.setup(), ...view };
}

/** Turn the new grid into the contract's worked example (§6.1): its range and max open orders 8. */
async function enterWorkedExample(user: ReturnType<typeof userEvent.setup>) {
  await setText(user, "Min price", "104.15");
  await setText(user, "Max price", "117.776");
  await setText(user, "Max open orders", "8");
}

const saveButton = () => screen.getByRole("button", { name: "Save grid" });

describe("GridEditorPage", () => {
  let fetchMock: ReturnType<typeof mockFetch>;

  beforeEach(() => {
    FakeSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeSocket);
    resetFeedStore();
    resetMarketStore();
    resetFakeCharts();
    resetNavGuard();
    window.localStorage.clear();
    window.sessionStorage.clear();
    fetchMock = mockFetch(routes());
  });
  afterEach(() => getFeedClient().stop());

  // ---- a new grid ------------------------------------------------------------------------------

  it("a new grid starts from the defaults with the ±5 % preset around the book's mid", async () => {
    const { socket } = await openNewSol();
    expect(screen.getByLabelText("Max price")).toHaveValue("115.815");
    expect(screen.getByTestId("current-price")).toHaveTextContent("110.2995");
    expect(screen.getByLabelText("Rungs")).toHaveValue("12");
    expect(screen.getByLabelText("Take profit")).toHaveValue("10");
    expect(screen.getByLabelText("Total size")).toHaveValue("500");
    expect(screen.getByLabelText("Leverage")).toHaveValue("1");
    expect(document.title).toBe("New grid · SOL · Terminal");
    // The book is asked for at depth 50 (the exit walk uses up to 50 levels, D-086).
    expect(sent(socket).find((m) => m.channel === "book")).toMatchObject({
      type: "subscribe",
      venue: "lighter",
      symbol: "SOL-PERP",
      depth: 50,
    });
  });

  it("previews the worked example exactly (contract §7.12)", async () => {
    const { user } = await openNewSol();
    await enterWorkedExample(user);

    expect(stat("Avg cost if filled")).toBe("110.669");
    expect(stat("Avg to current price")).toBe("107.081");
    expect(stat("Committed now")).toBe("$250");
    expect(stat("Rungs")).toBe("12");
    expect(stat("Gap")).toBe("112.4 bps");
    expect(stat("Can rest now")).toBe("5 of 12");
    expect(stat("Per rung")).toBe("$42–$42");
    expect(stat("Exit slippage")).toBe("0.05 bps");
    expect(stat("Engine assumes")).toBe("30 bps");
    expect(stat("Exit price")).toBe("110.299");
    expect(stat("Avg entry")).toBe("110.669");
    expect(stat("Position if filled")).toBe("4.511");
    expect(stat("Book can absorb")).toBe("100%");
    // Lighter Standard: no maker fee, so the take-profit keeps all 10 bps.
    expect(stat("Fees per cycle")).toBe("0 bps");
    expect(stat("Net take-profit")).toBe("10 bps");
    expect(stat("Source")).toBe("Lighter · top 3");
    // The gap's ⓘ adds the actual gaps; per rung's adds the size range.
    expect(screen.getByRole("button", { name: "About gap" })).toHaveAccessibleDescription(
      `${GRID_TIPS.gap} (actual 112.34–112.48 bps)`,
    );
    expect(screen.getByRole("button", { name: "About per rung" })).toHaveAccessibleDescription(
      `${GRID_TIPS.perRung} Sizes 0.353–0.4 SOL.`,
    );
    // The capital split bar: $208.05 of $500 rests now.
    expect(screen.getByTestId("capital-split-resting").style.width).toBe("41.61%");
    expect(screen.getByRole("img", { name: /^Resting now/ })).toHaveAccessibleName(
      "Resting now $208, waiting $292, total $500",
    );
    // The summary line and its tags, and the reference's "1 set" (max open orders).
    expect(screen.getByTestId("summary-headline")).toHaveTextContent(
      "12 rungs $500 · 10 bps · Static",
    );
    expect(screen.getAllByTestId("summary-tag").map((t) => t.textContent)).toEqual([
      "SIGNALS OFF",
      "8 OF 12 ORDERS",
    ]);
    expect(screen.getByTestId("advanced-set")).toHaveTextContent("1 set");
    // No issue: leverage 1 is within 50, 8 orders is under Lighter's 30, the book absorbs it all.
    expect(screen.queryByRole("region", { name: "Issues" })).not.toBeInTheDocument();
  });

  it("shows the fees per cycle and the net take-profit; a take-profit under the fees is an error on its field", async () => {
    // Lighter Premium: a 0.4 bps maker fee on the buy and on the sell.
    const premium = VENUE_INFO.map((v) =>
      v.id === "lighter"
        ? {
            ...v,
            account_tier: "premium" as const,
            maker_fee: "0.00004",
            maker_fee_by_type: { perp: "0.00004", spot: "0.00004" },
          }
        : v,
    );
    fetchMock = mockFetch(routes({ "GET /api/venues": () => jsonResponse(200, premium) }));
    const { user } = await openNewSol();
    expect(stat("Fees per cycle")).toBe("0.81 bps");
    expect(stat("Net take-profit")).toBe("9.19 bps");

    await setText(user, "Take profit", "0.8");
    await waitFor(() => expect(stat("Net take-profit")).toBe("-0.01 bps"));
    expect(screen.getByLabelText("Take profit")).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByText("Does not cover the maker fee: about 0.81 bps a cycle."),
    ).toBeInTheDocument();
    const issues = screen.getByRole("region", { name: "Issues" });
    expect(
      within(issues).getByText(/A 0.8 bps take-profit does not cover the maker fee on SOL-PERP/),
    ).toBeVisible();
    expect(saveButton()).toBeDisabled();
  });

  it("an unknown maker fee shows as 'unknown' with a warning, never as zero", async () => {
    const unknown = VENUE_INFO.map((v) =>
      v.id === "lighter"
        ? { ...v, maker_fee: null, maker_fee_by_type: { perp: null, spot: null } }
        : v,
    );
    fetchMock = mockFetch(routes({ "GET /api/venues": () => jsonResponse(200, unknown) }));
    await openNewSol();
    expect(stat("Fees per cycle")).toBe("unknown");
    expect(stat("Net take-profit")).toBe("unknown");
    const issues = screen.getByRole("region", { name: "Issues" });
    expect(
      within(issues).getByText(/does not publish your maker fee without API keys/),
    ).toBeVisible();
    expect(screen.getByLabelText("Take profit")).not.toHaveAttribute("aria-invalid");
  });

  it("a thin book: the exit price is an upper bound and the slippage a lower bound", async () => {
    const { socket, user } = await openNewSol();
    await enterWorkedExample(user);
    act(() =>
      socket.receive(
        makeSolBook({
          bids: [
            ["110.299", "1"],
            ["110.2", "0.5"],
          ],
          asks: [["110.3", "1"]],
        }),
      ),
    );
    await waitFor(() => expect(stat("Book can absorb")).toBe("33.25%"));
    expect(stat("Exit price")).toBe("≤110.266");
    expect(stat("Exit slippage")).toBe("≥3.04 bps");
  });

  it("PER RUNG shows cents when a rung is below the minimum order value", async () => {
    const { user } = await openNewSol();
    // $100 over 12 rungs: about $8.33 a rung, above Lighter's 0.05 SOL but under its $10.
    await setText(user, "Total size", "100");
    const issues = await screen.findByRole("region", { name: "Issues" });
    expect(within(issues).getByText("12 rungs are below the minimum order value")).toBeVisible();
    expect(stat("Per rung")).toMatch(/^\$8\.\d\d–\$8\.\d\d$/);
  });

  it("presets and the min / max inputs change the range and the stats", async () => {
    const { user } = await openNewSol();
    const before = stat("Gap");
    await user.click(screen.getByRole("button", { name: "±2%" }));
    expect(screen.getByLabelText("Min price")).toHaveValue("108.093");
    expect(screen.getByLabelText("Max price")).toHaveValue("112.506");
    expect(stat("Gap")).not.toBe(before);
    await user.click(screen.getByRole("button", { name: "±20%" }));
    expect(screen.getByLabelText("Min price")).toHaveValue("88.239");
    // Reset goes back to the ±5 % preset for a new grid.
    await user.click(screen.getByRole("button", { name: "Reset" }));
    expect(screen.getByLabelText("Min price")).toHaveValue("104.784");
    await setText(user, "Max price", "130");
    expect(stat("Avg cost if filled")).not.toBe("");
    // The real chart rescales to show the whole range (autoscaleInfoProvider); the fake does not,
    // so widen its price scale by hand: a line outside the pane hides its handle.
    act(() => {
      lastFakeChart().scale = { top: 135, bottom: 95, width: 800, height: 400 };
    });
    expect(await screen.findByRole("slider", { name: "Range top" })).toHaveAttribute(
      "aria-valuetext",
      "130.000 +17.9%",
    );
  });

  it("warns when the price is outside the range, and nothing can rest", async () => {
    const { user } = await openNewSol();
    await setText(user, "Max price", "130");
    await setText(user, "Min price", "120");
    const banner = await screen.findByTestId("outside-range-banner");
    expect(banner).toHaveTextContent(
      "Price (110.3) is outside your range, so the grid will rest nothing until it comes back inside.",
    );
    expect(stat("Can rest now")).toBe("0 of 12");
    // The warning is listed with the issues too; it does not block Save.
    const issues = screen.getByRole("region", { name: "Issues" });
    expect(within(issues).getByText(/is outside your range/)).toHaveAttribute(
      "data-severity",
      "warning",
    );
    expect(saveButton()).toBeEnabled();
  });

  it("shows the maths' issues, grouping rungs, and an error blocks Save", async () => {
    const { user } = await openNewSol();
    await setText(user, "Total size", "5");
    const issues = await screen.findByRole("region", { name: "Issues" });
    // $5 over 12 rungs: every rung is under Lighter's minimum size of 0.050 SOL.
    const group = within(issues).getByText("12 rungs are below the minimum order size");
    expect(group.closest("li")).toHaveAttribute("data-severity", "error");
    await user.click(group);
    expect(within(issues).getAllByText(/below the minimum order size of 0.05 SOL/)).toHaveLength(
      12,
    );
    expect(saveButton()).toBeDisabled();
    expect(saveButton().parentElement).toHaveAttribute(
      "title",
      "Fix the errors in the issues list.",
    );
    // The rungs with a problem are outlined on the chart.
    await waitFor(() =>
      expect(
        screen.getAllByTestId("rung-bar").every((bar) => bar.getAttribute("stroke") !== null),
      ).toBe(true),
    );
  });

  it("rungs sized 0 still show their red outline, and SOURCE says — (not 'no book')", async () => {
    const { user } = await openNewSol();
    // $1 over 12 rungs: about 0.0008 SOL a rung, under the 0.001 lot, so every size is 0.
    await setText(user, "Total size", "1");
    const issues = await screen.findByRole("region", { name: "Issues" });
    expect(within(issues).getByText("12 rungs are below the minimum order size")).toBeVisible();
    expect(stat("Position if filled")).toBe("0");
    await waitFor(() => {
      const bars = screen.getAllByTestId("rung-bar");
      expect(bars).toHaveLength(12);
      for (const bar of bars) {
        expect(bar.getAttribute("stroke")).toBe("var(--color-danger)");
        expect(Number(bar.getAttribute("width"))).toBeGreaterThanOrEqual(8);
      }
    });
    // The book is there (its mid is the current price); there is just nothing to sell into it.
    expect(stat("Source")).toBe("—");
    expect(within(issues).queryByText(/There is no order book/)).not.toBeInTheDocument();
  });

  it("SOURCE says 'no book' when the market has no order book", async () => {
    const socket = startFeed();
    renderEditor();
    await screen.findByRole("heading", { name: "New grid — SOL" });
    // A price from the ticker only: no book has arrived.
    act(() =>
      socket.receive({
        type: "tickers",
        tickers: [makeMarketTicker("lighter", "SOL-PERP", { mid: "110.2995" })],
      }),
    );
    await waitFor(() => expect(screen.getByLabelText("Min price")).toHaveValue("104.784"));
    expect(stat("Source")).toBe("no book");
    const issues = screen.getByRole("region", { name: "Issues" });
    expect(within(issues).getByText(/There is no order book for SOL-PERP yet/)).toBeVisible();
  });

  it("a new grid can be saved at its defaults; a field error disables Save and says why", async () => {
    const { user } = await openNewSol();
    // Nothing is saved yet, so the untouched defaults are a valid thing to save.
    expect(saveButton()).toBeEnabled();

    await setText(user, "Take profit", "abc");
    expect(
      screen.getByText("Take profit must be between 0.01 and 5000 bps, with at most 2 decimals."),
    ).toBeVisible();
    expect(screen.getByLabelText("Take profit")).toHaveAttribute("aria-invalid", "true");
    expect(saveButton()).toBeDisabled();
    expect(saveButton().parentElement).toHaveAttribute("title", "Fix the settings marked in red.");
    // The last valid preview stays on screen, dimmed.
    expect(screen.getByRole("region", { name: "Preview" })).toHaveClass("opacity-50");
    expect(stat("Rungs")).toBe("12");

    await setText(user, "Take profit", "12");
    expect(saveButton()).toBeEnabled();
    expect(screen.getByRole("region", { name: "Preview" })).not.toHaveClass("opacity-50");
  });

  it("while a field has an error, the split bar and the chart show the last valid preview, dimmed and adding up", async () => {
    const { user } = await openNewSol();
    await enterWorkedExample(user);
    const bar = () => screen.getByRole("img", { name: /^Resting now/ });
    expect(bar()).toHaveAccessibleName("Resting now $208, waiting $292, total $500");
    expect(screen.getByTestId("capital-split-panel")).not.toHaveClass("opacity-50");

    // Above the $10,000,000 limit. Typing passes through "5000000", the last valid total.
    await setText(user, "Total size", "50000000");
    expect(screen.getByText(/^Total size must be between \$1 and \$10,000,000/)).toBeVisible();
    // The legend is the $5,000,000 preview's, whole, never mixed with the half-typed total.
    const [resting, waiting, total] = [
      ...bar()
        .getAttribute("aria-label")!
        .matchAll(/\$([\d,]+)/g),
    ].map((m) => BigInt(m[1]!.replaceAll(",", "")));
    expect(total).toBe(5_000_000n);
    expect(resting! + waiting!).toBe(total);
    // The blue share is that preview's own (resting ÷ its total), not resting ÷ $50,000,000.
    const width = screen.getByTestId("capital-split-resting").style.width;
    const pct = (resting! * 10000n) / total!; // hundredths of a percent, rounded down
    expect(width.startsWith(`${pct / 100n}.`)).toBe(true);
    // Dimmed like the stats: the split bar, the range overlay and the stats.
    expect(screen.getByTestId("capital-split-panel")).toHaveClass("opacity-50");
    expect(screen.getByTestId("capital-split-panel")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByTestId("range-overlay")).toHaveClass("opacity-50");
    expect(screen.getByRole("region", { name: "Preview" })).toHaveClass("opacity-50");

    // Fixed: the preview is the draft's again, nothing is dimmed.
    await setText(user, "Total size", "500");
    expect(bar()).toHaveAccessibleName("Resting now $208, waiting $292, total $500");
    expect(screen.getByTestId("capital-split-panel")).not.toHaveClass("opacity-50");
    expect(screen.getByTestId("range-overlay")).not.toHaveClass("opacity-50");
  });

  it("the outside-range banner and the preview's issues dim with the stale preview; field errors do not", async () => {
    const { user } = await openNewSol();
    await setText(user, "Max price", "130");
    await setText(user, "Min price", "120");
    const banner = await screen.findByTestId("outside-range-banner");
    expect(banner).not.toHaveClass("opacity-50");
    await setText(user, "Take profit", "abc");
    expect(screen.getByTestId("outside-range-banner")).toHaveClass("opacity-50");
    const issues = screen.getByRole("region", { name: "Issues" });
    expect(within(issues).getByText(/is outside your range/)).toHaveClass("opacity-50");
  });

  it("Save posts exactly the draft, then opens the saved grid", async () => {
    const { user } = await openNewSol();
    await enterWorkedExample(user);
    await user.click(saveButton());

    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/grids/4"));
    const post = fetchMock.mock.calls.find(
      ([url, init]) => url === "/api/grids" && init?.method === "POST",
    )!;
    expect(JSON.parse(String(post[1]!.body))).toEqual({ config: SOL_GRID_CONFIG });
    expect(await screen.findByRole("heading", { name: "Edit grid — SOL" })).toBeVisible();
    // A switched-off grid: saving stores it; it runs once switched on in the grid list.
    expect(screen.getByText(SAVED_STOPPED)).toBeVisible();
    expect(document.title).toBe("Edit grid · SOL-PERP · Terminal");
    // Saving cleared the new grid's stored draft.
    expect(window.sessionStorage.getItem(`${DRAFT_KEY_PREFIX}new:lighter:SOL-PERP`)).toBeNull();
    // Nothing but the grid API was written to: no order, no arm, no venue call.
    const writes = fetchMock.mock.calls
      .filter(([, init]) => init?.method && init.method !== "GET")
      .map(([url]) => String(url));
    expect(writes).toContain("/api/grids");
    expect(writes.every((url) => url === "/api/grids" || url === "/api/grids/preview")).toBe(true);
  });

  it("a 422 grid_invalid from the engine adds its issues to the list", async () => {
    const issue = {
      code: "rung_below_min_notional",
      severity: "error",
      field: "capital",
      rung: 3,
      message: "Rung 4 at 107.701 would be a $9.99 order, below the minimum order value of $10.",
    };
    mockFetch(
      routes({
        "POST /api/grids": () =>
          jsonResponse(422, {
            error: {
              code: "grid_invalid",
              message: `This grid cannot be saved: ${issue.message}`,
              issues: [issue],
            },
          }),
      }),
    );
    const { user } = await openNewSol();
    await enterWorkedExample(user);
    await user.click(saveButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `This grid cannot be saved: ${issue.message}`,
    );
    const issues = screen.getByRole("region", { name: "Issues" });
    expect(within(issues).getByText(issue.message)).toBeVisible();
    // Still on the new grid's page.
    expect(screen.getByTestId("location")).toHaveTextContent(NEW_SOL.split("?")[0]!);
  });

  it("a 422 validation_error puts the engine's reasons under the fields, or in the issues list", async () => {
    mockFetch(
      routes({
        "POST /api/grids": () =>
          jsonResponse(422, {
            error: {
              code: "validation_error",
              message: "Invalid request.",
              fields: [
                {
                  loc: ["body", "config", "total_usd"],
                  msg: "Value error, decimal out of range (too many digits, too large or too small)",
                },
                { loc: ["body", "config", "ladder"], msg: "Value error, a made-up ladder rule" },
              ],
            },
          }),
      }),
    );
    const { user } = await openNewSol();
    await enterWorkedExample(user);
    await user.click(saveButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(ENGINE_REFUSED_FIELDS);
    // Under Total size, marked invalid; the ladder has no field of its own, so it is listed.
    const reason =
      "The engine refused this value: Value error, decimal out of range (too many digits, too large or too small)";
    expect(screen.getByText(reason)).toBeVisible();
    expect(screen.getByLabelText("Total size")).toHaveAttribute("aria-invalid", "true");
    const issues = screen.getByRole("region", { name: "Issues" });
    expect(
      within(issues).getByText(
        "ladder: The engine refused this value: Value error, a made-up ladder rule",
      ),
    ).toBeVisible();
    // A new draft is not the one the engine refused: its reasons go away.
    await setText(user, "Total size", "600");
    expect(screen.queryByText(reason)).not.toBeInTheDocument();
    expect(screen.getByLabelText("Total size")).not.toHaveAttribute("aria-invalid");
  });

  it.each([
    [404, "unknown_market", "Unknown market SOL-PERP on lighter."],
    [
      503,
      "venue_unavailable",
      "Lighter market data is not available right now: its markets are still loading.",
    ],
  ])("a %s %s on Save is shown in an alert line", async (status, code, message) => {
    mockFetch(routes({ "POST /api/grids": () => errorResponse(status, code, message) }));
    const { user } = await openNewSol();
    await enterWorkedExample(user);
    await user.click(saveButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
  });

  // ---- a saved grid ----------------------------------------------------------------------------

  it("editing a saved grid: the PUT names the revision it started from", async () => {
    const socket = startFeed();
    renderEditor("/grids/2"); // BTC dynamic grid, revision 3
    expect(await screen.findByRole("heading", { name: "Edit grid — BTC" })).toBeVisible();
    act(() =>
      socket.receive({
        type: "tickers",
        tickers: [makeMarketTicker("hyperliquid", "BTC-PERP", { mid: "70000.5" })],
      }),
    );
    const user = userEvent.setup();
    expect(screen.getByLabelText("Min price")).toHaveValue("60581");
    // A saved grid needs a change before Save.
    expect(saveButton()).toBeDisabled();
    expect(saveButton().parentElement).toHaveAttribute("title", "No changes to save yet.");
    expect(saveButton()).toHaveAccessibleDescription("No changes to save yet.");
    await setText(user, "Take profit", "15");
    await user.click(saveButton());

    expect(await screen.findByText(SAVED_STOPPED)).toBeVisible();
    const put = fetchMock.mock.calls.find(([, init]) => init?.method === "PUT")!;
    expect(put[0]).toBe("/api/grids/2");
    const body = JSON.parse(String(put[1]!.body)) as { revision: number; config: GridConfig };
    expect(body.revision).toBe(3);
    expect(body.config).toEqual({ ...SAVED_GRIDS[1]!.config, take_profit_bps: "15" });
    // Saved: nothing left to save.
    expect(saveButton()).toBeDisabled();
  });

  it("a 409 conflict shows a banner; Reload fetches the grid and offers the edits back", async () => {
    let revision = 1;
    mockFetch(
      routes({
        "GET /api/grids/1": () => jsonResponse(200, makeGridOut(1, SOL_GRID_CONFIG, { revision })),
        "PUT /api/grids/1": () =>
          errorResponse(
            409,
            "grid_conflict",
            "Grid 1 was changed in another tab or window (it is now at revision 2). Reload it before saving.",
          ),
      }),
    );
    const socket = startFeed();
    renderEditor("/grids/1");
    await screen.findByRole("heading", { name: "Edit grid — SOL" });
    act(() => socket.receive(makeSolBook()));
    const user = userEvent.setup();
    await setText(user, "Take profit", "20");
    await user.click(saveButton());

    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent("Grid 1 was changed in another tab or window");
    revision = 2;
    await user.click(within(banner).getByRole("button", { name: "Reload" }));
    // The saved values are back, and the unsaved edit is offered from the tab's storage.
    await waitFor(() => expect(screen.getByLabelText("Take profit")).toHaveValue("10"));
    expect(screen.getByText(/^You have unsaved changes from/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Restore" }));
    expect(screen.getByLabelText("Take profit")).toHaveValue("20");
  });

  it("a stored draft from this tab is offered: Restore and Discard", async () => {
    const key = `${DRAFT_KEY_PREFIX}1`;
    const stored = { ...SOL_GRID_CONFIG, take_profit_bps: "25" };
    window.sessionStorage.setItem(
      key,
      JSON.stringify({ savedAt: Date.now() - 5000, config: stored }),
    );
    const user = userEvent.setup();
    const first = renderEditor("/grids/1");
    await screen.findByRole("heading", { name: "Edit grid — SOL" });
    expect(screen.getByText("You have unsaved changes from 5s ago.")).toBeVisible();
    expect(screen.getByLabelText("Take profit")).toHaveValue("10");
    await user.click(screen.getByRole("button", { name: "Restore" }));
    expect(screen.getByLabelText("Take profit")).toHaveValue("25");
    expect(screen.queryByText(/You have unsaved changes/)).not.toBeInTheDocument();
    // Leave this visit first. The restored draft is an unsaved edit, so this editor writes it to
    // the tab's storage once typing pauses (500 ms); left mounted, that write could land after
    // the second visit's Discard below and make the test fail on timing alone (one tab never
    // shows two editors of one grid).
    first.unmount();

    // A second visit: Discard throws the stored draft away.
    window.sessionStorage.setItem(key, JSON.stringify({ savedAt: Date.now(), config: stored }));
    renderEditor("/grids/1");
    const banners = await screen.findAllByText(/You have unsaved changes/);
    await user.click(within(banners[0]!.closest("div")!).getByRole("button", { name: "Discard" }));
    expect(window.sessionStorage.getItem(key)).toBeNull();
    // And it stays discarded: no editor still mounted writes it back after its typing pause.
    await new Promise((resolve) => setTimeout(resolve, DRAFT_WRITE_DELAY_MS + 100));
    expect(window.sessionStorage.getItem(key)).toBeNull();
  });

  it("edits are kept in sessionStorage while typing pauses", async () => {
    const { user } = await openNewSol();
    await setText(user, "Take profit", "33");
    const key = `${DRAFT_KEY_PREFIX}new:lighter:SOL-PERP`;
    await waitFor(() => expect(window.sessionStorage.getItem(key)).not.toBeNull(), CHECK_WAIT);
    const stored = JSON.parse(window.sessionStorage.getItem(key)!) as { config: GridConfig };
    expect(stored.config.take_profit_bps).toBe("33");
  });

  it("an unknown grid and an unknown market say so, with a link back", async () => {
    renderEditor("/grids/77");
    expect(await screen.findByRole("alert")).toHaveTextContent("Not found.");
    expect(screen.getByRole("link", { name: "← Grid trading" })).toHaveAttribute("href", "/grids");
  });

  it("without the venue list the editor does not open: Lighter's order cap would be unknown", async () => {
    let venuesUp = false;
    mockFetch(
      routes({
        "GET /api/venues": () =>
          venuesUp
            ? jsonResponse(200, VENUE_INFO)
            : errorResponse(500, "internal_error", "Internal server error."),
      }),
    );
    const socket = startFeed();
    renderEditor();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load venue limits: Internal server error.",
    );
    // No editor, so no preview that ignores the 30-order cap, and no Save.
    expect(screen.queryByRole("button", { name: "Save grid" })).not.toBeInTheDocument();
    venuesUp = true;
    await userEvent.setup().click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByRole("heading", { name: "New grid — SOL" });
    act(() => socket.receive(makeSolBook()));
    await waitFor(() => expect(screen.getByLabelText("Min price")).toHaveValue("104.784"));
  });

  it("a market the venue does not list", async () => {
    renderEditor("/grids/new?venue=hyperliquid&symbol=NOPE-PERP");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Unknown market NOPE-PERP on hyperliquid.",
    );
  });

  it("/grids/new without a market shows a picker that opens the editor on the chosen market", async () => {
    const user = userEvent.setup();
    renderEditor("/grids/new");
    await screen.findByRole("heading", { name: "New grid" });
    await user.selectOptions(screen.getByRole("combobox"), "lighter");
    await user.type(screen.getByPlaceholderText("search symbol…"), "sol");
    await user.click(await screen.findByRole("link", { name: /^SOL-PERP/ }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/grids/new?venue=lighter&symbol=SOL-PERP",
    );
    expect(await screen.findByRole("heading", { name: "New grid — SOL" })).toBeVisible();
  });

  // ---- leaving with unsaved changes (D-090) ----------------------------------------------------

  it("a sidebar link asks before leaving unsaved changes, and not when there are none", async () => {
    const { user } = await openNewSol();
    // Clean: the link just goes.
    await user.click(screen.getByRole("link", { name: "Grid Trading" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/grids");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("dirty: the sidebar and Back ask 'Leave without saving?'; Stay keeps the edits", async () => {
    const { user } = await openNewSol();
    await setText(user, "Take profit", "15");

    await user.click(screen.getByRole("link", { name: "Market Overview" }));
    const dialog = screen.getByRole("dialog", { name: "Leave without saving?" });
    expect(dialog).toHaveTextContent("Your changes are kept as a draft in this tab.");
    await user.click(within(dialog).getByRole("button", { name: "Stay" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/grids/new");
    expect(screen.getByLabelText("Take profit")).toHaveValue("15");

    await user.click(screen.getByRole("button", { name: "← Back" }));
    await user.click(
      within(screen.getByRole("dialog", { name: "Leave without saving?" })).getByRole("button", {
        name: "Leave",
      }),
    );
    expect(screen.getByTestId("location")).toHaveTextContent("/grids");
  });

  it("registers a beforeunload guard only while there are unsaved changes", async () => {
    const add = vi.spyOn(window, "addEventListener");
    const remove = vi.spyOn(window, "removeEventListener");
    const count = (spy: typeof add) =>
      spy.mock.calls.filter(([type]) => type === "beforeunload").length;
    const { user } = await openNewSol();
    expect(count(add)).toBe(0);
    await setText(user, "Take profit", "15");
    expect(count(add)).toBe(1);
    await setText(user, "Take profit", "16"); // still dirty: no second listener
    expect(count(add)).toBe(1);
    await user.click(screen.getByRole("button", { name: "← Back" }));
    await user.click(screen.getByRole("button", { name: "Leave" }));
    expect(count(remove)).toBe(1);
  });

  // ---- the engine check (§11.8) ----------------------------------------------------------------

  it("engine check ✓: the engine previews the exact draft, book and ticker the browser used", async () => {
    const { user } = await openNewSol();
    await enterWorkedExample(user);
    await waitFor(
      () => expect(screen.getByTestId("engine-check")).toHaveTextContent("Engine check ✓"),
      CHECK_WAIT,
    );
    const requests = fetchMock.mock.calls
      .filter(([url]) => url === "/api/grids/preview")
      .map(([, init]) => JSON.parse(String(init!.body)) as GridPreviewRequest);
    const last = requests[requests.length - 1]!;
    expect(last.config).toEqual(SOL_GRID_CONFIG);
    expect(last.market).toEqual({
      book: { bids: makeSolBook().bids, asks: makeSolBook().asks },
      ticker: null,
    });
    expect(screen.getByTestId("engine-check")).toHaveClass("text-ok");
  });

  it("engine check: a different answer is shown with the first differing field", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    mockFetch(
      routes({
        "POST /api/grids/preview": (init: RequestInit | undefined) => {
          const answer = enginePreviewResponse(
            JSON.parse(String(init?.body)) as GridPreviewRequest,
          );
          answer.result.stats.avg_cost_if_filled = "110.670";
          return jsonResponse(200, answer);
        },
      }),
    );
    const { user } = await openNewSol();
    await enterWorkedExample(user);
    const chip = screen.getByTestId("engine-check");
    await waitFor(
      () => expect(chip).toHaveTextContent("Engine check: differs (stats.avg_cost_if_filled)"),
      CHECK_WAIT,
    );
    expect(chip).toHaveClass("text-danger");
    expect(chip).toHaveAttribute("title", 'browser: "110.669"\nengine: "110.670"');
    expect(error).toHaveBeenCalled();
    // A preview the engine does not agree with cannot be saved.
    expect(saveButton()).toBeDisabled();
    expect(saveButton().parentElement).toHaveAttribute("title", ENGINE_DIFFERS_BLOCKER);
  });

  it("engine check unavailable: the engine's error is shown, muted", async () => {
    mockFetch(
      routes({
        "POST /api/grids/preview": () =>
          errorResponse(
            503,
            "market_data_disabled",
            "Market data is switched off (MARKET_DATA_ENABLED=false).",
          ),
      }),
    );
    const { user } = await openNewSol();
    await setText(user, "Take profit", "15");
    await waitFor(
      () =>
        expect(screen.getByTestId("engine-check")).toHaveTextContent(
          "Engine check unavailable: Market data is switched off (MARKET_DATA_ENABLED=false).",
        ),
      CHECK_WAIT,
    );
    expect(screen.getByTestId("engine-check")).toHaveClass("text-muted");
  });

  // ---- the chart and its overlay ---------------------------------------------------------------

  it("the chart shows the candles, and the overlay's drag and arrow keys edit the range", async () => {
    const { user } = await openNewSol();
    await waitFor(() =>
      expect(lastFakeChart().seriesOfType("Candlestick")[0]!.data.length).toBeGreaterThan(0),
    );
    // The overlay widens the price scale to the range.
    expect(
      lastFakeChart().seriesOfType("Candlestick")[0]!.options.autoscaleInfoProvider,
    ).toBeTypeOf("function");

    const top = await screen.findByRole("slider", { name: "Range top" });
    expect(top).toHaveAttribute("aria-valuetext", "115.815 +5%");
    top.focus();
    await user.keyboard("{ArrowUp}");
    await waitFor(() => expect(screen.getByLabelText("Max price")).toHaveValue("115.816"));
    await user.keyboard("{Shift>}{ArrowDown}{/Shift}");
    await waitFor(() => expect(screen.getByLabelText("Max price")).toHaveValue("115.806"));

    // Drag the bottom line to y = 300: the fake scale maps it to 105, snapped to the tick.
    const bottom = screen.getByRole("slider", { name: "Range bottom" });
    fireEvent.pointerDown(bottom, { clientY: 200, pointerId: 1 });
    fireEvent.pointerMove(bottom, { clientY: 300, pointerId: 1 });
    fireEvent.pointerUp(bottom, { clientY: 300, pointerId: 1 });
    await waitFor(() => expect(screen.getByLabelText("Min price")).toHaveValue("105"));
  });

  // ---- the right column ------------------------------------------------------------------------

  it("every setting has its ⓘ, section by section", async () => {
    await openNewSol();
    const tipsIn = (name: string) =>
      within(screen.getByRole("region", { name }))
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label") ?? "")
        .filter((n) => n.startsWith("About "));
    expect(tipsIn("The grid")).toEqual([
      "About the grid",
      "About grid type",
      "About rungs",
      "About take profit",
      "About total size",
    ]);
    expect(tipsIn("Ladder")).toEqual([
      "About ladder",
      "About rung spacing",
      "About rung placement",
    ]);
    expect(tipsIn("Capital")).toEqual([
      "About capital",
      "About shape",
      "About capital weighting",
      "About concentration",
    ]);
    expect(tipsIn("Signals — trend & momentum")).toEqual([
      "About signals — trend & momentum",
      "About when the panel is not bullish",
      "About default timeframe",
      "About agreement needed",
      "About follow the regime",
      "About indicators",
    ]);
    expect(tipsIn("Adaptation — volatility & regime")).toEqual([
      "About adaptation — volatility & regime",
      "About let the market reshape this grid",
      "About spacing from volatility",
      "About spacing from regime",
      "About capital from regime",
      "About weighting from momentum",
      "About take-profit from regime",
    ]);
    expect(tipsIn("Risk")).toEqual([
      "About risk",
      "About stop loss",
      "About max position",
      "About max open orders",
      "About activation band",
      "About post-only cushion",
      "About park far exits",
    ]);
    expect(tipsIn("Grid editor")).toEqual([
      "About leverage",
      "About account",
      "About sub-account id",
      "About save grid",
    ]);
    // Every ⓘ on the page has its own name.
    const all = screen
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? "")
      .filter((n) => n.startsWith("About "));
    expect(new Set(all).size).toBe(all.length);
    expect(screen.getByRole("button", { name: "About stop loss" })).toHaveAccessibleDescription(
      GRID_TIPS.stopLoss,
    );
  });

  it("the Advisor is not built yet: its button is disabled and says when it arrives", async () => {
    await openNewSol();
    const analyse = screen.getByRole("button", { name: "Analyse market" });
    expect(analyse).toBeDisabled();
    expect(analyse).toHaveAccessibleDescription(GRID_TIPS.advisor);
    expect(GRID_TIPS.advisor).toBe(
      "Suggests a range and rung count from recent volatility; it arrives in Phase 9.",
    );
  });

  it("advanced settings count as 'N set', add their tags, and the sections remember open / closed", async () => {
    const { user } = await openNewSol();
    expect(screen.getByTestId("advanced-set")).toHaveTextContent("0 set");
    await user.selectOptions(screen.getByLabelText("Shape"), "bid_ask");
    fireEvent.change(screen.getByLabelText("Concentration"), { target: { value: "20" } });
    fireEvent.change(screen.getByLabelText("Rung placement"), { target: { value: "-40" } });
    await setText(user, "Max position", "300");
    await setText(user, "Stop loss", "150");
    await user.click(screen.getByRole("button", { name: "+ Add indicator" }));
    expect(screen.getByTestId("advanced-set")).toHaveTextContent("6 set");
    expect(screen.getAllByTestId("summary-tag").map((t) => t.textContent)).toEqual([
      "SIGNALS 1",
      "MAX POS $300",
      // Lighter's cap of 30 cannot limit 12 rungs, so there is no order tag.
      "BID ASK",
      "CONCENTRATED 20%",
      "PACKED LOW 40%",
      "STOP 150 BPS",
    ]);
    expect(screen.getByText("Trend · EMA")).toBeVisible();
    expect(screen.getByLabelText("Rung placement")).toHaveAttribute(
      "aria-valuetext",
      "packed low 40%",
    );

    // Close LADDER and the whole Advanced block; both are remembered.
    await user.click(screen.getByRole("button", { name: "Show or hide ladder" }));
    expect(screen.queryByLabelText("Rung placement")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    expect(screen.queryByRole("region", { name: "Risk" })).not.toBeInTheDocument();
    expect(JSON.parse(window.localStorage.getItem(GRID_EDITOR_PREFS_KEY)!)).toMatchObject({
      ladder: false,
      advanced: false,
      risk: true,
    });
  });

  it("switching to manual spacing and to a bin grid uses the grid maths' conversions", async () => {
    const { user } = await openNewSol();
    await user.click(screen.getByRole("button", { name: "Set the rung spacing in bps" }));
    expect(screen.getByLabelText("Rung spacing")).toHaveValue(stat("Gap").replace(" bps", ""));
    expect(screen.getByLabelText("Rungs")).toHaveAttribute("readonly");
    expect(screen.getAllByTestId("summary-tag").map((t) => t.textContent)).toContain(
      "MANUAL SPACING",
    );
    await user.click(
      screen.getByRole("button", { name: "Auto spacing: set the rung count instead" }),
    );
    expect(screen.getByLabelText("Rungs")).not.toHaveAttribute("readonly");

    // To bin: the anchor is the range's bottom, the bin step the gap rounded to whole bps.
    const step = roundForDisplay(stat("Gap").replace(" bps", ""), 0);
    await user.selectOptions(screen.getByLabelText("Grid type"), "bin");
    expect(screen.queryByLabelText("Min price")).not.toBeInTheDocument();
    expect(screen.getByTestId("bin-anchor")).toHaveTextContent("104.784");
    expect(screen.getByLabelText("Bin step")).toHaveValue(step);
    const bins = () => screen.getByText(/^bins -?\d+ … \d+/).textContent;
    const before = bins();
    await user.click(screen.getByRole("button", { name: "Add a bin at the top" }));
    expect(bins()).not.toBe(before);
    await user.click(screen.getByRole("button", { name: "Shift every bin up" }));
    expect(screen.getAllByTestId("summary-tag").map((t) => t.textContent)).toContain(
      `BIN ${step} BPS`,
    );
    expect(screen.getByTestId("summary-headline")).toHaveTextContent("· Bin");

    await user.selectOptions(screen.getByLabelText("Grid type"), "dynamic");
    expect(screen.getByLabelText("Mode")).toHaveValue("trailing");
    expect(screen.getByLabelText("Trailing trigger")).toHaveValue("50");
  });

  it("opens a saved bin grid with its bin controls", async () => {
    renderEditor("/grids/3");
    expect(await screen.findByRole("heading", { name: "Edit grid — LIT/USDC" })).toBeVisible();
    expect(screen.getByTestId("bin-anchor")).toHaveTextContent("3.9782");
    expect(screen.getByLabelText("Bin step")).toHaveValue(
      String(LIT_BIN_CONFIG.bins!.bin_step_bps),
    );
    // Spot: no leverage input.
    expect(screen.queryByLabelText("Leverage")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Rungs")).toHaveValue("10");
  });
});

// ---- a running grid (Phase 4 §12.5) -------------------------------------------------------------

describe("GridEditorPage: a running grid (Phase 4)", () => {
  beforeEach(() => {
    FakeSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeSocket);
    resetFeedStore();
    resetMarketStore();
    resetFakeCharts();
    resetNavGuard();
    window.localStorage.clear();
    window.sessionStorage.clear();
  });
  afterEach(() => getFeedClient().stop());

  /** Grid 1 (the worked example) switched on and running, with the contract's figures. */
  const RUNNING_SOL = makeGridOut(1, SOL_GRID_CONFIG, {
    enabled: true,
    status: "running",
    runtime: makeRunningRuntime(),
  });

  /** An armed engine: the state a `running` grid's status says it was derived in. */
  const ARMED_STATUS = makeStatus({
    engine: {
      ...makeStatus().engine,
      armed: true,
      arm_state: "armed",
      armed_since: "2026-10-11T12:00:30.000Z",
    },
  });

  function runningRoutes(overrides = {}, grid: GridOut = RUNNING_SOL) {
    return {
      "GET /api/system/status": () => jsonResponse(200, ARMED_STATUS),
      "GET /api/venues": () => jsonResponse(200, VENUE_INFO),
      ...marketRoutes(),
      ...gridRoutes([grid, SAVED_GRIDS[1]!, SAVED_GRIDS[2]!]),
      ...overrides,
    };
  }

  /** Open grid 1's editor with the worked example's book. */
  async function openRunningSol() {
    const socket = startFeed();
    const view = renderEditor("/grids/1");
    await screen.findByRole("heading", { name: "Edit grid — SOL" });
    act(() => socket.receive(makeSolBook()));
    return { socket, user: userEvent.setup(), ...view };
  }

  const splitBar = () => screen.getByRole("img", { name: /^Resting now/ });
  /** The dollar amounts of the split bar's accessible name, in order. */
  const splitAmounts = () =>
    [
      ...splitBar()
        .getAttribute("aria-label")!
        .matchAll(/\$([\d,]+)/g),
    ].map((m) => BigInt(m[1]!.replaceAll(",", "")));
  const barStatuses = () =>
    screen.getAllByTestId("rung-bar").map((bar) => bar.getAttribute("data-status"));

  it("warns that saving a running grid applies at once", async () => {
    mockFetch(runningRoutes());
    await openRunningSol();
    const banner = await screen.findByTestId("running-banner");
    expect(banner).toHaveTextContent(
      "This grid is running (running). Saving applies the new settings at once: its bids are cancelled and re-placed from the new ladder; held positions keep their take-profits.",
    );
  });

  it("a switched-off grid has no running banner and polls no runtime", async () => {
    const fetchMock = mockFetch(runningRoutes({}, makeGridOut(1, SOL_GRID_CONFIG)));
    await openRunningSol();
    await waitFor(() => expect(callsTo(fetchMock, "/api/grids")).toBeGreaterThan(0));
    expect(screen.queryByTestId("running-banner")).not.toBeInTheDocument();
    // A plain "stopped" grid has nothing to explain either.
    expect(screen.queryByTestId("status-banner")).not.toBeInTheDocument();
    expect(callsTo(fetchMock, "/api/grids/1/runtime")).toBe(0);
    expect(screen.queryByTestId("running-line")).not.toBeInTheDocument();
  });

  // The status legend says "open the grid to see why": the editor shows the engine's reason
  // (Phase 4 review; before, it was only a mouse-hover title on the list's pill).
  it("the running banner gives the engine's reason for the grid's status", async () => {
    const failing = makeGridOut(1, SOL_GRID_CONFIG, {
      enabled: true,
      status: "error",
      runtime: makeRunningRuntime({
        status: "error",
        mode: "error",
        status_reason: "Lighter rejected the order: price below the band.",
      }),
    });
    mockFetch(runningRoutes({}, failing));
    await openRunningSol();
    // An `error` status alone does not say whether the engine is armed: the text settles once
    // the engine's status is read (armed here).
    const banner = await screen.findByTestId("running-banner");
    await waitFor(() =>
      expect(banner).toHaveTextContent(
        "This grid is running (error: Lighter rejected the order: price below the band). Saving applies the new settings at once: its bids are cancelled and re-placed from the new ladder; held positions keep their take-profits.",
      ),
    );
  });

  // Phase 4 review: a save cancels the grid's bids in any arm state, and a DISARMED engine
  // places none until the arm. The banner promised re-placed bids also after a restart.
  const DISARMED_TAIL =
    "Saving applies the new settings now: its resting bids are cancelled, and the new ladder's bids are placed only once you arm; held positions keep the take-profits they have resting.";

  it("disarmed: the banner says saving cancels the bids and places new ones only once you arm", async () => {
    const disarmed = makeGridOut(1, SOL_GRID_CONFIG, {
      enabled: true,
      status: "disarmed",
      runtime: makeRunningRuntime({
        status: "disarmed",
        mode: "observe",
        status_reason: "The engine is disarmed: nothing is placed.",
      }),
    });
    mockFetch(
      runningRoutes({ "GET /api/system/status": () => jsonResponse(200, makeStatus()) }, disarmed),
    );
    await openRunningSol();
    const banner = await screen.findByTestId("running-banner");
    expect(banner).toHaveTextContent(
      `This grid is switched on (disarmed: The engine is disarmed: nothing is placed). ${DISARMED_TAIL}`,
    );
    expect(banner).not.toHaveTextContent("This grid is running");
    expect(banner).not.toHaveTextContent("re-placed");
  });

  it("disarmed engine, a grid whose status does not say it: the engine's arm state decides", async () => {
    const down = makeGridOut(1, SOL_GRID_CONFIG, {
      enabled: true,
      status: "venue_down",
      runtime: makeRunningRuntime({
        status: "venue_down",
        mode: "observe",
        status_reason: "No live order book: nothing new is placed.",
      }),
    });
    mockFetch(
      runningRoutes({ "GET /api/system/status": () => jsonResponse(200, makeStatus()) }, down),
    );
    await openRunningSol();
    const banner = await screen.findByTestId("running-banner");
    await waitFor(() =>
      expect(banner).toHaveTextContent(
        `This grid is switched on (venue_down: No live order book: nothing new is placed) and the engine is disarmed. ${DISARMED_TAIL}`,
      ),
    );
  });

  it("a switched-off grid whose stop loss fired says so, with the engine's reason", async () => {
    const stopped = makeGridOut(1, SOL_GRID_CONFIG, {
      enabled: false,
      status: "stop_loss_hit",
      runtime: makeRuntime({
        status: "stop_loss_hit",
        status_reason: "The stop loss fired; switch the grid on to restart.",
        stop_state: "hit",
      }),
    });
    mockFetch(runningRoutes({}, stopped));
    await openRunningSol();
    const banner = await screen.findByTestId("status-banner");
    expect(banner).toHaveTextContent(
      "This grid is switched off (stop_loss_hit: The stop loss fired; switch the grid on to restart).",
    );
    expect(banner).toHaveAttribute("role", "status");
    expect(banner).toHaveClass("text-danger");
    expect(screen.queryByTestId("running-banner")).not.toBeInTheDocument();
  });

  it("shows the live rungs while the draft is the running config: resting, holding, waiting", async () => {
    mockFetch(runningRoutes());
    await openRunningSol();
    // 4 bids resting, 1 rung holding (its take-profit rests), 7 waiting (makeRuntimeDetail).
    expect(await screen.findByTestId("running-line")).toHaveTextContent(
      "Running: 4 resting · 1 holding · 0 parked · 14 cycles",
    );
    await waitFor(() => {
      const statuses = barStatuses();
      expect(statuses.filter((s) => s === "resting")).toHaveLength(4);
      expect(statuses.filter((s) => s === "holding")).toHaveLength(1);
      expect(statuses.filter((s) => s === "waiting")).toHaveLength(7);
    });
    // A holding bar is amber (its own token), never the resting blue.
    const holding = screen
      .getAllByTestId("rung-bar")
      .find((bar) => bar.getAttribute("data-status") === "holding")!;
    expect(holding).toHaveAttribute("fill", "var(--color-holding)");

    // The split bar: resting now (the live bids), holding $42 (the inventory's cost), waiting,
    // out of the grid's $500, in whole dollars that add up.
    expect(splitBar().getAttribute("aria-label")).toMatch(
      /^Resting now \$\d+, holding \$42, waiting \$\d+, total \$500$/,
    );
    const [resting, held, waiting, total] = splitAmounts();
    expect(resting! + held! + waiting!).toBe(total);
    expect(screen.getByTestId("capital-split-holding")).toBeInTheDocument();
    expect(screen.getByTestId("capital-split-panel")).toHaveTextContent(/holding\s*\$42/);
  });

  it("a settling rung (a fill still being applied) is drawn as holding and counted apart", async () => {
    mockFetch(
      runningRoutes({
        "GET /api/grids/1/runtime": () =>
          jsonResponse(
            200,
            makeRuntimeDetail(1, { 0: "bidding", 1: "settling", 2: "parked" }, { cycles: 3 }),
          ),
      }),
    );
    await openRunningSol();
    expect(await screen.findByTestId("running-line")).toHaveTextContent(
      "Running: 4 resting · 0 holding · 1 parked · 3 cycles · 1 settling",
    );
    await waitFor(() => expect(barStatuses().filter((s) => s === "holding")).toHaveLength(2));
    expect(barStatuses().filter((s) => s === "resting")).toHaveLength(1);
  });

  it("once the draft differs from the running config, the draft's preview shows again", async () => {
    mockFetch(runningRoutes());
    const { user } = await openRunningSol();
    await screen.findByTestId("running-line");
    await setText(user, "Take profit", "15");
    await waitFor(() => expect(screen.queryByTestId("running-line")).not.toBeInTheDocument());
    expect(splitBar().getAttribute("aria-label")).toMatch(
      /^Resting now \$\d+, waiting \$\d+, total \$500$/,
    );
    expect(screen.queryByTestId("capital-split-holding")).not.toBeInTheDocument();
    expect(barStatuses().every((s) => s === "resting" || s === "waiting")).toBe(true);
    // Still running: the warning stays while the draft is open.
    expect(screen.getByTestId("running-banner")).toBeVisible();
  });

  it("a 409 grid_busy on Save goes to the issues list and keeps the draft", async () => {
    const message = "Grid 1 is finishing its stop loss; save again once it has finished.";
    mockFetch(
      runningRoutes({ "PUT /api/grids/1": () => errorResponse(409, "grid_busy", message) }),
    );
    const { user } = await openRunningSol();
    await screen.findByTestId("running-line");
    await setText(user, "Take profit", "15");
    await user.click(saveButton());
    const issues = await screen.findByRole("region", { name: "Issues" });
    expect(await within(issues).findByText(message)).toBeVisible();
    expect(screen.getByLabelText("Take profit")).toHaveValue("15");
    expect(screen.queryByText(SAVED_RUNNING)).not.toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/grids/1");
    expect(saveButton()).toBeEnabled(); // it can be saved again once the stop has finished
  });

  it("a 409 grid_stop_would_fire on Save asks; only Save anyway sends confirm_stop", async () => {
    const message =
      "Grid 1: with these settings the stop loss would be 110.58, at or above the price 110.3: it would fire at once and sell the 0.4 SOL the grid holds. Move the range or the stop loss below the price, or save again with confirm_stop=true to accept that.";
    const base: Record<string, (init: RequestInit | undefined) => Response | Promise<Response>> =
      runningRoutes();
    const fetchMock = mockFetch({
      ...base,
      "PUT /api/grids/1": () => errorResponse(409, "grid_stop_would_fire", message),
      "PUT /api/grids/1?confirm_stop=true": base["PUT /api/grids/1"]!,
    });
    const { user } = await openRunningSol();
    await screen.findByTestId("running-line");
    await setText(user, "Take profit", "15");
    await user.click(saveButton());
    const ask = await screen.findByTestId("stop-would-fire");
    expect(ask).toHaveTextContent(message);
    expect(screen.queryByText(SAVED_RUNNING)).not.toBeInTheDocument();
    const puts = () =>
      fetchMock.mock.calls
        .filter(([, init]) => (init as RequestInit | undefined)?.method === "PUT")
        .map(([input]) => String(input));
    expect(puts()).toEqual(["/api/grids/1"]);

    await user.click(within(ask).getByRole("button", { name: SAVE_ANYWAY }));
    expect(await screen.findByText(SAVED_RUNNING)).toBeVisible();
    expect(puts()).toEqual(["/api/grids/1", "/api/grids/1?confirm_stop=true"]);
    expect(screen.queryByTestId("stop-would-fire")).not.toBeInTheDocument();
  });

  it("Save anyway is not offered once the settings changed after the stop warning", async () => {
    const message = "Grid 1: the stop would fire. Move the range or the stop loss below the price.";
    mockFetch(
      runningRoutes({
        "PUT /api/grids/1": () => errorResponse(409, "grid_stop_would_fire", message),
      }),
    );
    const { user } = await openRunningSol();
    await screen.findByTestId("running-line");
    await setText(user, "Take profit", "15");
    await user.click(saveButton());
    const ask = await screen.findByTestId("stop-would-fire");
    expect(within(ask).getByRole("button", { name: SAVE_ANYWAY })).toBeVisible();
    await setText(user, "Take profit", "16");
    expect(within(ask).queryByRole("button", { name: SAVE_ANYWAY })).not.toBeInTheDocument();
    expect(ask).toHaveTextContent("The settings changed since: Save checks them again.");
  });

  it("saving a running grid says it now runs with the new settings", async () => {
    mockFetch(runningRoutes());
    const { user } = await openRunningSol();
    await screen.findByTestId("running-line");
    await setText(user, "Take profit", "15");
    await user.click(saveButton());
    expect(await screen.findByText(SAVED_RUNNING)).toBeVisible();
  });

  it("a spot grid is checked against the spot maker fee, not the perp one (§10.14)", async () => {
    // Paper mode on Lighter Premium-like fees that differ by market type: the editor must use the
    // spot fee for LIT/USDC, as the engine's Save check does, or the engine check would differ.
    const venues = VENUE_INFO.map((v) =>
      v.id === "lighter"
        ? { ...v, maker_fee: "0", maker_fee_by_type: { perp: "0", spot: "0.001" } }
        : v,
    );
    mockFetch({
      ...runningRoutes(),
      "GET /api/venues": () => jsonResponse(200, venues),
    });
    renderEditor("/grids/3");
    expect(await screen.findByRole("heading", { name: "Edit grid — LIT/USDC" })).toBeVisible();
    // 10 bps on the buy, and 10 bps of the 35 bps higher sell price: 20.035, rounded up.
    await waitFor(() => expect(stat("Fees per cycle")).toBe("20.04 bps"));
  });
});
