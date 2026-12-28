/** The node page's Pressure chart: PSI and reclaim, or the reason there is none. */

import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import NodePressure, { mergeSignals, pressureSeries } from "@/components/nodes/NodePressure";
import { translatorFor } from "@/tests/translator";
import type { NodeSignalSample, NodeSignalsWindow } from "@/lib/types";

const T = translatorFor("en").t;
const T0 = 1_700_000_000;

function sample(i: number, over: Partial<NodeSignalSample> = {}): NodeSignalSample {
  return {
    t: T0 + i * 5,
    psi_some_avg10: 1 + i,
    psi_some_avg60: 0.5,
    psi_full_avg10: 0.2,
    psi_full_avg60: 0.1,
    reclaim_stalls_per_minute: 10 * i,
    compact_stalls_per_minute: null,
    compact_fails_per_minute: null,
    oom_kills_per_minute: null,
    major_faults_per_second: null,
    swap_in_per_second: null,
    swap_out_per_second: null,
    oom_kills_total: 0,
    counter_reset: false,
    gap: false,
    ...over,
  };
}

function win(over: Partial<NodeSignalsWindow> = {}): NodeSignalsWindow {
  return {
    node_id: "n",
    available: true,
    reason: null,
    detail: null,
    sample_interval_seconds: 5,
    window_seconds: 3600,
    volatile: true,
    started_at: T0,
    series: Array.from({ length: 6 }, (_, i) => sample(i)),
    ...over,
  };
}

describe("NodePressure", () => {
  it("names the loading and the empty state", () => {
    const { rerender } = render(<NodePressure window={null} loading />);
    expect(screen.getByText("Reading the node's memory pressure…")).toBeInTheDocument();
    rerender(<NodePressure window={null} />);
    expect(screen.getByText("No pressure samples yet.")).toBeInTheDocument();
  });

  it("draws PSI some, full and reclaim stalls", () => {
    expect(pressureSeries(win(), T).map((s) => s.label)).toEqual([
      "Memory stall, some (10 s)",
      "Memory stall, full (10 s)",
      "Reclaim stalls per minute",
    ]);
    render(<NodePressure window={win()} />);
    expect(screen.getByTestId("node-pressure")).toBeInTheDocument();
    expect(screen.queryByTestId("node-pressure-unavailable")).toBeNull();
  });

  it("says why when the node has no PSI, instead of an empty chart", () => {
    const w = win({
      available: false,
      reason: "no_psi",
      detail: "booted with psi=0",
      series: Array.from({ length: 6 }, (_, i) =>
        sample(i, { psi_some_avg10: null, psi_full_avg10: null }),
      ),
    });
    render(<NodePressure window={w} />);
    expect(screen.getByTestId("node-pressure-unavailable")).toHaveTextContent("psi=0");
    expect(pressureSeries(w, T).map((s) => s.label)).toEqual(["Reclaim stalls per minute"]);
  });

  it("falls back to a stock sentence when the node did not answer", () => {
    render(<NodePressure window={win({ available: false, reason: "unreachable", series: [] })} />);
    expect(screen.getByText("The node could not be asked.")).toBeInTheDocument();
  });

  it("breaks the reclaim line at a counter reset", () => {
    const w = win({
      series: [sample(0), sample(1, { counter_reset: true, reclaim_stalls_per_minute: null })],
    });
    const reclaim = pressureSeries(w, T).find((s) => s.label.startsWith("Reclaim"));
    expect(reclaim?.samples).toHaveLength(1);
    expect(reclaim?.breaks).toEqual([(T0 + 5) * 1000]);
  });

  it("breaks the reclaim line across a gap too", () => {
    const w = win({ series: [sample(0), sample(1, { gap: true, reclaim_stalls_per_minute: null })] });
    const reclaim = pressureSeries(w, T).find((s) => s.label.startsWith("Reclaim"));
    expect(reclaim?.breaks).toEqual([(T0 + 5) * 1000]);
  });

  it("shows a detail note on an available window, such as a slow node", () => {
    render(<NodePressure window={win({ detail: "slow to answer" })} />);
    expect(screen.getByTestId("node-pressure-note")).toHaveTextContent("slow to answer");
    expect(screen.queryByTestId("node-pressure-unavailable")).toBeNull();
  });

  it("says nothing was sampled when an available window is empty", () => {
    render(<NodePressure window={win({ series: [] })} />);
    expect(screen.getByText("No pressure samples yet.")).toBeInTheDocument();
  });

  describe("mergeSignals", () => {
    it("appends only newer readings and takes the newest status", () => {
      const prev = win({ series: [sample(0), sample(1)] });
      const next = win({ series: [sample(1), sample(2)], available: false, reason: "no_psi" });
      const merged = mergeSignals(prev, next)!;
      expect(merged.series.map((s) => s.t)).toEqual([T0, T0 + 5, T0 + 10]);
      expect(merged.reason).toBe("no_psi");
    });

    it("caps at what the control plane keeps", () => {
      const prev = win({ window_seconds: 15, series: [sample(0), sample(1), sample(2)] });
      const next = win({ window_seconds: 15, series: [sample(3)] });
      expect(mergeSignals(prev, next)!.series.map((s) => s.t)).toEqual([T0 + 5, T0 + 10, T0 + 15]);
    });

    it("asks for a fresh load when the control plane restarted", () => {
      expect(mergeSignals(win(), win({ started_at: T0 + 99 }))).toBeNull();
    });
  });

  it("draws the helper's stall times as their own series and says why when the probe is off", () => {
    const w = win({
      series: Array.from({ length: 3 }, (_, i) =>
        sample(i, { reclaim_stall_ms_per_min: 100 * i, compaction_stall_ms_per_min: 5 }),
      ),
    });
    const labels = pressureSeries(w, T).map((s) => s.label);
    expect(labels).toContain("Direct reclaim (ms/min)");
    expect(labels).toContain("Compaction (ms/min)");
    // A node without the probe has no such series, and the page says why.
    const off = win({ stalls: { available: false, reason: "this kernel has no BTF" } });
    expect(pressureSeries(off, T).map((s) => s.label)).not.toContain("Compaction (ms/min)");
    render(<NodePressure window={off} />);
    expect(screen.getByTestId("node-stalls-unavailable")).toHaveTextContent(
      "Stall times unavailable: this kernel has no BTF",
    );
  });

  it("says a server reason code in the operator's language, and passes other text through", () => {
    const off = win({ available: false, reason: "no_sample", detail: null, series: [] });
    render(<NodePressure window={off} />);
    expect(screen.getByTestId("node-pressure-unavailable")).toHaveTextContent("No sample has been taken yet.");
    expect(screen.queryByText("no_sample")).toBeNull();
  });

  it("names a compaction that is not measured and a probe that is degraded without calling reclaim a zero", () => {
    const w = win({
      stalls: { available: true, reason: null, compaction: "it would not attach", degraded: "threshold refused" },
    });
    render(<NodePressure window={w} />);
    expect(screen.getByTestId("node-compaction-unavailable")).toHaveTextContent(
      "Compaction time is not measured: it would not attach",
    );
    expect(screen.getByTestId("node-stalls-degraded")).toHaveTextContent("Stall probe degraded: threshold refused");
  });

  it("says what the node's memory guard is doing, and stays quiet while it starts", () => {
    const guard = (over: Partial<NonNullable<NodeSignalsWindow["memory_guard"]>>) =>
      win({ memory_guard: { mode: "warn", state: "watching", reason: null, locked: true, age_seconds: 2, last_known: false, ...over } });
    const { rerender } = render(<NodePressure window={guard({})} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("Memory guard: watching this node.");
    rerender(<NodePressure window={guard({ mode: "stop" })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("it will stop a run that is its own and is clearly the cause");
    rerender(
      <NodePressure
        window={guard({ wanted: "stop", reason: "Settings asks for 'stop' and this node is on 'warn'; it did not take it." })}
      />,
    );
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("Settings asks for 'stop' and this node is on 'warn'");
    rerender(<NodePressure window={guard({ locked: false })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("not locked");
    rerender(<NodePressure window={guard({ state: "warning" })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("Memory is short on this node now.");
    expect(screen.getByTestId("node-memory-guard").className).toContain("text-warn");
    rerender(<NodePressure window={guard({ state: "off", mode: "off" })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("off on this node");
    rerender(<NodePressure window={guard({ state: "unsupported", reason: "no PSI" })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("cannot watch this node: no PSI");
    rerender(<NodePressure window={guard({ state: "unsupported", reason: null })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("The node's agent did not answer.");
    rerender(<NodePressure window={guard({ state: "starting" })} />);
    expect(screen.queryByTestId("node-memory-guard")).toBeNull();
    rerender(<NodePressure window={guard({ state: "agent_old", mode: null })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("too old to have it");
    rerender(<NodePressure window={guard({ state: "not_running", reason: "started none" })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("is not running: started none");
    expect(screen.getByTestId("node-memory-guard")).not.toHaveTextContent("too old");
    // A refused mode is shown with the node's own words.
    rerender(<NodePressure window={guard({ reason: "The node did not take the mode 'stop': no" })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("did not take the mode 'stop': no");
    // Warns counted since, and records the guard had to drop.
    rerender(
      <NodePressure
        window={guard({
          more_warns: 3,
          last_warn_ms: 1_700_000_000_000,
          dropped: { samples: 1, verdicts: 2, events: 0 },
        })}
      />,
    );
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("3 more since, the last at");
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("dropped 3 records");
    rerender(<NodePressure window={guard({ more_warns: 0, dropped: { samples: 0, verdicts: 0, events: 0 } })} />);
    expect(screen.getByTestId("node-memory-guard")).not.toHaveTextContent("more since");
    rerender(<NodePressure window={guard({ state: "stalled", reason: "the guard's thread has not run for 12 s" })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("stopped running: the guard's thread has not run for 12 s");
    // A node that cannot be asked shows its last word and its age, never a bare state.
    rerender(<NodePressure window={guard({ last_known: true, age_seconds: 600 })} />);
    expect(screen.getByTestId("node-memory-guard")).toHaveTextContent("Last known 10 min ago");
    rerender(<NodePressure window={guard({ state: "warning", last_known: true, age_seconds: 30 })} />);
    expect(screen.getByTestId("node-memory-guard").className).not.toContain("text-warn");
    // A node not asked yet says nothing.
    rerender(<NodePressure window={win()} />);
    expect(screen.queryByTestId("node-memory-guard")).toBeNull();
  });
});
