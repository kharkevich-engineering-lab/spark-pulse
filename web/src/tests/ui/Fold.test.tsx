/** The fold: one look for what opens under a line. */

import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import Fold from "@/ui/Fold";

describe("Fold", () => {
  it("starts closed, shows its content when opened, and closes again", async () => {
    const user = userEvent.setup();
    render(
      <Fold id="more" title="More">
        <p>the rest</p>
      </Fold>,
    );
    const button = screen.getByRole("button", { name: "More" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(button).toHaveAttribute("aria-controls", "more");
    expect(screen.queryByText("the rest")).toBeNull();

    await user.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("the rest")).toBeInTheDocument();
    expect(document.getElementById("more")).toContainElement(screen.getByText("the rest"));

    await user.click(button);
    expect(screen.queryByText("the rest")).toBeNull();
  });

  it("puts a small badge after the title when it has a note", () => {
    render(
      <Fold title="Advanced" note="2 changed">
        <p>inside</p>
      </Fold>,
    );
    expect(screen.getByRole("button", { name: /Advanced/ })).toHaveTextContent("2 changed");
  });

  it("is held by its caller when it is given `open`, and asks it to change instead of changing itself", async () => {
    const user = userEvent.setup();
    const onToggle = vi.fn();
    const { rerender } = render(
      <Fold title="Held" open={false} onToggle={onToggle}>
        <p>inside</p>
      </Fold>,
    );
    await user.click(screen.getByRole("button", { name: "Held" }));
    expect(onToggle).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("inside")).toBeNull();

    rerender(
      <Fold title="Held" open onToggle={onToggle}>
        <p>inside</p>
      </Fold>,
    );
    expect(screen.getByText("inside")).toBeInTheDocument();
  });

  it("cannot be toggled while disabled: a search or a refused value is inside", async () => {
    const user = userEvent.setup();
    const onToggle = vi.fn();
    render(
      <Fold title="Held open" open disabled onToggle={onToggle}>
        <p>inside</p>
      </Fold>,
    );
    const button = screen.getByRole("button", { name: "Held open" });
    expect(button).toBeDisabled();
    await user.click(button);
    expect(onToggle).not.toHaveBeenCalled();
    expect(screen.getByText("inside")).toBeInTheDocument();
  });
});
