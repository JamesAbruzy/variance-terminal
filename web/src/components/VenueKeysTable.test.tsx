import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { VenueInfo } from "../api/types";
import { VENUE_INFO, jsonResponse, mockFetch } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { VenueKeysTable } from "./VenueKeysTable";

/** The table row for one venue, found by its name cell. */
function row(name: string) {
  const cell = screen.getByRole("cell", { name });
  const tr = cell.closest("tr");
  if (!tr) throw new Error(`no row for ${name}`);
  return within(tr);
}

/** The Keys cell (third column) of one venue's row. */
function keysCell(name: string) {
  const tr = screen.getByRole("cell", { name }).closest("tr")!;
  return tr.querySelectorAll("td")[2]!;
}

/** Colour of the Keys cell's status dot. */
const dotTone = (name: string) =>
  keysCell(name).querySelector("[data-tone]")?.getAttribute("data-tone");

function serve(venues: VenueInfo[]) {
  mockFetch({ "GET /api/venues": () => jsonResponse(200, venues) });
}

describe("VenueKeysTable", () => {
  it("shows Phase 2's read-only market-data adapters, and the market-data phase of the rest", async () => {
    serve(VENUE_INFO);
    renderWithProviders(<VenueKeysTable />);

    expect(await screen.findByRole("cell", { name: "Variational" })).toBeInTheDocument();
    expect(row("Hyperliquid").getByText("Read-only · trading Phase 5")).toBeVisible();
    expect(row("Lighter").getByText("Read-only · trading Phase 5")).toBeVisible();
    expect(row("Binance").getByText("Read-only · trading Phase 6")).toBeVisible();
    expect(row("Variational").getByText("Not implemented · market data Phase 6")).toBeVisible();
    expect(row("OKX").getByText("Not implemented · market data Phase 6")).toBeVisible();
    // Variational needs no keys because it has no trading API.
    expect(row("Variational").getByText("Not needed (no trading API)")).toBeVisible();
  });

  it("says 'no trading API' for a read-only venue whose trading_phase is null", async () => {
    // The engine sends trading_phase: null for Variational (DECISIONS D-043). Once its read-only
    // adapter lands, the label must not read "trading Phase null".
    serve(VENUE_INFO.map((v) => ({ ...v, adapter: "read_only" as const })));
    renderWithProviders(<VenueKeysTable />);

    await screen.findByRole("cell", { name: "Variational" });
    expect(row("Variational").getByText("Read-only · no trading API")).toBeVisible();
    expect(row("Hyperliquid").getByText("Read-only · trading Phase 5")).toBeVisible();
    expect(row("Binance").getByText("Read-only · trading Phase 6")).toBeVisible();
    expect(screen.queryByText(/Phase null/)).not.toBeInTheDocument();
  });

  it("does not ask for keys an adapter cannot use yet: grey 'Not needed yet'", async () => {
    serve(VENUE_INFO); // read-only or not implemented; only Binance has keys configured
    renderWithProviders(<VenueKeysTable />);
    await screen.findByRole("cell", { name: "Hyperliquid" });

    expect(keysCell("Hyperliquid")).toHaveTextContent("Not needed yet (trading in Phase 5)");
    expect(dotTone("Hyperliquid")).toBe("grey");
    expect(keysCell("OKX")).toHaveTextContent("Not needed yet (trading in Phase 6)");
    expect(dotTone("OKX")).toBe("grey");
    // A key already on the VPS is reported, but as unused, not as a green "ready".
    expect(keysCell("Binance")).toHaveTextContent("Configured (unused until Phase 6)");
    expect(dotTone("Binance")).toBe("grey");
    // No amber warning anywhere while nothing can trade.
    expect(screen.queryByText("Not configured")).not.toBeInTheDocument();
    expect(document.querySelector('[data-tone="amber"]')).toBeNull();
  });

  it("read-only adapters still do not need keys: grey 'Not needed yet'", async () => {
    serve(VENUE_INFO.map((v) => ({ ...v, adapter: "read_only" as const })));
    renderWithProviders(<VenueKeysTable />);
    await screen.findByRole("cell", { name: "Lighter" });

    expect(keysCell("Lighter")).toHaveTextContent("Not needed yet (trading in Phase 5)");
    expect(dotTone("Lighter")).toBe("grey");
    expect(screen.queryByText("Not configured")).not.toBeInTheDocument();
  });

  it("warns (amber 'Not configured') only for an adapter that can trade, green once configured", async () => {
    serve(
      VENUE_INFO.map((v) =>
        v.id === "hyperliquid" || v.id === "binance" ? { ...v, adapter: "trading" as const } : v,
      ),
    );
    renderWithProviders(<VenueKeysTable />);
    await screen.findByRole("cell", { name: "Hyperliquid" });

    expect(keysCell("Hyperliquid")).toHaveTextContent(/^Not configured$/);
    expect(dotTone("Hyperliquid")).toBe("amber");
    expect(keysCell("Binance")).toHaveTextContent(/^Configured$/);
    expect(dotTone("Binance")).toBe("green");
    expect(row("Binance").getByText("Configured")).toHaveClass("text-ok");
    // The not-yet-trading venues stay grey.
    expect(dotTone("Lighter")).toBe("grey");
    expect(screen.getAllByText("Not configured")).toHaveLength(1);
  });

  it("matches the engine registry: only Variational has no trading phase", () => {
    const noTrading = VENUE_INFO.filter((v) => v.trading_phase === null).map((v) => v.id);
    expect(noTrading).toEqual(["variational"]);
  });
});
