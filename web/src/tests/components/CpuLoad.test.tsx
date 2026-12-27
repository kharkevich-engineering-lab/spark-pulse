/** The CPU on a node's page, its card, its history, and the note on a run. */

import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { NodeHistory, NodeStatStrip } from "@/components/nodes/NodeLive";
import NodeCard from "@/components/overview/NodeCard";
import CpuBoundNote, { nodesOf } from "@/components/CpuBoundNote";
import type { ClusterNode, Deployment, NodeStats, NodeUsage, UsageReading } from "@/lib/types";

const read = vi.hoisted(() => ({ nodes: [] as unknown[], usage: null as unknown }));
vi.mock("@/lib/api", () => ({
  fetchNodes: vi.fn(() => Promise.resolve(read.nodes)),
  fetchUsageHistory: vi.fn(() => Promise.resolve(read.usage)),
}));

const NODE = { id: "n1", name: "spark-1", address: "", is_control_plane: true, state: "healthy" } as ClusterNode;
const PEER = { id: "n2", name: "spark-2", address: "10.0.0.2", is_control_plane: false, state: "healthy" } as ClusterNode;

function stats(over: Partial<NodeStats> = {}): NodeStats {
  return {
    id: "n1", name: "spark-1", address: "", is_control_plane: true, reachable: true, error: null, unavailable: [],
    gpu: [], cpu: { total: 0, used: 0, free: 0, available: 0, usage_percent: 0 }, disk: [], processes: [],
    ...over,
  } as NodeStats;
}

const point = (t: number, core: number | null, gpu = 20): UsageReading => ({
  t, memory_used: null, memory_total: null, cpu: 5, cpu_busiest_core: core,
  gpus: [{ uuid: "u", utilization: gpu, temperature: null, power: null, memory_used: null, memory_total: null }],
});
const usage = (id: string, series: UsageReading[]): NodeUsage => ({ id, available: true, reason: null, detail: null, series });

describe("the CPU tile", () => {
  it("shows the total, and the busiest core under it", () => {
    render(<NodeStatStrip node={NODE} stats={stats({ cpu_percent: 5.2, cpu_busiest_core_percent: 97.6 })} layout={null} loading={false} />);
    const tile = screen.getByTestId("cpu-n1");
    expect(tile).toHaveTextContent("CPU");
    expect(tile).toHaveTextContent("5%");
    expect(tile).toHaveTextContent("busiest core 98%");
  });

  it("says nothing it does not know: no percent, no busiest core, and 0 is a reading", () => {
    const { rerender } = render(<NodeStatStrip node={NODE} stats={stats()} layout={null} loading={false} />);
    expect(screen.queryByTestId("cpu-n1")).toBeNull();
    expect(screen.queryByText(/busiest core/)).toBeNull();
    rerender(<NodeStatStrip node={NODE} stats={stats({ cpu_percent: 0, cpu_busiest_core_percent: 0 })} layout={null} loading={false} />);
    expect(screen.getByTestId("cpu-n1")).toHaveTextContent("0%");
    expect(screen.getByText("busiest core 0%")).toBeInTheDocument();
  });

  it("says the hottest sensor under the GPU's own temperature, and nothing when none is known", () => {
    const gpu = [{ gpu: 0, name: "GB10", uuid: "u", temperature: 57, memory_supported: false }] as unknown as NodeStats["gpu"];
    const { rerender } = render(
      <NodeStatStrip node={NODE} stats={stats({ gpu, hottest_sensor: { celsius: 70.6, name: "acpitz (thermal_zone3)" } })} layout={null} loading={false} />,
    );
    expect(screen.getByText("57°C")).toBeInTheDocument();
    expect(screen.getByTestId("hottest-n1")).toHaveTextContent("hottest sensor 71°C");
    expect(screen.getByTestId("hottest-n1")).toHaveAttribute("title", "acpitz (thermal_zone3)");
    rerender(<NodeStatStrip node={NODE} stats={stats({ gpu })} layout={null} loading={false} />);
    expect(screen.queryByTestId("hottest-n1")).toBeNull();
  });

  it("is not drawn for a node that did not answer", () => {
    render(<NodeStatStrip node={NODE} stats={stats({ reachable: false })} layout={null} loading={false} />);
    expect(screen.queryByTestId("cpu-n1")).toBeNull();
  });
});

describe("the CPU on the card and in the history", () => {
  it("adds the total to the card, and nothing for an agent that does not say", () => {
    const { rerender } = render(
      <MemoryRouter><NodeCard stats={stats({ cpu_percent: 12.4, cpu_busiest_core_percent: 90 })} layout={null} /></MemoryRouter>,
    );
    expect(screen.getByText("CPU")).toBeInTheDocument();
    expect(screen.getByText("12%")).toBeInTheDocument();
    rerender(<MemoryRouter><NodeCard stats={stats()} layout={null} /></MemoryRouter>);
    expect(screen.queryByText("CPU")).toBeNull();
  });

  it("draws the total and the busiest core as lines, and none for a node that never said", () => {
    const series = [0, 10, 20, 30].map((t) => point(t, 99));
    const { unmount } = render(<NodeHistory usage={usage("n1", series)} now={35} />);
    expect(screen.getByText("CPU use")).toBeInTheDocument();
    expect(screen.getByText("Busiest core")).toBeInTheDocument();
    unmount();
    const silent = series.map((r) => ({ ...r, cpu: undefined, cpu_busiest_core: undefined }));
    render(<NodeHistory usage={usage("n1", silent)} now={35} />);
    expect(screen.queryByText("CPU use")).toBeNull();
    expect(screen.queryByText("Hottest sensor")).toBeNull();
  });

  it("adds one line for the hottest sensor", () => {
    const series = [0, 10, 20, 30].map((t) => ({ ...point(t, 99), hottest_sensor: 70 }));
    render(<NodeHistory usage={usage("n1", series)} now={35} />);
    expect(screen.getByText("Hottest sensor")).toBeInTheDocument();
  });
});

describe("the note on a run", () => {
  const run = { id: "r", status: "running", phase: "running", nodes: [], ranks: [{ rank: 0, node: "", host: "spark-1", container_name: "c", is_head: true }] } as unknown as Deployment;
  const stuck = Array.from({ length: 7 }, (_, i) => point(Date.now() / 1000 - 60 + i * 10, 99));
  const window = (nodes: NodeUsage[]) => ({ now: Date.now() / 1000, sample_interval_seconds: 10, window_seconds: 3600, started_at: 1, nodes });

  it("finds the registry nodes a run sits on, the control node for an empty address", () => {
    expect(nodesOf(run, [PEER, NODE])).toEqual([NODE]);
    const two = { ...run, ranks: [run.ranks![0], { ...run.ranks![0], rank: 1, node: "10.0.0.2" }] } as Deployment;
    expect(nodesOf(two, [NODE, PEER])).toEqual([NODE, PEER]);
    expect(nodesOf({ ...run, ranks: [], nodes: ["10.0.0.2"] } as unknown as Deployment, [NODE, PEER])).toEqual([PEER]);
    expect(nodesOf({ ...run, ranks: [], nodes: [] } as unknown as Deployment, [NODE])).toEqual([NODE]);
  });

  it("says it, in one sentence naming the node, when the readings agree", async () => {
    read.nodes = [NODE];
    read.usage = window([usage("n1", stuck)]);
    render(<CpuBoundNote run={run} />);
    expect(await screen.findByTestId("cpu-bound-note")).toHaveTextContent(/^On spark-1, one CPU core has been near its limit/);
  });

  it("says nothing when the GPU is busy, or the run is not serving", async () => {
    read.nodes = [NODE];
    read.usage = window([usage("n1", stuck.map((r) => ({ ...r, gpus: [{ ...r.gpus[0], utilization: 80 }] })))]);
    const { rerender } = render(<CpuBoundNote run={run} />);
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByTestId("cpu-bound-note")).toBeNull();
    read.usage = window([usage("n1", stuck)]);
    rerender(<CpuBoundNote run={{ ...run, phase: "starting", status: "starting" } as Deployment} />);
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByTestId("cpu-bound-note")).toBeNull();
  });
});
