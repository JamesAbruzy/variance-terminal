import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { SectionLabel } from "./SectionLabel";

describe("SectionLabel", () => {
  it("names its ⓘ after the label, in lower case ('About markets & grids')", () => {
    render(<SectionLabel tip="Your grids.">Markets &amp; grids</SectionLabel>);
    expect(screen.getByRole("heading", { name: "Markets & grids" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "About markets & grids" })).toBeInTheDocument();
  });

  it("uses tipLabel when given, and falls back to 'More info' for a non-text label", () => {
    const { unmount } = render(
      <SectionLabel tip="Explains it." tipLabel="About the venue table">
        Venues
      </SectionLabel>,
    );
    expect(screen.getByRole("button", { name: "About the venue table" })).toBeInTheDocument();
    unmount();

    render(
      <SectionLabel tip="Explains it.">
        <span>Rich</span> label
      </SectionLabel>,
    );
    expect(screen.getByRole("button", { name: "More info" })).toBeInTheDocument();
  });

  it("has no ⓘ without a tip", () => {
    render(<SectionLabel>Plain</SectionLabel>);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});
