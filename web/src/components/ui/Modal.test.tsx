import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { Modal } from "./Modal";

/** A page with controls behind the modal, like the real app shell. */
function Page() {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <a href="/grids">Grid Trading</a>
      <button type="button">Log out</button>
      <button type="button" onClick={() => setOpen(true)}>
        Open dialog
      </button>
      {open ? (
        <Modal title="Test dialog" onClose={() => setOpen(false)}>
          <input aria-label="Name" />
          <button type="button">Save</button>
        </Modal>
      ) : null}
    </div>
  );
}

describe("Modal", () => {
  let host: HTMLDivElement;

  beforeEach(() => {
    // The real app renders into <div id="root">, and the modal portals next to it on <body>.
    host = document.createElement("div");
    host.id = "root";
    document.body.appendChild(host);
  });

  afterEach(() => {
    // The shared cleanup() unmounts, but does not remove a container the test created itself.
    host.remove();
  });

  it("keeps Tab and Shift+Tab inside the dialog and makes the page behind it inert", async () => {
    const user = userEvent.setup();
    render(<Page />, { container: host });

    await user.click(screen.getByRole("button", { name: "Open dialog" }));
    const dialog = screen.getByRole("dialog", { name: "Test dialog" });
    expect(dialog).toHaveFocus();
    expect(host).toHaveAttribute("inert");

    for (let i = 0; i < 4; i++) {
      await user.tab();
      expect(dialog).toContainElement(document.activeElement as HTMLElement);
    }
    for (let i = 0; i < 3; i++) {
      await user.tab({ shift: true });
      expect(dialog).toContainElement(document.activeElement as HTMLElement);
    }
  });

  it("wraps from the last control to the first and back", async () => {
    const user = userEvent.setup();
    render(<Page />, { container: host });
    await user.click(screen.getByRole("button", { name: "Open dialog" }));

    // From the dialog itself, Shift+Tab goes to the last control.
    await user.tab({ shift: true });
    expect(screen.getByRole("button", { name: "Save" })).toHaveFocus();
    // From the last control, Tab wraps to the first (the close button).
    await user.tab();
    expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveFocus();
  });

  it("on Escape: closes, un-inerts the page and gives focus back to the opener", async () => {
    const user = userEvent.setup();
    render(<Page />, { container: host });
    const opener = screen.getByRole("button", { name: "Open dialog" });
    await user.click(opener);
    expect(host).toHaveAttribute("inert");

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(host).not.toHaveAttribute("inert");
    expect(opener).toHaveFocus();
  });
});
