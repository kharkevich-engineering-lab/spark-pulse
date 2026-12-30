import { describe, it, expect } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import {
  HealthHistoryChart,
  Sparkline,
  axisTop,
  formatSpan,
  medianInterval,
  nearestSample,
  sparklineArea,
  sparklineBreaks,
  sparklineGapBands,
  sparklinePath,
  sparklineRange,
  type HealthSample,
} from "@/components/HealthHistoryChart";

// ── HealthHistoryChart ───────────────────────────────────────────────────────
//
// Nothing in this system stores a long health series. The chart draws only
// samples a caller has accumulated from a live stream or read out of the
// backend's own bounded window, and its two most important properties are that
// it never manufactures a *point* — an empty or one-point series is a
// sentence, not a line — and that it never manufactures a *line*: the x axis is
// each sample's timestamp, so a silence is drawn as wide as it was long, and
// the stroke is cut across it.

function samples(values: number[], stepMs = 5000): HealthSample[] {
  return values.map((value, i) => ({ t: 1_700_000_000_000 + i * stepMs, value }));
}

const utilization = (values: number[]) => ({
  label: "GPU utilization",
  unit: "%",
  samples: samples(values),
});

describe("HealthHistoryChart", () => {
  it("says it has nothing rather than drawing an empty axis", () => {
    render(<HealthHistoryChart series={[utilization([])]} />);

    expect(
      screen.getByText("Nothing has arrived on the stream since this page was opened."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("refuses to draw a line through a single reading, and says how many it has", () => {
    render(<HealthHistoryChart series={[utilization([42])]} />);

    expect(
      screen.getByText("1 of 4 samples so far; the line starts once there is a shape to show."),
    ).toBeInTheDocument();
  });

  it("counts the samples it has when several series are still short", () => {
    render(
      <HealthHistoryChart
        series={[utilization([42]), { ...utilization([]), label: "Temperature", unit: "°C" }]}
      />,
    );

    expect(
      screen.getByText("1 of 4 samples so far; the line starts once there is a shape to show."),
    ).toBeInTheDocument();
  });

  it("waits for a shape: three readings are still collecting, four are a line", () => {
    const { unmount } = render(<HealthHistoryChart series={[utilization([10, 20, 30])]} />);
    expect(screen.getByText(/^3 of 4 samples so far/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
    unmount();

    render(<HealthHistoryChart series={[utilization([10, 20, 30, 40])]} />);
    expect(screen.getByRole("img", { name: /4 samples over the last 15 s/ })).toBeInTheDocument();
  });

  it("draws a series once there are four readings, with its range", () => {
    render(<HealthHistoryChart series={[utilization([20, 10, 90, 40])]} />);

    expect(screen.getByText("GPU utilization")).toBeInTheDocument();
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("40%");
    expect(screen.getByText("low 10% · peak 90%")).toBeInTheDocument();
    expect(screen.getByText("15 s ago")).toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: /GPU utilization, 4 samples over the last 15 s, now 40%/ }),
    ).toBeInTheDocument();
  });

  it("draws only the series that have enough readings", () => {
    render(
      <HealthHistoryChart
        series={[
          utilization([10, 90, 50, 60]),
          { label: "Temperature", unit: "°C", samples: samples([70]) },
        ]}
      />,
    );

    expect(screen.getByText("GPU utilization")).toBeInTheDocument();
    expect(screen.queryByText("Temperature")).toBeNull();
  });

  it("rounds a fractional reading to one decimal rather than printing float noise", () => {
    render(<HealthHistoryChart series={[{ ...utilization([50, 40, 33.333333, 66.666666]), unit: "%" }]} />);

    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("66.7%");
    expect(screen.getByText("low 33.3% · peak 66.7%")).toBeInTheDocument();
  });

  it("reports the window it covers in minutes and in hours", () => {
    const { unmount } = render(
      <HealthHistoryChart series={[{ ...utilization([1, 2]), samples: samples([1, 2, 3, 4], 200_000) }]} />,
    );
    expect(screen.getByText("10 min ago")).toBeInTheDocument();
    unmount();

    render(
      <HealthHistoryChart series={[{ ...utilization([1, 2]), samples: samples([1, 2, 3, 4], 2_400_000) }]} />,
    );
    expect(screen.getByText("2 h ago")).toBeInTheDocument();
  });
});

describe("sparklinePath", () => {
  it("draws nothing for a series too short to be a line", () => {
    expect(sparklinePath([])).toBe("");
    expect(sparklinePath(samples([5]))).toBe("");
  });

  it("spans the full width and puts the lowest reading at the bottom", () => {
    const path = sparklinePath(samples([0, 100]));

    expect(path).toBe("M0.00,37.00 L300.00,3.00");
  });

  // The axis starts at zero. Scaled to its own low and peak, 37.9 → 38 was a
  // cliff and a steady zero ran across the middle of the plot.
  it("draws a steady reading at its own height, and zero on the floor", () => {
    expect(sparklinePath(samples([50, 50, 50]), [], 100)).toBe("M0.00,20.00 L150.00,20.00 L300.00,20.00");
    expect(sparklinePath(samples([0, 0]))).toBe("M0.00,37.00 L300.00,37.00");
  });

  it("draws a small change small", () => {
    const ys = sparklinePath(samples([37.9, 38])).split(" ").map((c) => Number(c.split(",")[1]));
    expect(Math.abs(ys[0] - ys[1])).toBeLessThan(0.5);
  });
});

describe("axisTop", () => {
  it("is the next round number, and never under what the series asks for", () => {
    expect(axisTop(38)).toBe(40);
    expect(axisTop(100)).toBe(100);
    expect(axisTop(0.4)).toBeCloseTo(0.4);
    expect(axisTop(12, 100)).toBe(100);
    expect(axisTop(0)).toBe(1);
  });
});

describe("sparklineArea", () => {
  it("closes each stretch to the floor, and leaves a lone point without a wash", () => {
    expect(sparklineArea(samples([0, 100]))).toBe("M0.00,37.00 L300.00,3.00 L300.00,37 L0.00,37 Z");
    const s = samples([1, 2, 3]);
    expect(sparklineArea(s, [s[2].t]).match(/Z/g)).toHaveLength(1);
    expect(sparklineArea(samples([1]))).toBe("");
  });
});

describe("reading a value under the pointer", () => {
  it("finds the nearest sample by time", () => {
    const s = at([0, 10, 100], [1, 2, 3]);
    expect([0, 0.12, 0.9].map((x) => nearestSample(s, x))).toEqual([0, 1, 2]);
  });

  it("shows that reading in place of the latest, until the pointer leaves", () => {
    render(<HealthHistoryChart series={[utilization([10, 20, 30, 40])]} />);
    const plot = screen.getByTestId("sparkline-plot");
    // Nothing to measure against before layout: the latest stays.
    fireEvent.pointerMove(plot, { clientX: 0 });
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("40%");

    plot.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect;
    fireEvent(plot, new MouseEvent("pointermove", { bubbles: true, clientX: 100 }));
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("20%");
    expect(screen.getByTestId("sparkline-crosshair")).toBeInTheDocument();

    fireEvent.pointerLeave(plot);
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("40%");
    expect(screen.queryByTestId("sparkline-crosshair")).toBeNull();
  });

  it("shortens a figure too long for its cell", () => {
    render(<HealthHistoryChart series={[{ ...utilization([1, 2, 3, 606_532]), unit: "" }]} />);
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("606.5K");
  });
});

// ── Time, not index ──────────────────────────────────────────────────────────
//
// The bug these guard: `x` used to be `i / (n - 1)`, so a ten-minute silence
// between two frames was drawn exactly as wide as a five-second one, with a
// straight line through it. `EventSource` reconnects silently, so that silence
// is a normal thing to have. The comment above the function claimed it "never
// invents a point" — true of the points, false of the line joining them.

/** Samples at explicit offsets in seconds from a fixed epoch. */
function at(offsetsSeconds: number[], values: number[]): HealthSample[] {
  return offsetsSeconds.map((s, i) => ({
    t: 1_700_000_000_000 + s * 1000,
    value: values[i],
  }));
}

describe("medianInterval", () => {
  it("has no interval to report from fewer than two samples", () => {
    expect(medianInterval([])).toBe(0);
    expect(medianInterval(samples([1]))).toBe(0);
  });

  it("is the middle interval of an odd number of them", () => {
    expect(medianInterval(at([0, 5, 10, 15, 600], [1, 2, 3, 4, 5]))).toBe(5000);
  });

  it("is the mean of the middle two of an even number", () => {
    // Five samples, four intervals: 5, 5, 20, 30 seconds.
    expect(medianInterval(at([0, 5, 10, 30, 60], [1, 2, 3, 4, 5]))).toBe(12_500);
  });

  // The mean would be dragged up by the silence until the silence no longer
  // looked unusual — the outlier would hide itself.
  it("is not moved by one long silence", () => {
    expect(medianInterval(at([0, 5, 10, 15, 20, 3000], [1, 2, 3, 4, 5, 6]))).toBe(5000);
  });
});

describe("sparklineBreaks", () => {
  it("finds nothing in an evenly sampled series", () => {
    expect(sparklineBreaks(samples([1, 2, 3, 4]))).toEqual([]);
  });

  it("does not call one dropped frame a gap", () => {
    expect(sparklineBreaks(at([0, 5, 15, 20, 25], [1, 2, 3, 4, 5]))).toEqual([]);
  });

  it("calls a silence far past the usual cadence a gap", () => {
    expect(sparklineBreaks(at([0, 5, 10, 610, 615], [1, 2, 3, 4, 5]))).toEqual([3]);
  });

  it("honours a break the caller declares, by timestamp", () => {
    const s = samples([1, 2, 3]);

    expect(sparklineBreaks(s, [s[2].t])).toEqual([2]);
  });

  it("has nothing to break in a series too short to draw", () => {
    expect(sparklineBreaks(samples([1]))).toEqual([]);
  });
});

describe("sparklinePath spaces the axis by time", () => {
  it("puts a sample at the fraction of the window it actually happened at", () => {
    // Three readings, the last a long time after the second. By index the
    // middle point would sit at x=150; by time it belongs near the left.
    const path = sparklinePath(at([0, 10, 100], [0, 50, 100]));
    const xs = path.split(" ").map((cmd) => Number(cmd.slice(1).split(",")[0]));

    expect(xs[0]).toBe(0);
    expect(xs[1]).toBeCloseTo(30, 1);
    expect(xs[2]).toBe(300);
  });

  it("draws no line across a gap: the stroke restarts on the far side", () => {
    const path = sparklinePath(at([0, 5, 10, 610, 615], [1, 2, 3, 4, 5]));

    // One M for the start, one for the resumption after the silence.
    expect(path.match(/M/g)).toHaveLength(2);
    expect(path.split(" ")[3].startsWith("M")).toBe(true);
  });

  it("draws no line into a break the caller declared", () => {
    const s = samples([1, 2, 3, 4]);

    const path = sparklinePath(s, [s[2].t]);

    expect(path.match(/M/g)).toHaveLength(2);
  });

  it("puts every sample at x=0 when they all share one instant", () => {
    const path = sparklinePath(at([0, 0, 0], [1, 2, 3]));

    expect(path.split(" ").every((cmd) => cmd.slice(1).startsWith("0.00,"))).toBe(true);
  });

  it("is unchanged for an evenly sampled series, which is the common case", () => {
    expect(sparklinePath(samples([50, 50, 50]), [], 100)).toBe(
      "M0.00,20.00 L150.00,20.00 L300.00,20.00",
    );
  });
});

describe("sparklineGapBands", () => {
  it("has no bands when nothing was missed", () => {
    expect(sparklineGapBands(samples([1, 2, 3]))).toEqual([]);
    expect(sparklineGapBands(samples([1]))).toEqual([]);
  });

  it("spans the silence, so a long gap looks long", () => {
    const [band] = sparklineGapBands(at([0, 5, 10, 610, 615], [1, 2, 3, 4, 5]));

    expect(band.x).toBeCloseTo((10 / 615) * 300, 1);
    expect(band.width).toBeCloseTo((600 / 615) * 300, 1);
  });

  it("gives a declared break a visible width even when it spans one tick", () => {
    const s = samples([1, 2, 3]);

    const [band] = sparklineGapBands(s, [s[2].t]);

    expect(band.width).toBeGreaterThanOrEqual(2);
  });
});

describe("the chart shows a gap rather than hiding it", () => {
  const withGap = (offsets: number[], values: number[]) => ({
    ...utilization([]),
    samples: at(offsets, values),
  });

  it("shades the silence and counts it under the sparkline", () => {
    render(<HealthHistoryChart series={[withGap([0, 5, 10, 610, 615], [1, 2, 3, 4, 5])]} />);

    expect(screen.getAllByTestId("sparkline-gap")).toHaveLength(1);
    expect(screen.getByText(/1 gap with no measurement/)).toBeInTheDocument();
  });

  it("says so in the accessible label too", () => {
    render(<HealthHistoryChart series={[withGap([0, 5, 10, 610, 615], [1, 2, 3, 4, 5])]} />);

    expect(
      screen.getByRole("img", { name: /1 gap where nothing was measured/ }),
    ).toBeInTheDocument();
  });

  it("pluralises several gaps", () => {
    render(
      <HealthHistoryChart
        series={[withGap([0, 5, 10, 610, 615, 1300], [1, 2, 3, 4, 5, 6])]}
      />,
    );

    expect(screen.getAllByTestId("sparkline-gap")).toHaveLength(2);
    expect(screen.getByText(/2 gaps with no measurement/)).toBeInTheDocument();
  });

  it("says nothing about gaps when there are none", () => {
    render(<HealthHistoryChart series={[utilization([1, 2, 3])]} />);

    expect(screen.queryByTestId("sparkline-gap")).toBeNull();
    expect(screen.queryByText(/gap/)).toBeNull();
  });

  it("runs the axis on to the present when a series went silent", () => {
    const four = utilization([10, 20, 30, 40]);
    const last = four.samples[3].t;
    const { rerender } = render(<HealthHistoryChart series={[{ ...four, until: last + 45_000 }]} />);
    // 15 s of line, 45 s of silence: a quarter of the axis, and no figure for now.
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("—");
    expect(screen.getByTestId("sparkline-gap")).toHaveAttribute("x", "75");
    expect(screen.getByText("1 min ago")).toBeInTheDocument();
    // One slow tick is not silence.
    rerender(<HealthHistoryChart series={[{ ...four, until: last + 9_000 }]} />);
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("40%");
    expect(screen.queryByTestId("sparkline-gap")).toBeNull();
  });

  it("fits a card: the peak, and the reading under the pointer", () => {
    render(<Sparkline compact series={utilization([10, 20, 30, 40])} />);
    expect(screen.getByText("GPU utilization, last 15 s")).toBeInTheDocument();
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("peak 40%");
    const plot = screen.getByTestId("sparkline-plot");
    plot.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect;
    fireEvent.pointerMove(plot, { clientX: 0 });
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent(/^10% · /);
  });
});

describe("points that stand for several readings", () => {
  const HOUR = 3_600_000;
  const day = [20, 30, 25, 20].map((value, i) => ({ t: 1_700_000_000_000 + i * 8 * HOUR, value, low: value - 10, high: i === 1 ? 95 : value + 5 }));

  it("shades from the low to the peak, and says both", () => {
    render(<Sparkline series={{ label: "GPU", unit: "%", max: 100, samples: day }} />);
    expect(screen.getByTestId("sparkline-range")).toBeInTheDocument();
    expect(screen.getByText("low 10% · peak 95%")).toBeInTheDocument();
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("avg 23.8%");
  });

  it("is a wash to zero for single readings, and is cut where the line is", () => {
    expect(sparklineRange(samples([1, 2, 3]))).toBe("");
    const cut = sparklineRange(day, [day[2].t], 100);
    expect(cut.match(/Z/g)).toHaveLength(2);
  });

  it("names a span in days once it is one", () => {
    const t = (key: string, params?: Record<string, unknown>) => `${key}:${params?.count}`;
    expect(formatSpan(24 * HOUR, t as never)).toBe("24 h");
    expect(formatSpan(7 * 24 * HOUR, t as never)).toBe("health.days:7");
  });
});
