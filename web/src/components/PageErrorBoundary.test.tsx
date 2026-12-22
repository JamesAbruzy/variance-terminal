import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { PageErrorBoundary } from "./PageErrorBoundary";

function Thrower({ fail }: { fail: boolean }) {
  if (fail) throw new RangeError("Not a plain decimal string: '1e-5'");
  return <div>page content</div>;
}

describe("PageErrorBoundary", () => {
  it("replaces only the crashed page with a message, and recovers on Try again", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {}); // React logs caught errors too
    const user = userEvent.setup();

    function Harness() {
      const [fail, setFail] = useState(true);
      return (
        <>
          <button type="button" onClick={() => setFail(false)}>
            fix
          </button>
          <PageErrorBoundary resetKey="/market">
            <Thrower fail={fail} />
          </PageErrorBoundary>
        </>
      );
    }
    render(<Harness />);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "This page stopped drawing after an error.",
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Not a plain decimal string: '1e-5'");
    // Outside the boundary, the app keeps working.
    await user.click(screen.getByRole("button", { name: "fix" }));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByText("page content")).toBeVisible();
  });

  it("clears the error when the page changes", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { rerender } = render(
      <PageErrorBoundary resetKey="/market">
        <Thrower fail />
      </PageErrorBoundary>,
    );
    expect(screen.getByRole("alert")).toBeVisible();
    rerender(
      <PageErrorBoundary resetKey="/system">
        <Thrower fail={false} />
      </PageErrorBoundary>,
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText("page content")).toBeVisible();
  });
});
