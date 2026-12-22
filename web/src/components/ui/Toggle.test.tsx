import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { Toggle } from "./Toggle";

describe("Toggle", () => {
  it("is a switch that reports its state and asks to flip it on click", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Toggle checked={false} onChange={onChange} label="Grid ON" />);

    const toggle = screen.getByRole("switch", { name: "Grid ON" });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    await user.click(toggle);
    expect(onChange).toHaveBeenCalledWith(true);
  });

  it("off state is clearly visible: 3:1 track border and a grey knob (WCAG 1.4.11)", () => {
    render(<Toggle checked={false} label="Grid ON" />);
    const toggle = screen.getByRole("switch");
    expect(toggle).toHaveClass("border-input-border");
    expect(toggle).not.toHaveClass("border-border");
    const knob = toggle.firstElementChild;
    expect(knob).toHaveClass("bg-muted");
    expect(knob).not.toHaveClass("bg-white");
  });

  it("on state: solid accent track with a white knob", () => {
    render(<Toggle checked label="Grid ON" />);
    const toggle = screen.getByRole("switch");
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(toggle).toHaveClass("bg-primary");
    expect(toggle.firstElementChild).toHaveClass("bg-white");
  });

  it("does nothing when disabled", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Toggle checked={false} onChange={onChange} label="Grid ON" disabled />);
    await user.click(screen.getByRole("switch"));
    expect(onChange).not.toHaveBeenCalled();
  });
});
