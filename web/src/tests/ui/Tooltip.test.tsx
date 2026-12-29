/** A tip: shown on hover after a moment and on focus at once, and put away. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { Button, Field, Input, Table, THead, Th, TIP_DELAY_MS } from "@/ui";

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

const tip = () => screen.getByRole("tooltip", { hidden: true });

describe("a button's tip", () => {
  it("describes the button always, and shows on hover only after a moment", () => {
    render(<Button tip="Starts the run on the node chosen above.">Deploy</Button>);
    const button = screen.getByRole("button", { name: "Deploy" });
    expect(button).toHaveAccessibleDescription("Starts the run on the node chosen above.");
    expect(tip()).not.toBeVisible();

    fireEvent.mouseEnter(button);
    act(() => void vi.advanceTimersByTime(TIP_DELAY_MS - 50));
    expect(tip()).not.toBeVisible();
    act(() => void vi.advanceTimersByTime(60));
    expect(tip()).toBeVisible();
    fireEvent.mouseLeave(button);
    expect(tip()).not.toBeVisible();
    // A pointer that only passes over shows nothing.
    fireEvent.mouseEnter(button);
    fireEvent.mouseLeave(button);
    act(() => void vi.advanceTimersByTime(TIP_DELAY_MS + 10));
    expect(tip()).not.toBeVisible();
  });

  it("shows at once on focus, and Escape, a scroll and blur put it away", () => {
    render(<Button tip="Why">Go</Button>);
    const button = screen.getByRole("button", { name: "Go" });
    fireEvent.focus(button);
    expect(tip()).toBeVisible();
    fireEvent.keyDown(document, { key: "a" });
    expect(tip()).toBeVisible();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(tip()).not.toBeVisible();
    fireEvent.focus(button);
    fireEvent.scroll(window);
    expect(tip()).not.toBeVisible();
    fireEvent.focus(button);
    fireEvent.blur(button);
    expect(tip()).not.toBeVisible();
  });

  it("stays inside the window, under the element", () => {
    render(<Button tip="Why">Go</Button>);
    const button = screen.getByRole("button", { name: "Go" });
    button.getBoundingClientRect = () => ({ left: 5000, bottom: 40 }) as DOMRect;
    fireEvent.focus(button);
    expect(Number.parseFloat(tip().style.left)).toBeLessThan(window.innerWidth);
    expect(tip().style.top).toBe("46px");
  });

  it("keeps the button's own handlers, and none is drawn where the words say it all", () => {
    const seen = { enter: vi.fn(), leave: vi.fn(), focus: vi.fn(), blur: vi.fn() };
    const { rerender } = render(
      <Button tip="Why" onMouseEnter={seen.enter} onMouseLeave={seen.leave} onFocus={seen.focus} onBlur={seen.blur}>
        Go
      </Button>,
    );
    const button = screen.getByRole("button", { name: "Go" });
    fireEvent.mouseEnter(button);
    fireEvent.mouseLeave(button);
    fireEvent.focus(button);
    fireEvent.blur(button);
    Object.values(seen).forEach((fn) => expect(fn).toHaveBeenCalledTimes(1));

    rerender(
      <Button tip={null} onFocus={seen.focus}>
        Cancel
      </Button>,
    );
    expect(screen.queryByRole("tooltip", { hidden: true })).toBeNull();
    fireEvent.focus(screen.getByRole("button", { name: "Cancel" }));
    expect(seen.focus).toHaveBeenCalledTimes(2);
  });
});

describe("a column's and a field's tip", () => {
  it("is on the column's title, and not on one drawn for a screen reader only", () => {
    render(
      <Table>
        <THead>
          <Th tip="What the weights take on disk.">Disk</Th>
          <Th srOnly tip="never shown">
            Actions
          </Th>
        </THead>
      </Table>,
    );
    expect(screen.getAllByRole("tooltip", { hidden: true })).toHaveLength(1);
    fireEvent.focus(screen.getByRole("columnheader", { name: "Disk" }));
    expect(tip()).toBeVisible();
    expect(tip()).toHaveTextContent("What the weights take on disk.");
  });

  it("shows while the field's control has focus and on hover of its label, and describes the control", () => {
    render(
      <Field label="Seed" tip="The same seed draws the same picture.">
        {(p) => <Input {...p} />}
      </Field>,
    );
    const input = screen.getByLabelText("Seed");
    expect(input).toHaveAccessibleDescription("The same seed draws the same picture.");
    fireEvent.focus(input);
    expect(tip()).toBeVisible();
    fireEvent.blur(input);
    expect(tip()).not.toBeVisible();
    fireEvent.mouseEnter(screen.getByText("Seed"));
    act(() => void vi.advanceTimersByTime(TIP_DELAY_MS + 10));
    expect(tip()).toBeVisible();
  });
});
