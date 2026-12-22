import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ModeBadge } from "./ModeBadge";

describe("ModeBadge", () => {
  it("renders PAPER for paper mode", () => {
    render(<ModeBadge mode="paper" />);
    expect(screen.getByText("PAPER")).toBeInTheDocument();
    expect(screen.queryByText("LIVE TRADING")).not.toBeInTheDocument();
  });

  it("renders LIVE TRADING for live mode", () => {
    render(<ModeBadge mode="live" />);
    expect(screen.getByText("LIVE TRADING")).toBeInTheDocument();
    expect(screen.queryByText("PAPER")).not.toBeInTheDocument();
  });

  it("LIVE TRADING is filled (red border on a red tint), never quieter than PAPER", () => {
    render(<ModeBadge mode="live" />);
    const badge = screen.getByText("LIVE TRADING");
    expect(badge).toHaveClass("border-danger", "bg-danger/10", "text-danger");
    expect(badge).not.toHaveClass("bg-transparent");
  });

  it("never guesses a mode it was not told", () => {
    render(<ModeBadge mode={null} />);
    expect(screen.getByText("MODE …")).toBeInTheDocument();
  });
});
