import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { HIDE_DELAY_MS, InfoTip } from "./InfoTip";

const TEXT = "Orders currently resting on all venues.";

/**
 * Move the pointer the way a browser reports it: "out" of the old element and "over" the new
 * one (React builds onMouseEnter/onMouseLeave from these). Synchronous, so it works with fake
 * timers; userEvent would wait on a setTimeout that fake timers never run.
 */
function movePointer(from: Element | null, to: Element | null) {
  if (from) fireEvent.mouseOut(from, { relatedTarget: to ?? document.body });
  if (to) fireEvent.mouseOver(to, { relatedTarget: from });
}

const advance = (ms: number) => act(() => vi.advanceTimersByTime(ms));

describe("InfoTip", () => {
  it("is hidden until needed and linked to its button by aria-describedby", () => {
    render(<InfoTip text={TEXT} />);
    const button = screen.getByRole("button", { name: "More info" });
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();

    const tipId = button.getAttribute("aria-describedby");
    expect(tipId).toBeTruthy();
    expect(document.getElementById(tipId!)).toHaveTextContent(TEXT);
  });

  it("shows on hover and hides a moment after the pointer leaves", () => {
    vi.useFakeTimers();
    render(<InfoTip text={TEXT} />);
    const button = screen.getByRole("button", { name: "More info" });

    movePointer(null, button);
    expect(screen.getByRole("tooltip")).toHaveTextContent(TEXT);
    movePointer(button, null);
    // Still up for a moment, so the pointer can reach the tooltip.
    expect(screen.getByRole("tooltip")).toBeVisible();
    advance(HIDE_DELAY_MS);
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("stays up while the pointer is on the tooltip itself (WCAG 1.4.13)", () => {
    vi.useFakeTimers();
    render(<InfoTip text={TEXT} />);
    const button = screen.getByRole("button", { name: "More info" });
    movePointer(null, button);
    const tooltip = screen.getByRole("tooltip");

    movePointer(button, tooltip);
    advance(HIDE_DELAY_MS * 10);
    expect(tooltip).toBeVisible();

    movePointer(tooltip, null);
    expect(tooltip).toBeVisible();
    advance(HIDE_DELAY_MS);
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("survives the pointer crossing a sliver of page between the ⓘ and the tooltip", () => {
    // E.g. a diagonal move that clips the page beside the ⓘ on the way down.
    vi.useFakeTimers();
    render(<InfoTip text={TEXT} />);
    const button = screen.getByRole("button", { name: "More info" });
    movePointer(null, button);
    const tooltip = screen.getByRole("tooltip");

    movePointer(button, null);
    advance(HIDE_DELAY_MS / 3);
    movePointer(null, tooltip);
    advance(HIDE_DELAY_MS * 10);
    expect(tooltip).toBeVisible();
  });

  it("stays up when the pointer comes back to the ⓘ before the delay runs out", () => {
    vi.useFakeTimers();
    render(<InfoTip text={TEXT} />);
    const button = screen.getByRole("button", { name: "More info" });

    movePointer(null, button);
    movePointer(button, null);
    advance(HIDE_DELAY_MS - 50);
    movePointer(null, button);
    advance(HIDE_DELAY_MS * 10);
    expect(screen.getByRole("tooltip")).toBeVisible();
  });

  it("no timer fires after it is unmounted mid-delay", () => {
    vi.useFakeTimers();
    const { unmount } = render(<InfoTip text={TEXT} />);
    const button = screen.getByRole("button", { name: "More info" });
    movePointer(null, button);
    movePointer(button, null);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("shows on keyboard focus and hides on Escape", async () => {
    const user = userEvent.setup();
    render(<InfoTip text={TEXT} />);

    await user.tab();
    expect(screen.getByRole("button", { name: "More info" })).toHaveFocus();
    expect(screen.getByRole("tooltip")).toHaveTextContent(TEXT);

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("uses a custom label as the button's accessible name", () => {
    render(<InfoTip text={TEXT} label="About open orders" />);
    expect(screen.getByRole("button", { name: "About open orders" })).toHaveAccessibleDescription(
      TEXT,
    );
  });

  it("Escape also hides a tooltip opened by hovering", async () => {
    const user = userEvent.setup();
    render(<InfoTip text={TEXT} />);
    await user.hover(screen.getByRole("button", { name: "More info" }));
    expect(screen.getByRole("tooltip")).toBeVisible();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });
});

describe("InfoTip placement", () => {
  // jsdom has no layout: fake a 1024x768 window, a 14px ⓘ at `buttonTop`, and a 60px-tall
  // tooltip (including its 4px transparent padding on each side).
  const TIP_H = 60;

  function fakeLayout(buttonTop: number) {
    const rect = (top: number, height: number, left: number, width: number) => ({
      top,
      bottom: top + height,
      left,
      right: left + width,
      x: left,
      y: top,
      width,
      height,
    });
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (
      this: Element,
    ) {
      if (this.getAttribute("role") === "tooltip") return rect(0, TIP_H, 0, 200) as DOMRect;
      if (this.tagName === "BUTTON") return rect(buttonTop, 14, 100, 14) as DOMRect;
      return rect(0, 0, 0, 0) as DOMRect;
    });
  }

  it("opens below the ⓘ, touching it (no gap the pointer could fall into)", async () => {
    fakeLayout(100);
    render(<InfoTip text={TEXT} />);
    await userEvent.setup().hover(screen.getByRole("button", { name: "More info" }));
    const tooltip = screen.getByRole("tooltip");
    expect(tooltip.style.top).toBe("114px"); // the ⓘ's bottom edge
    expect(tooltip.style.left).toBe("92px");
  });

  it("flips above the ⓘ near the bottom of the window", async () => {
    fakeLayout(740); // 740 + 14 + 60 > 768
    render(<InfoTip text={TEXT} />);
    await userEvent.setup().hover(screen.getByRole("button", { name: "More info" }));
    expect(screen.getByRole("tooltip").style.top).toBe(`${740 - TIP_H}px`);
  });

  it("closes when the page scrolls under a hovered tooltip", async () => {
    fakeLayout(100);
    render(<InfoTip text={TEXT} />);
    await userEvent.setup().hover(screen.getByRole("button", { name: "More info" }));
    expect(screen.getByRole("tooltip")).toBeVisible();

    fireEvent.scroll(window);
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("closes on resize", async () => {
    fakeLayout(100);
    render(<InfoTip text={TEXT} />);
    await userEvent.setup().hover(screen.getByRole("button", { name: "More info" }));
    fireEvent(window, new Event("resize"));
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("follows a focused ⓘ when focusing it scrolls the page, instead of vanishing", async () => {
    fakeLayout(100);
    render(<InfoTip text={TEXT} />);
    await userEvent.setup().tab();
    expect(screen.getByRole("tooltip").style.top).toBe("114px");

    // The browser scrolled the page to bring the focused ⓘ into view, so the ⓘ has moved.
    fakeLayout(400);
    fireEvent.scroll(window);
    const tooltip = screen.getByRole("tooltip");
    expect(tooltip).toBeVisible();
    expect(tooltip.style.top).toBe("414px");
  });
});
