/** A tip: shown on hover after a moment and on focus at once, and put away. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { Button, Field, Input, Table, THead, Th, Tip, TIP_DELAY_MS } from "@/ui";

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

const tip = () => screen.queryByRole("tooltip");

describe("a button's tip", () => {
  it("describes the button always, and shows on hover only after a moment", () => {
    render(<Button tip="Starts the run on the node chosen above.">Deploy</Button>);
    const button = screen.getByRole("button", { name: "Deploy" });
    // Not in the page until it shows, so a search of the page does not find it.
    expect(tip()).toBeNull();

    fireEvent.mouseEnter(button);
    act(() => void vi.advanceTimersByTime(TIP_DELAY_MS - 50));
    expect(tip()).toBeNull();
    act(() => void vi.advanceTimersByTime(60));
    expect(tip()).toBeVisible();
    expect(button).toHaveAccessibleDescription("Starts the run on the node chosen above.");
    fireEvent.mouseLeave(button);
    expect(tip()).toBeNull();
    // A pointer that only passes over shows nothing.
    fireEvent.mouseEnter(button);
    fireEvent.mouseLeave(button);
    act(() => void vi.advanceTimersByTime(TIP_DELAY_MS + 10));
    expect(tip()).toBeNull();
  });

  it("shows at once on focus, and Escape, a scroll and blur put it away", () => {
    render(<Button tip="Why">Go</Button>);
    const button = screen.getByRole("button", { name: "Go" });
    fireEvent.focus(button);
    expect(tip()).toBeVisible();
    fireEvent.keyDown(document, { key: "a" });
    expect(tip()).toBeVisible();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(tip()).toBeNull();
    fireEvent.focus(button);
    fireEvent.scroll(window);
    expect(tip()).toBeNull();
    fireEvent.focus(button);
    fireEvent.blur(button);
    expect(tip()).toBeNull();
  });

  it("stays inside the window, under the element", () => {
    render(<Button tip="Why">Go</Button>);
    const button = screen.getByRole("button", { name: "Go" });
    button.getBoundingClientRect = () => ({ left: 5000, bottom: 40 }) as DOMRect;
    fireEvent.focus(button);
    expect(Number.parseFloat(tip()!.style.left)).toBeLessThan(window.innerWidth);
    expect(tip()!.style.top).toBe("46px");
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
    fireEvent.focus(screen.getByRole("button", { name: "Cancel" }));
    expect(seen.focus).toHaveBeenCalledTimes(2);
    expect(tip()).toBeNull();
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
    fireEvent.focus(screen.getByRole("columnheader", { name: "Actions" }));
    expect(tip()).toBeNull();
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
    fireEvent.focus(input);
    expect(tip()).toBeVisible();
    expect(input).toHaveAccessibleDescription("The same seed draws the same picture.");
    fireEvent.blur(input);
    expect(tip()).toBeNull();
    fireEvent.mouseEnter(screen.getByText("Seed"));
    act(() => void vi.advanceTimersByTime(TIP_DELAY_MS + 10));
    expect(tip()).toBeVisible();
  });
});

describe("a tip around a hand-written element", () => {
  it("explains it without a box of its own, keeps its handlers and what already describes it", () => {
    const seen = vi.fn();
    render(
      <>
        <p id="other">also said</p>
        <Tip text="Shows the picture again.">
          <button aria-describedby="other" onFocus={seen}>
            thumb
          </button>
        </Tip>
      </>,
    );
    const button = screen.getByRole("button", { name: "thumb" });
    // No wrapper: the button is still a child of what held it.
    expect(button.parentElement).toBe(document.body.firstElementChild);
    expect(button).toHaveAccessibleDescription("also said");
    fireEvent.focus(button);
    expect(seen).toHaveBeenCalled();
    expect(tip()).toHaveTextContent("Shows the picture again.");
    expect(button).toHaveAccessibleDescription("also said Shows the picture again.");
  });

  it("draws nothing where the words say it all, and can open beside a menu entry instead of under it", () => {
    render(
      <>
        <Tip text={null}>
          <button>Close</button>
        </Tip>
        <Tip text="What the page is for." side="right">
          <a href="/x">Runs</a>
        </Tip>
      </>,
    );
    fireEvent.focus(screen.getByRole("button", { name: "Close" }));
    expect(tip()).toBeNull();
    const link = screen.getByRole("link", { name: "Runs" });
    link.getBoundingClientRect = () => ({ left: 10, right: 110, top: 70, bottom: 100 }) as DOMRect;
    fireEvent.focus(link);
    expect(tip()!.style.left).toBe("116px");
    expect(tip()!.style.top).toBe("70px");
  });
});
