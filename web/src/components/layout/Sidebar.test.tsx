import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CURRENT_CONTEXT } from "../../lib/venues";
import { THEME_STORAGE_KEY, applyTheme, readStoredTheme, useUiStore } from "../../store/ui";
import { jsonResponse, makeStatus, mockFetch } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { Sidebar } from "./Sidebar";

function resetTheme() {
  window.localStorage.clear();
  applyTheme("light");
  useUiStore.setState({ theme: "light" });
}

describe("Sidebar", () => {
  beforeEach(() => {
    resetTheme();
    mockFetch({ "GET /api/system/status": () => jsonResponse(200, makeStatus()) });
  });

  it("lists the seven pages in order and shows the engine version", async () => {
    renderWithProviders(<Sidebar />, { route: "/grids" });
    const links = screen.getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")]);
    expect(links).toEqual([
      ["Market Overview", "/market"],
      ["Grid Trading", "/grids"],
      ["Arbitrage", "/arbitrage"],
      ["Latency Arb", "/latency"],
      ["Live Dashboard", "/dashboard"],
      ["System Monitoring", "/system"],
      ["Accounts", "/accounts"],
    ]);
    expect(screen.getByRole("link", { name: "Grid Trading" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    const version = await screen.findByText("v0.1.0");
    // The app's own name, as in the tab title, not the reference's "arb" (D-032).
    expect(version.parentElement).toHaveTextContent(/^Terminal · v0\.1\.0$/);
    expect(screen.queryByText(/\barb\b/)).not.toBeInTheDocument();
  });

  it("keeps Market Overview active on the chart page too", () => {
    renderWithProviders(<Sidebar />, {
      route: "/market/chart?venue=binance&symbol=SOL-USDC-PERP",
    });
    expect(screen.getByRole("link", { name: "Market Overview" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(screen.getByRole("link", { name: "Grid Trading" })).not.toHaveAttribute("aria-current");
  });

  it.each(["/grids/new?venue=lighter&symbol=SOL-PERP", "/grids/new", "/grids/5"])(
    "keeps Grid Trading active in the grid editor (%s)",
    (route) => {
      renderWithProviders(<Sidebar />, { route });
      expect(screen.getByRole("link", { name: "Grid Trading" })).toHaveAttribute(
        "aria-current",
        "page",
      );
    },
  );

  it("shows the current venue and account from CURRENT_CONTEXT, top and bottom", () => {
    renderWithProviders(<Sidebar />);
    // The header's account chip reads the same constant, so the two can never disagree.
    const accounts = screen.getAllByTitle("Account");
    expect(accounts).toHaveLength(2);
    for (const line of accounts) expect(line).toHaveTextContent(CURRENT_CONTEXT.account);
    expect(CURRENT_CONTEXT.account).toBe("main"); // the engine's only Phase 1 account (D-025)
    // No venue is selected in Phase 1, and the sidebar says so rather than naming one.
    expect(CURRENT_CONTEXT.venue).toBeNull();
    expect(screen.getAllByText("No venue selected")).toHaveLength(2);
    expect(screen.queryByText("Lighter")).not.toBeInTheDocument();
  });

  it("theme toggle switches the dark class on <html> and remembers the choice", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Sidebar />);
    expect(document.documentElement).not.toHaveClass("dark");

    await user.click(screen.getByRole("button", { name: "Dark theme" }));
    expect(document.documentElement).toHaveClass("dark");
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");
    expect(readStoredTheme()).toBe("dark");

    await user.click(screen.getByRole("button", { name: "Light theme" }));
    expect(document.documentElement).not.toHaveClass("dark");
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
  });

  it("theme toggle still works when localStorage throws", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    expect(readStoredTheme()).toBe("light"); // default, no crash

    const user = userEvent.setup();
    renderWithProviders(<Sidebar />);
    await user.click(screen.getByRole("button", { name: "Dark theme" }));
    expect(document.documentElement).toHaveClass("dark");
    await user.click(screen.getByRole("button", { name: "Light theme" }));
    expect(document.documentElement).not.toHaveClass("dark");
  });
});
