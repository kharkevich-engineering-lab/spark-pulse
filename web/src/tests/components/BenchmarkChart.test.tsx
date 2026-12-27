import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import BenchmarkChart from "@/components/BenchmarkChart";

const base = {
  title: "Speed against users",
  xLabel: "Users",
  unit: "tok/s",
  at: [1, 2, 4],
};

describe("BenchmarkChart", () => {
  it("names every point by its values, for a reader who cannot see the line", () => {
    render(
      <BenchmarkChart
        {...base}
        lines={[
          { name: "Total", values: [45, 80, 120] },
          { name: "Per user", values: [45, 40, 30], dashed: true },
        ]}
      />,
    );

    expect(screen.getByRole("img", { name: "Speed against users" })).toBeInTheDocument();
    expect(screen.getByLabelText("4: Total 120 tok/s, Per user 30 tok/s")).toBeInTheDocument();
    // Two lines need a key, and the key does not lean on colour alone.
    expect(screen.getByText("Per user")).toBeInTheDocument();
  });

  it("starts the axis at zero and shows the values under the hover", () => {
    render(<BenchmarkChart {...base} lines={[{ name: "Total", values: [45, 80, 120] }]} />);

    expect(screen.getAllByText("0").length).toBeGreaterThan(0);
    expect(screen.queryByTestId("chart-tip")).toBeNull();
    fireEvent.mouseEnter(screen.getByTestId("chart-hit-1"));
    expect(screen.getByTestId("chart-tip")).toHaveTextContent("Total: 80 tok/s");
    fireEvent.mouseLeave(screen.getByTestId("chart-hit-1"));
    expect(screen.queryByTestId("chart-tip")).toBeNull();
    fireEvent.focus(screen.getByTestId("chart-hit-2"));
    expect(screen.getByTestId("chart-tip")).toBeInTheDocument();
    fireEvent.blur(screen.getByTestId("chart-hit-2"));
    expect(screen.queryByTestId("chart-tip")).toBeNull();
  });

  it("spreads points by value when asked, so a long context sits where it is", () => {
    const { container } = render(
      <BenchmarkChart {...base} at={[0, 4096, 65536]} spread="value" formatAt={(x) => `${x / 1000}k`} lines={[{ name: "First word", values: [0.4, 1.8, 9] }]} />,
    );

    const xs = [...container.querySelectorAll("circle")].map((c) => Number(c.getAttribute("cx")));
    expect(xs[1] - xs[0]).toBeLessThan((xs[2] - xs[1]) / 5);
    expect(screen.getByText("65.536k")).toBeInTheDocument();
  });

  it("is drawn at its real width, so the type is not scaled down on a phone", () => {
    const original = globalThis.ResizeObserver;
    let notify: () => void = () => {};
    globalThis.ResizeObserver = class {
      constructor(cb: () => void) {
        notify = cb;
      }
      observe() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
    const rect = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ width: 340 } as DOMRect);
    try {
      const { container } = render(<BenchmarkChart {...base} lines={[{ name: "Total", values: [45, 80, 120] }]} />);
      act(() => notify());
      const svg = container.querySelector("svg[role=img]")!;
      expect(svg.getAttribute("width")).toBe("340");
      expect(svg.getAttribute("viewBox")).toBe("0 0 340 220");
      // One unit to a pixel: the labels are the 12px they were set at.
      expect(container.querySelector("text")!.getAttribute("font-size")).toBe("12");
    } finally {
      rect.mockRestore();
      globalThis.ResizeObserver = original;
    }
  });

  it("draws nothing for a single point: that is not a line", () => {
    const { container } = render(<BenchmarkChart {...base} at={[1]} lines={[{ name: "Total", values: [45] }]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
