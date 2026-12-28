import { describe, expect, it } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { useStickToEnd } from "@/hooks/useStickToEnd";
import ToEnd from "@/components/chat/ToEnd";

function Log({ words }: { words: string }) {
  const log = useStickToEnd<HTMLDivElement>(words);
  return (
    <>
      <div ref={log.ref} onScroll={log.onScroll} data-testid="log">{words}</div>
      <ToEnd show={log.away} onClick={log.toEnd} />
    </>
  );
}

/** jsdom lays nothing out: a log 100 px high over `height` px of words. */
function sized(height: number) {
  const el = screen.getByTestId("log");
  Object.defineProperty(el, "scrollHeight", { configurable: true, value: height });
  Object.defineProperty(el, "clientHeight", { configurable: true, value: 100 });
  return el;
}

describe("useStickToEnd", () => {
  it("follows the end, stops when the reader scrolls up, and goes back when asked", () => {
    const { rerender } = render(<Log words="a" />);
    const el = sized(500);
    rerender(<Log words="a b" />);
    expect(el.scrollTop).toBe(500);

    el.scrollTop = 50;
    fireEvent.scroll(el);
    sized(900);
    rerender(<Log words="a b c" />);
    expect(el.scrollTop).toBe(50);

    act(() => screen.getByRole("button", { name: "Back to the latest" }).click());
    expect(el.scrollTop).toBe(900);
    expect(screen.queryByRole("button")).toBeNull();
    rerender(<Log words="a b c d" />);
    expect(el.scrollTop).toBe(900);
  });

  it("goes on following when the reader comes back near the end", () => {
    const { rerender } = render(<Log words="a" />);
    const el = sized(500);
    el.scrollTop = 370;
    fireEvent.scroll(el);
    sized(700);
    rerender(<Log words="a b" />);
    expect(el.scrollTop).toBe(700);
  });
});
