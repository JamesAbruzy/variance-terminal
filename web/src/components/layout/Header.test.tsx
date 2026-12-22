import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { VenueHealth } from "../../api/types";
import { CURRENT_CONTEXT } from "../../lib/venues";
import { resetFeedStore, useFeedStore } from "../../store/feed";
import {
  VENUE_IDS,
  callsOf,
  engineRoutes,
  errorResponse,
  heartbeatEngine,
  jsonResponse,
  makeEngineControl,
  makeHeartbeat,
  makeStatus,
  mockFetch,
} from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import {
  KILL_NO_LEASE_TEXT,
  KILL_RUNNING_TITLE,
  KILL_TEXT,
  KILL_TITLE,
  KillBanner,
} from "../engine/KillSwitch";
import { Header } from "./Header";

type VenueId = VenueHealth["id"];

const SERVER_TIME = makeStatus().server_time;
/** The server's clock `ms` before it sent the status, as an ISO string. */
const serverTimeMinus = (ms: number) => new Date(Date.parse(SERVER_TIME) - ms).toISOString();

/**
 * Status where the listed venues are connected with the given latency (ms). Connected venues were
 * heard from as the status was sent (fresh), unless `heardAgoMs` says otherwise (null = never).
 */
function statusWith(
  connected: Partial<Record<VenueId, number | null>>,
  heardAgoMs: Partial<Record<VenueId, number | null>> = {},
) {
  const lastHeardAt = (id: VenueId) => {
    if (!(id in connected)) return null;
    const ago = id in heardAgoMs ? heardAgoMs[id]! : 0;
    return ago === null ? null : serverTimeMinus(ago);
  };
  return makeStatus({
    venues: VENUE_IDS.map((id) => ({
      id,
      connected: id in connected,
      latency_ms: connected[id] ?? null,
      last_heard_at: lastHeardAt(id),
    })),
  });
}

function renderHeader(status = makeStatus()) {
  mockFetch({ "GET /api/system/status": () => jsonResponse(200, status) });
  return renderWithProviders(<Header />, { route: "/grids" });
}

const chipTitles = (group: HTMLElement) =>
  Array.from(group.children, (chip) => chip.getAttribute("title"));

describe("Header venue chips", () => {
  beforeEach(() => resetFeedStore());

  it("collapses all 7 not-connected venues into one 'n/c' chip that names them", async () => {
    renderHeader();
    const group = screen.getByRole("group", { name: "Venue connections" });

    expect(chipTitles(group)).toEqual([
      "Not connected: Hyperliquid, Lighter, Variational, RISEx, Binance, OKX, Bybit",
    ]);
    expect(within(group).getByText("n/c")).toBeInTheDocument();
    expect(within(group).getByText("7")).toBeInTheDocument();
    // Screen readers get a full sentence instead of "7 n/c".
    expect(
      within(group).getByText(
        "7 venues not connected: Hyperliquid, Lighter, Variational, RISEx, Binance, OKX, Bybit",
      ),
    ).toBeInTheDocument();
    // Still the same once the (all n/c) status has arrived.
    expect(await screen.findByText("PAPER")).toBeInTheDocument();
    expect(group.children).toHaveLength(1);
  });

  it("gives each connected venue its own chip, in registry order, and summarises the rest", async () => {
    renderHeader(statusWith({ bybit: 1234, lighter: 40, binance: null }));
    const group = screen.getByRole("group", { name: "Venue connections" });

    expect(await within(group).findByText("Lighter")).toBeInTheDocument();
    expect(chipTitles(group)).toEqual([
      "Lighter: connected · 0.0s",
      "Binance: connected · —", // connected, but no latency measured yet
      "Bybit: connected · 1.2s",
      "Not connected: Hyperliquid, Variational, RISEx, OKX",
    ]);
    expect(within(group).getByText("1.2s")).toBeInTheDocument();
    expect(within(group).getByText("4")).toBeInTheDocument();
  });

  it("marks a connected venue that has gone silent as stale: amber dot, the word, age in title", async () => {
    // The adapter still says connected (socket open), but nothing has arrived for 7 s, so its
    // book and latency may be frozen. It keeps its own chip; only the n/c chip is for venues
    // that are not connected.
    renderHeader(statusWith({ lighter: 40, binance: 50 }, { lighter: 7_000 }));
    const group = screen.getByRole("group", { name: "Venue connections" });

    const lighter = (await within(group).findByText("Lighter")).parentElement!;
    expect(lighter).toHaveAttribute(
      "title",
      "Lighter: stale · connected, but last heard 7s ago (over 5 s) · last latency 0.0s",
    );
    expect(within(lighter).getByText("stale")).toHaveClass("text-warn");
    expect(lighter.querySelector("[data-tone]")).toHaveAttribute("data-tone", "amber");
    // The frozen latency is not shown as if it were current.
    expect(within(lighter).queryByText("0.0s")).not.toBeInTheDocument();

    const binance = within(group).getByText("Binance").parentElement!;
    expect(binance).toHaveAttribute("title", "Binance: connected · 0.1s");
    expect(binance.querySelector("[data-tone]")).toHaveAttribute("data-tone", "green");
    expect(within(binance).queryByText("stale")).not.toBeInTheDocument();
  });

  it("treats a connected venue that was never heard from as stale, not healthy", async () => {
    renderHeader(statusWith({ bybit: 20 }, { bybit: null }));
    const group = screen.getByRole("group", { name: "Venue connections" });
    const bybit = (await within(group).findByText("Bybit")).parentElement!;
    expect(bybit).toHaveAttribute(
      "title",
      "Bybit: stale · connected, but never heard from · last latency 0.0s",
    );
    expect(bybit.querySelector("[data-tone]")).toHaveAttribute("data-tone", "amber");
    expect(within(bybit).getByText("stale")).toBeVisible();
  });

  it("shows no summary chip when every venue is connected", async () => {
    renderHeader(statusWith(Object.fromEntries(VENUE_IDS.map((id) => [id, 0]))));
    const group = screen.getByRole("group", { name: "Venue connections" });
    expect(await within(group).findByText("Bybit")).toBeInTheDocument();
    expect(group.children).toHaveLength(7);
    expect(within(group).queryByText("n/c")).not.toBeInTheDocument();
  });

  it("reads the profile and account chips from CURRENT_CONTEXT (same as the sidebar)", () => {
    renderHeader();
    const profile = screen.getByTitle("Profile (switching profiles arrives later)");
    expect(profile).toHaveTextContent(`profile${CURRENT_CONTEXT.profile}`);
    expect(profile).toHaveTextContent("profiledefault");
    const account = screen.getByTitle(
      "Account: grids use the engine's main account. Per-grid sub-accounts and switching arrive in Phase 5.",
    );
    expect(account).toHaveTextContent(`account${CURRENT_CONTEXT.account}`);
    expect(account).toHaveTextContent("accountmain"); // the engine's real label, not a made-up one
    // The reference's own names ("arb", "grid") are not copied (D-032): "arb" would read as
    // the Arbitrage strategy.
    expect(screen.getByRole("banner")).not.toHaveTextContent(/\barb\b|\bgrid\b/);
  });
});

describe("Header layout at narrow widths", () => {
  beforeEach(() => resetFeedStore());

  // jsdom has no layout and no media queries, so these check the structure and the breakpoint
  // classes that make the layout safe (D-029, ARCHITECTURE §9.5); real pixel widths need a
  // browser.
  it("lets only the venue scroller shrink: every other header item is shrink-0", () => {
    renderHeader();
    const header = screen.getByRole("banner");
    const scroller = screen.getByRole("group", { name: "Venue connections" });
    // The feed chip is a sibling of the scroller, not inside a shrinking wrapper, so a narrow
    // window can never draw the right-hand group on top of it.
    const feed = within(header).getByText("feed").parentElement!;
    expect(feed.parentElement).toBe(header);
    expect(scroller.parentElement).toBe(header);

    // (No modal is open here, so every child of the header is part of the bar itself.)
    for (const item of Array.from(header.children)) {
      if (item === scroller) {
        expect(item).toHaveClass("min-w-0");
        expect(item).not.toHaveClass("shrink-0");
      } else {
        expect(item).toHaveClass("shrink-0");
      }
    }
  });

  it("collapses the right-hand items in the D-029 order: profile < xl, account < lg, '+' < md", () => {
    renderHeader();
    // 1. Below xl (1280 px): the profile chip goes first (it is a fixed "default" for now).
    const profile = screen.getByTitle("Profile (switching profiles arrives later)");
    expect(profile).toHaveClass("max-xl:hidden");
    expect(profile.className).not.toMatch(/max-lg:hidden/);
    // 2. Below lg (1024 px): the account chip too (the sidebar still shows the account).
    expect(screen.getByTitle(/^Account: grids use/)).toHaveClass("max-lg:hidden");

    // 3. Below md (768 px): "+ Add account" shrinks to "+". The button itself never hides, and
    // its accessible name and title stay "Add account" at every width.
    const add = screen.getByRole("button", { name: "Add account" });
    expect(add).toHaveAttribute("title", "Add account");
    expect(add.className).not.toMatch(/hidden/);
    expect(add).toHaveTextContent("+Add account"); // wide window: "+" then the words
    const plus = within(add).getByText("+");
    expect(plus.className).not.toMatch(/hidden/);
    expect(within(add).getByText("Add account")).toHaveClass("max-md:hidden");
  });

  it("never hides the feed chip, the mode badge, the kill switch or the API keys button", async () => {
    renderHeader();
    const badge = await screen.findByText("PAPER");
    const feed = within(screen.getByRole("banner")).getByText("feed").parentElement!;
    const keys = screen.getByRole("button", { name: "API keys" });
    const kill = screen.getByRole("button", { name: "Kill switch" });
    for (const el of [badge, feed, kill, keys]) {
      expect(el.className).not.toMatch(/hidden/);
      // ...and nothing they sit in hides them either (up to the header itself).
      for (let p = el.parentElement; p && p.tagName !== "HEADER"; p = p.parentElement) {
        expect(p.className).not.toMatch(/hidden/);
      }
    }
  });
});

describe("Header feed chip", () => {
  beforeEach(() => resetFeedStore());

  /** The chip holding the word "feed" (it sits outside the venue scroller). */
  const feedChip = () => within(screen.getByRole("banner")).getByText("feed").parentElement!;

  it("red: spells out 'offline' next to the dot, so colour is not the only signal", () => {
    renderHeader(); // resetFeedStore() leaves the socket closed
    expect(within(feedChip()).getByText("offline")).toBeVisible();
    expect(within(feedChip()).getByText("offline")).toHaveClass("text-danger");
    expect(screen.getByRole("img", { name: /Feed offline/ })).toBeInTheDocument();
  });

  it("amber: says 'stale' while the socket is open but no heartbeat has arrived", () => {
    renderHeader();
    act(() => useFeedStore.setState({ wsState: "open", lastHeartbeatAt: null }));
    expect(within(feedChip()).getByText("stale")).toHaveClass("text-warn");
    expect(within(feedChip()).queryByText("offline")).not.toBeInTheDocument();
  });

  it("green: just '● feed' like the reference, and never the word 'live'", () => {
    renderHeader();
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1),
      }),
    );
    expect(feedChip()).toHaveTextContent(/^feed$/);
    expect(screen.getByRole("img", { name: /Feed connected/ })).toBeInTheDocument();
    expect(screen.queryByText(/live/i)).not.toBeInTheDocument();
  });
});

describe("Header venue chips that do not fit", () => {
  // jsdom has no layout, so fake one: a 130px wide scroller holding 60px chips, plus a
  // ResizeObserver that measures as soon as it starts observing (like a real one).
  const CHIP_W = 60;
  const VIEW_W = 130;
  let scrollLeft = 0;

  const isScroller = (el: Element) => el.getAttribute("aria-label") === "Venue connections";
  const rect = (left: number, right: number) =>
    ({
      left,
      right,
      x: left,
      y: 0,
      top: 0,
      bottom: 20,
      width: right - left,
      height: 20,
    }) as DOMRect;

  beforeEach(() => {
    resetFeedStore();
    scrollLeft = 0;
    vi.stubGlobal(
      "ResizeObserver",
      class {
        private readonly callback: ResizeObserverCallback;
        constructor(callback: ResizeObserverCallback) {
          this.callback = callback;
        }
        observe() {
          this.callback([], this as unknown as ResizeObserver);
        }
        unobserve() {}
        disconnect() {}
      },
    );
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (
      this: Element,
    ) {
      if (isScroller(this)) return rect(0, VIEW_W);
      const parent = this.parentElement;
      if (parent && isScroller(parent)) {
        const i = Array.from(parent.children).indexOf(this);
        return rect(i * CHIP_W - scrollLeft, (i + 1) * CHIP_W - scrollLeft);
      }
      return rect(0, 0);
    });
    vi.spyOn(Element.prototype, "scrollWidth", "get").mockImplementation(function (this: Element) {
      return isScroller(this) ? this.children.length * CHIP_W : 0;
    });
    vi.spyOn(Element.prototype, "clientWidth", "get").mockImplementation(function (this: Element) {
      return isScroller(this) ? VIEW_W : 0;
    });
    vi.spyOn(Element.prototype, "scrollLeft", "get").mockImplementation(function (this: Element) {
      return isScroller(this) ? scrollLeft : 0;
    });
  });

  it("fades the cut-off edge and shows a +N chip that lists and scrolls to the hidden venues", async () => {
    const user = userEvent.setup();
    renderHeader(statusWith(Object.fromEntries(VENUE_IDS.map((id) => [id, 100]))));
    const group = screen.getByRole("group", { name: "Venue connections" });
    await within(group).findByText("Bybit");

    // Hyperliquid (0-60) and Lighter (60-120) fit in 130px; the other five do not.
    const more = screen.getByRole("button", { name: "Scroll to 5 hidden venue chips" });
    expect(more).toHaveTextContent("+5");
    expect(more).toHaveAttribute(
      "title",
      [
        "Out of view:",
        "Variational: connected · 0.1s",
        "RISEx: connected · 0.1s",
        "Binance: connected · 0.1s",
        "OKX: connected · 0.1s",
        "Bybit: connected · 0.1s",
      ].join("\n"),
    );
    expect(group.className).toContain("[mask-image:linear-gradient(to_right,black_calc(100%-16px)");
    // The +N chip sits outside the scroller, so it can never be scrolled away itself.
    expect(group).not.toContainElement(more);

    const scrollTo = vi.fn();
    group.scrollTo = scrollTo;
    await user.click(more);
    expect(scrollTo).toHaveBeenCalledWith({ left: 7 * CHIP_W, behavior: "smooth" });

    // Scrolled to the end: now the first five are out of view on the left.
    scrollLeft = 7 * CHIP_W - VIEW_W;
    fireEvent.scroll(group);
    expect(screen.getByRole("button", { name: "Scroll to 5 hidden venue chips" })).toHaveAttribute(
      "title",
      expect.stringContaining("Hyperliquid: connected · 0.1s"),
    );
    expect(group.className).toContain(
      "[mask-image:linear-gradient(to_right,transparent,black_16px)]",
    );
    await user.click(screen.getByRole("button", { name: "Scroll to 5 hidden venue chips" }));
    expect(scrollTo).toHaveBeenLastCalledWith({ left: 0, behavior: "smooth" });
  });

  it("turns the +N chip amber when a hidden venue is stale, so a narrow window cannot hide it", async () => {
    // Bybit is the last chip (out of view) and has been silent for 9 s.
    renderHeader(
      statusWith(Object.fromEntries(VENUE_IDS.map((id) => [id, 100])), { bybit: 9_000 }),
    );
    await within(screen.getByRole("group", { name: "Venue connections" })).findByText("Bybit");

    const more = screen.getByRole("button", { name: "Scroll to 5 hidden venue chips (1 stale)" });
    expect(more).toHaveTextContent("+5");
    expect(more).toHaveClass("text-warn");
    expect(more.querySelector("[data-tone]")).toHaveAttribute("data-tone", "amber");
    expect(more).toHaveAttribute(
      "title",
      expect.stringContaining("Bybit: stale · connected, but last heard 9s ago (over 5 s)"),
    );
  });

  it("keeps the +N chip neutral when every hidden venue is fresh", async () => {
    renderHeader(statusWith(Object.fromEntries(VENUE_IDS.map((id) => [id, 100]))));
    await within(screen.getByRole("group", { name: "Venue connections" })).findByText("Bybit");
    const more = screen.getByRole("button", { name: "Scroll to 5 hidden venue chips" });
    expect(more).toHaveClass("text-muted");
    expect(more.querySelector("[data-tone]")).toBeNull();
  });

  it("shows no +N chip and no fade when the chips fit", async () => {
    renderHeader(); // one "7 n/c" chip, 60px wide
    expect(await screen.findByText("PAPER")).toBeInTheDocument();
    const group = screen.getByRole("group", { name: "Venue connections" });
    expect(screen.queryByRole("button", { name: /hidden venue chips/ })).not.toBeInTheDocument();
    expect(group.className).not.toContain("mask-image");
  });
});

describe("Header kill switch (Phase 4, D-126)", () => {
  beforeEach(() => resetFeedStore());

  /** The header with the engine's routes; `kill` answers POST /api/engine/kill. */
  function renderWithKill(kill: () => Response = () => jsonResponse(202, makeEngineControl())) {
    const fetchMock = mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...engineRoutes(),
      "POST /api/engine/kill": kill,
    });
    return { fetchMock, ...renderWithProviders(<Header />, { route: "/grids" }) };
  }

  it("sits between the mode badge and API keys, outlined in the danger colour", async () => {
    renderWithKill();
    const badge = await screen.findByText("PAPER");
    const kill = screen.getByRole("button", { name: "Kill switch" });
    const keys = screen.getByRole("button", { name: "API keys" });
    expect(badge.compareDocumentPosition(kill) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(kill.compareDocumentPosition(keys) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(kill).toHaveClass("border-danger", "text-danger", "shrink-0");
    expect(kill).toHaveAttribute("title", KILL_TITLE);
    // Below lg only the icon shows (the words hide); the button itself never hides (D-029).
    expect(within(kill).getByText("Kill switch")).toHaveClass("max-lg:hidden");
    expect(kill.className).not.toMatch(/hidden/);
    expect(kill.querySelector("svg")).not.toBeNull();
    expect(kill.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
  });

  it("asks first: Keep running sends nothing; Kill: cancel everything posts the kill", async () => {
    const { fetchMock } = renderWithKill();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Kill switch" }));
    let dialog = screen.getByRole("dialog", { name: "Kill switch?" });
    expect(dialog).toHaveTextContent(KILL_TEXT);
    expect(KILL_TEXT).toBe(
      "Cancels every open order on every venue and account, then disarms the engine. Positions are NOT closed: close them yourself if you need to.",
    );
    await user.click(within(dialog).getByRole("button", { name: "Keep running" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(callsOf(fetchMock, "POST", "/api/engine/kill")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Kill switch" }));
    dialog = screen.getByRole("dialog", { name: "Kill switch?" });
    await user.click(within(dialog).getByRole("button", { name: "Kill: cancel everything" }));
    await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/engine/kill")).toHaveLength(1));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("keeps the dialog open with the engine's message when the kill request fails", async () => {
    renderWithKill(() =>
      errorResponse(503, "database_unavailable", "The database is not reachable."),
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Kill switch" }));
    const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
    await user.click(within(dialog).getByRole("button", { name: "Kill: cancel everything" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "The database is not reachable.",
    );
  });

  // An engine that never held the trading lease reaches no order with its kill switch, while
  // the engine that holds the lease keeps trading (Phase 4 review). The header button stays
  // enabled so the dialog can say so; the dialog's confirm is disabled.
  describe("without the trading lease", () => {
    const LEASE_MESSAGE =
      "Another engine holds the trading lease: this engine serves market data only.";

    /** The header with a status (and GET /api/engine) saying how the lease stands. */
    function renderLease(
      engine: { lease_held: boolean; lease_lost?: boolean },
      lease: { held: boolean; lost?: boolean } = {
        held: engine.lease_held,
        lost: engine.lease_lost,
      },
    ) {
      const status = makeStatus({ engine: { ...makeStatus().engine, ...engine } });
      const control = makeEngineControl({
        lease: { kind: "sqlite_file", message: lease.held ? null : LEASE_MESSAGE, ...lease },
      });
      const fetchMock = mockFetch({
        "GET /api/system/status": () => jsonResponse(200, status),
        ...engineRoutes(control),
        "POST /api/engine/kill": () => jsonResponse(202, makeEngineControl()),
      });
      renderWithProviders(<Header />, { route: "/grids" });
      return fetchMock;
    }

    it("never held: the confirm is disabled, the dialog says why, and nothing is posted", async () => {
      const fetchMock = renderLease({ lease_held: false, lease_lost: false });
      const kill = screen.getByRole("button", { name: "Kill switch" });
      await waitFor(() => expect(kill).toHaveAttribute("title", KILL_NO_LEASE_TEXT));
      expect(kill).toBeEnabled();
      const user = userEvent.setup();
      await user.click(kill);
      const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
      expect(within(dialog).getByRole("alert")).toHaveTextContent(KILL_NO_LEASE_TEXT);
      expect(KILL_NO_LEASE_TEXT).toBe(
        "This engine does not hold the trading lease: it has no orders to cancel. The engine that holds the lease keeps trading; use its kill switch, or stop it.",
      );
      // It does not claim to cancel everything.
      expect(dialog).not.toHaveTextContent(KILL_TEXT);
      // The engine's own sentence about the lease follows once it is read.
      expect(await within(dialog).findByText(LEASE_MESSAGE)).toBeVisible();
      const confirm = within(dialog).getByRole("button", { name: "Kill: cancel everything" });
      expect(confirm).toBeDisabled();
      await user.click(confirm);
      expect(callsOf(fetchMock, "POST", "/api/engine/kill")).toHaveLength(0);
      // Keep running still closes it.
      await user.click(within(dialog).getByRole("button", { name: "Keep running" }));
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    it("never held, read from the heartbeat while the feed is green", async () => {
      const fetchMock = renderLease({ lease_held: true });
      act(() =>
        useFeedStore.setState({
          wsState: "open",
          lastHeartbeatAt: Date.now(),
          heartbeat: makeHeartbeat(1, {
            engine: heartbeatEngine({ lease_held: false, lease_lost: false }),
          }),
        }),
      );
      const kill = screen.getByRole("button", { name: "Kill switch" });
      expect(kill).toHaveAttribute("title", KILL_NO_LEASE_TEXT);
      const user = userEvent.setup();
      await user.click(kill);
      const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
      expect(
        within(dialog).getByRole("button", { name: "Kill: cancel everything" }),
      ).toBeDisabled();
      expect(callsOf(fetchMock, "POST", "/api/engine/kill")).toHaveLength(0);
    });

    it("lost and being retried: the kill stays available (its cancels still reach its orders)", async () => {
      const fetchMock = renderLease({ lease_held: false, lease_lost: true });
      const kill = screen.getByRole("button", { name: "Kill switch" });
      await screen.findByText("PAPER");
      expect(kill).toHaveAttribute("title", KILL_TITLE);
      const user = userEvent.setup();
      await user.click(kill);
      const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
      expect(dialog).toHaveTextContent(KILL_TEXT);
      const confirm = within(dialog).getByRole("button", { name: "Kill: cancel everything" });
      expect(confirm).toBeEnabled();
      await user.click(confirm);
      await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/engine/kill")).toHaveLength(1));
    });

    it("unknown (an engine that does not say whether it lost the lease): the kill stays available", async () => {
      const fetchMock = renderLease({ lease_held: false }, { held: false });
      const kill = screen.getByRole("button", { name: "Kill switch" });
      await screen.findByText("PAPER");
      expect(kill).toHaveAttribute("title", KILL_TITLE);
      const user = userEvent.setup();
      await user.click(kill);
      const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
      // The dialog asks the engine too; it does not say either, so nothing is disabled.
      await waitFor(() =>
        expect(callsOf(fetchMock, "GET", "/api/engine").length).toBeGreaterThan(0),
      );
      expect(dialog).toHaveTextContent(KILL_TEXT);
      const confirm = within(dialog).getByRole("button", { name: "Kill: cancel everything" });
      expect(confirm).toBeEnabled();
      await user.click(confirm);
      await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/engine/kill")).toHaveLength(1));
    });

    it("unknown in the header, but GET /api/engine says it was never held: the confirm is disabled", async () => {
      renderLease({ lease_held: false }, { held: false, lost: false });
      const user = userEvent.setup();
      await screen.findByText("PAPER");
      await user.click(screen.getByRole("button", { name: "Kill switch" }));
      const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
      await waitFor(() =>
        expect(
          within(dialog).getByRole("button", { name: "Kill: cancel everything" }),
        ).toBeDisabled(),
      );
      expect(within(dialog).getByTestId("kill-no-lease")).toHaveTextContent(LEASE_MESSAGE);
    });

    it("unknown everywhere (no status at all): the kill stays available", async () => {
      const fetchMock = mockFetch({
        "GET /api/system/status": () => errorResponse(503, "database_unavailable", "Down."),
        "GET /api/engine": () => errorResponse(503, "database_unavailable", "Down."),
        "POST /api/engine/kill": () => jsonResponse(202, makeEngineControl()),
      });
      renderWithProviders(<Header />, { route: "/grids" });
      const user = userEvent.setup();
      await user.click(screen.getByRole("button", { name: "Kill switch" }));
      const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
      const confirm = within(dialog).getByRole("button", { name: "Kill: cancel everything" });
      expect(confirm).toBeEnabled();
      await user.click(confirm);
      await waitFor(() => expect(callsOf(fetchMock, "POST", "/api/engine/kill")).toHaveLength(1));
    });

    it("a 409 no_trading_lease answer keeps the dialog open with the engine's message", async () => {
      const message =
        "This engine does not hold the trading lease: its kill switch cannot reach the trading engine's orders. Use the kill switch of the engine that holds the lease, or stop it.";
      renderWithKill(() => errorResponse(409, "no_trading_lease", message));
      const user = userEvent.setup();
      await user.click(screen.getByRole("button", { name: "Kill switch" }));
      const dialog = screen.getByRole("dialog", { name: "Kill switch?" });
      await user.click(within(dialog).getByRole("button", { name: "Kill: cancel everything" }));
      expect(await within(dialog).findByRole("alert")).toHaveTextContent(message);
      expect(screen.getByRole("dialog", { name: "Kill switch?" })).toBeInTheDocument();
    });
  });

  it("reads Killing… and is disabled while the kill switch runs", () => {
    renderWithKill();
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1, { engine: heartbeatEngine({ kill_state: "running" }) }),
      }),
    );
    const kill = screen.getByRole("button", { name: "Kill switch" });
    expect(kill).toBeDisabled();
    expect(kill).toHaveTextContent("Killing…");
    expect(kill).toHaveAttribute("title", KILL_RUNNING_TITLE);
  });
});

describe("KillBanner", () => {
  beforeEach(() => resetFeedStore());

  const running = () =>
    act(() =>
      useFeedStore.setState({
        wsState: "open",
        lastHeartbeatAt: Date.now(),
        heartbeat: makeHeartbeat(1, { engine: heartbeatEngine({ kill_state: "running" }) }),
      }),
    );

  it("names every account the kill switch has not finished, with why", async () => {
    const control = makeEngineControl({
      kill: {
        state: "running",
        started_at: "2026-10-11T12:01:00.000Z",
        finished_at: null,
        accounts: [
          {
            venue: "lighter",
            account: "main",
            state: "cancelling",
            open_orders: 2,
            in_flight: 1,
            unresolved: 0,
            last_error: null,
            reason: "1 order(s) still in flight",
          },
          {
            venue: "hyperliquid",
            account: "main",
            state: "done",
            open_orders: 0,
            in_flight: 0,
            unresolved: 0,
            last_error: null,
            reason: null,
          },
          {
            venue: "binance",
            account: "main",
            state: "cancelling",
            open_orders: 3,
            in_flight: 0,
            unresolved: 0,
            last_error: null,
            reason: "3 order(s) still open at the venue",
          },
        ],
      },
    });
    mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      "GET /api/engine": () => jsonResponse(200, control),
    });
    renderWithProviders(<KillBanner />);
    running();
    const banner = await screen.findByTestId("kill-banner");
    expect(banner).toHaveAttribute("role", "alert");
    await waitFor(() =>
      expect(
        within(banner)
          .getAllByText(/^Kill switch: cancelling…/)
          .map((p) => p.textContent),
      ).toEqual([
        "Kill switch: cancelling… Lighter main: 1 order(s) still in flight",
        "Kill switch: cancelling… Binance main: 3 order(s) still open at the venue",
      ]),
    );
  });

  it("shows nothing while no kill runs, and does not poll the engine for it", () => {
    const fetchMock = mockFetch({
      "GET /api/system/status": () => jsonResponse(200, makeStatus()),
      ...engineRoutes(),
    });
    renderWithProviders(<KillBanner />);
    expect(screen.queryByTestId("kill-banner")).not.toBeInTheDocument();
    expect(callsOf(fetchMock, "GET", "/api/engine")).toHaveLength(0);
  });
});
