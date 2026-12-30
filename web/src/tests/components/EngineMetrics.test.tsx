/** The engine's own metrics, and the four things this panel refuses to draw.
 *
 * The panel exists because the engines publish real numbers we were throwing
 * away. Its contract is as much about silence as about numbers: when the
 * engine publishes nothing the panel must say why, in words, rather than
 * render an axis with no line on it — and it must never turn a histogram into
 * a percentile, a counter reset into a negative rate, or an overwritten
 * `started_at` into a restart series.
 */

import { describe, expect, it } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import EngineMetricsPanel, { engineSeries, reportsRequests, wasBusy } from "@/components/EngineMetrics";
import { translatorFor } from "@/tests/translator";

/** The series name themselves through the dictionary, so the helper takes a
 *  translator; these assertions quote the English one. */
const T = translatorFor("en").t;
import type { EngineMetricSample, EngineMetricsWindow } from "@/lib/types";

const T0 = 1_700_000_000;

function sample(over: Partial<EngineMetricSample> = {}): EngineMetricSample {
  return {
    t: T0,
    running: 2,
    waiting: 0,
    kv_fraction: 0.42,
    prompt_tokens_total: 1000,
    generation_tokens_total: 500,
    preemptions_total: 3,
    prompt_tokens_per_second: 34,
    generation_tokens_per_second: 19,
    preemptions_per_second: 0,
    counter_reset: false,
    ...over,
  };
}

function window(over: Partial<EngineMetricsWindow> = {}): EngineMetricsWindow {
  return {
    deployment_id: "dep-1",
    available: true,
    reason: null,
    detail: null,
    sample_interval_seconds: 5,
    step_seconds: null,
    samples: [
      sample(),
      sample({ t: T0 + 5, running: 3, waiting: 2 }),
      sample({ t: T0 + 10, running: 3, waiting: 4 }),
      sample({ t: T0 + 15, running: 4, waiting: 7 }),
    ],
    ...over,
  };
}

describe("before anything has been read", () => {
  it("says it is reading while the first request is in flight", () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={null} loading />);

    expect(screen.getByText("Reading the engine's metrics…")).toBeInTheDocument();
  });

  it("says there is nothing yet when it is not", () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={null} />);

    expect(screen.getByText("No engine metrics yet.")).toBeInTheDocument();
  });
});

describe("when the engine publishes nothing", () => {
  it("gives the operator the reason instead of an empty chart", () => {
    render(
      <EngineMetricsPanel range={3600} onRange={() => {}}
        window={window({
          available: false,
          reason: "not_enabled",
          detail:
            "SGLang serves /metrics only when it is started with --enable-metrics.",
          samples: [],
        })}
      />,
    );

    expect(screen.getByText("Engine metrics unavailable")).toBeInTheDocument();
    expect(screen.getByText(/--enable-metrics/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.queryByText("Requests running")).toBeNull();
  });

  it("still says something when the backend gave no sentence", () => {
    render(
      <EngineMetricsPanel range={3600} onRange={() => {}}
        window={window({ available: false, reason: "unreachable", detail: null, samples: [] })}
      />,
    );

    expect(
      screen.getByText("The engine published nothing this build could read."),
    ).toBeInTheDocument();
  });

  it("does not draw samples that arrived before it went unavailable", () => {
    render(
      <EngineMetricsPanel range={3600} onRange={() => {}}
        window={window({ available: false, reason: "not_running", detail: "Stopped." })}
      />,
    );

    expect(screen.getByTestId("engine-metrics-unavailable")).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
  });
});

describe("the charts", () => {
  const valueOf = (label: string) => within(screen.getByText(label).parentElement!).getByTestId("sparkline-value");

  it("heads each one with its newest reading, the KV fraction as a percentage", () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window()} />);

    expect(valueOf("Requests running")).toHaveTextContent("4");
    expect(valueOf("Queue depth")).toHaveTextContent("7");
    expect(valueOf("KV cache used")).toHaveTextContent("42%");
    expect(valueOf("Output tokens/s")).toHaveTextContent("19");
    expect(screen.getByText("Requests running").parentElement).toHaveAttribute(
      "title",
      expect.stringContaining("decoding right now"),
    );
  });

  /** An image engine counts requests, not tokens: no KV cache, no tokens. */
  it("fits an image run: finished requests, and no figure it could never fill", () => {
    const image = sample({
      kv_fraction: null,
      prompt_tokens_total: null,
      generation_tokens_total: null,
      preemptions_total: null,
      prompt_tokens_per_second: null,
      generation_tokens_per_second: null,
      preemptions_per_second: null,
      completed_total: 7,
    });
    const w = window({ samples: [0, 5, 10, 15].map((s) => ({ ...image, t: T0 + s, completed_total: s ? 8 : 7 })) });
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={w} />);

    expect(screen.getByText("Requests finished").parentElement).toHaveTextContent("8");
    // Not "decoding": a request counter may count the jobs waiting their turn.
    expect(screen.getByText("Requests running").parentElement).toHaveAttribute(
      "title",
      expect.stringContaining("taken and not finished"),
    );
    expect(screen.queryByText("Preemptions")).toBeNull();
    expect(engineSeries(w, T).map((s) => s.label)).toEqual(["Requests running", "Queue depth"]);
  });

  it("will not draw a line from one sample, and says why", () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window({ samples: [sample()] })} />);

    expect(screen.getByText(/^1 of 4 samples so far/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("says behind its tip how long the points are kept, and why there are no percentiles", async () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window()} />);

    await userEvent.click(screen.getByRole("button", { name: "About these figures" }));
    expect(screen.getByText(/kept for 30 days/)).toBeInTheDocument();
    expect(screen.getByText(/Latency percentiles are not shown/)).toBeInTheDocument();
  });
});

describe("the totals", () => {
  it("counts what the engine has done since it started, shortening a long count", () => {
    const samples = window().samples.map((s) => ({ ...s, completed_total: 1163, prompt_tokens_total: 606_532_087 }));
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window({ samples })} />);

    const totals = screen.getByTestId("engine-metrics-totals");
    expect(totals).toHaveTextContent("Requests finished1,163");
    expect(totals).toHaveTextContent("Prompt tokens606.5M");
    expect(totals).toHaveTextContent("Preemptions3");
  });

  it("leaves out what the engine does not count, and itself when that is everything", () => {
    const none = { completed_total: null, prompt_tokens_total: null, generation_tokens_total: null, preemptions_total: null };
    const { rerender } = render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window()} />);
    expect(screen.queryByText("Requests finished")).toBeNull();
    rerender(<EngineMetricsPanel range={3600} onRange={() => {}} window={window({ samples: window().samples.map((s) => ({ ...s, ...none })) })} />);
    expect(screen.queryByTestId("engine-metrics-totals")).toBeNull();
  });
});

describe("a window nothing was asked in", () => {
  const quiet = { running: 0, waiting: 0, kv_fraction: 0, generation_tokens_per_second: 0, prompt_tokens_per_second: 0, completed_total: 9 };
  const at = (over: Partial<EngineMetricSample>, i = 0) => sample({ ...quiet, t: T0 + i * 1200, ...over });

  it("is one sentence, not five lines at zero", () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window({ samples: [0, 1, 2, 3].map((i) => at({}, i)) })} />);

    expect(screen.getByTestId("engine-metrics-idle")).toHaveTextContent("Idle: no requests in the last 1 h.");
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.getByText("Requests finished").parentElement).toHaveTextContent("9");
  });

  it("waits for a minute of quiet before it says so", () => {
    const quick = [0, 5, 10, 15].map((s) => at({ t: T0 + s }));
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window({ samples: quick })} />);
    expect(screen.queryByTestId("engine-metrics-idle")).toBeNull();
  });

  it("does not call an engine idle that says nothing of its requests", () => {
    const silent = { running: null, waiting: null, completed_total: null, generation_tokens_per_second: null };
    expect(reportsRequests([at(silent), at(silent)])).toBe(false);
    expect(reportsRequests([at(silent), at({ ...silent, running: 0 })])).toBe(true);
  });

  it("is not idle once a request ran, waited, wrote or finished between two readings", () => {
    expect(wasBusy([at({}), at({})])).toBe(false);
    expect(wasBusy([at({}), at({ running: 1 })])).toBe(true);
    expect(wasBusy([at({}), at({ waiting: 1 })])).toBe(true);
    expect(wasBusy([at({}), at({ generation_tokens_per_second: 3 })])).toBe(true);
    expect(wasBusy([at({}), at({ completed_total: 10 })])).toBe(true);
  });

  it("does not take a health check's prompt token for a request, unless nothing better is counted", () => {
    expect(wasBusy([at({}), at({ prompt_tokens_per_second: 0.2 })])).toBe(false);
    const uncounted = { completed_total: null };
    expect(wasBusy([at(uncounted), at({ ...uncounted, prompt_tokens_per_second: 40 })])).toBe(true);
  });
});

describe("a counter reset", () => {
  const reset = window({
    samples: [
      sample(),
      sample({
        t: T0 + 5,
        prompt_tokens_total: 4,
        generation_tokens_total: 2,
        prompt_tokens_per_second: null,
        generation_tokens_per_second: null,
        counter_reset: true,
      }),
      sample({ t: T0 + 10, generation_tokens_per_second: 12 }),
    ],
  });

  it("is explained as an engine restart, not drawn as a dip", () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={reset} />);

    expect(screen.getByTestId("engine-metrics-reset")).toHaveTextContent(
      /counters restarted 1 time/,
    );
    expect(screen.getByTestId("engine-metrics-reset")).toHaveTextContent(
      /unknown rather than zero/,
    );
  });

  it("pluralises several resets", () => {
    render(
      <EngineMetricsPanel range={3600} onRange={() => {}}
        window={window({
          samples: [
            sample(),
            sample({ t: T0 + 5, counter_reset: true }),
            sample({ t: T0 + 10, counter_reset: true }),
          ],
        })}
      />,
    );

    expect(screen.getByTestId("engine-metrics-reset")).toHaveTextContent(
      /restarted 2 times/,
    );
  });

  it("says nothing about resets when the counters only grew", () => {
    render(<EngineMetricsPanel range={3600} onRange={() => {}} window={window()} />);

    expect(screen.queryByTestId("engine-metrics-reset")).toBeNull();
  });

  it("breaks the rate line at the reset", () => {
    const [outputs] = engineSeries(reset, T).filter((s) => s.label === "Output tokens/s");

    // The reset sample carries no rate, so it is not a point at all; the
    // series declares the instant so the line is cut rather than bridged.
    expect(outputs.samples.map((s) => s.t)).toEqual([T0 * 1000, (T0 + 10) * 1000]);
    expect(outputs.breaks).toContain((T0 + 5) * 1000);
  });
});

describe("engineSeries", () => {
  it("puts the timestamps in milliseconds, because the chart's axis is", () => {
    const [running] = engineSeries(window(), T);

    expect(running.samples[0].t).toBe(T0 * 1000);
  });

  it("scales the KV fraction to a percentage and leaves the counts alone", () => {
    const series = engineSeries(window(), T);
    const kv = series.find((s) => s.label === "KV cache used")!;
    const running = series.find((s) => s.label === "Requests running")!;

    expect(kv.samples[0].value).toBeCloseTo(42);
    expect(running.samples[0].value).toBe(2);
  });

  it("drops a series the engine never reported rather than charting zeroes", () => {
    const series = engineSeries(
      window({
        samples: [
          sample({ waiting: null, kv_fraction: null }),
          sample({ t: T0 + 5, waiting: null, kv_fraction: null }),
        ],
      }),
      T,
    );

    expect(series.map((s) => s.label)).not.toContain("Queue depth");
    expect(series.map((s) => s.label)).not.toContain("KV cache used");
    expect(series.map((s) => s.label)).toContain("Requests running");
  });

  it("keeps a sample whose value is zero, which is a measurement", () => {
    const series = engineSeries(
      window({
        samples: [sample({ waiting: 0 }), sample({ t: T0 + 5, waiting: 0 })],
      }),
      T,
    );

    expect(series.find((s) => s.label === "Queue depth")!.samples).toHaveLength(2);
  });
});
