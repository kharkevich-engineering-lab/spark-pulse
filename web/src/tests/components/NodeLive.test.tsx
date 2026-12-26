/** The pieces a node's page is made of, at their edges: nothing reported,
 *  readings the hardware declines to give, and a kill that fails. */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { NodeCharts, NodeProcesses, NodeStatStrip, NodeStorage } from "@/components/nodes/NodeLive";
import type { ClusterNode, NodeStats } from "@/lib/types";

const NODE = { id: "n", name: "n", address: "", is_control_plane: true, state: "healthy" } as ClusterNode;

vi.mock("@/lib/api", () => ({ killGpuProcess: vi.fn() }));
import { killGpuProcess } from "@/lib/api";

function stats(over: Partial<NodeStats> = {}): NodeStats {
  return {
    id: "n", name: "", address: "", is_control_plane: true, reachable: true, error: null, unavailable: [],
    gpu: [], cpu: { total: 0, used: 0, free: 0, available: 0, usage_percent: 0 }, disk: [], processes: [],
    ...over,
  } as NodeStats;
}

describe("NodeLive pieces", () => {
  beforeEach(() => vi.clearAllMocks());

  it("says what is not reported rather than drawing zeros", () => {
    render(
      <>
        <NodeStatStrip node={NODE} stats={stats()} layout={null} loading={false} />
        <NodeStorage stats={stats()} />
        <NodeProcesses stats={stats()} onChanged={() => {}} />
      </>,
    );
    expect(screen.getByText("Memory not reported")).toBeInTheDocument();
    expect(screen.getByText("No GPU reported.")).toBeInTheDocument();
    expect(screen.queryByText("Power")).toBeNull();
    expect(screen.getByText("No agent")).toBeInTheDocument();
    expect(screen.getByText("This node reports no memory or disks.")).toBeInTheDocument();
    expect(screen.getByText("Nothing is holding the GPU.")).toBeInTheDocument();
  });

  it("waits, then says the node could not be asked, when the stats do not name it", () => {
    const { rerender } = render(<NodeStatStrip node={NODE} stats={undefined} layout={null} loading />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    rerender(<NodeStatStrip node={NODE} stats={undefined} layout={null} loading={false} />);
    expect(screen.getByText("Could not be asked")).toBeInTheDocument();
  });

  it("renders a GPU that declines every figure, and no memory bar for it", () => {
    render(
      <NodeStatStrip
        node={NODE}
        layout={null}
        loading={false}
        stats={stats({
          gpu: [
            {
              index: 0, gpu: "0", uuid: "", name: "", memory_total: 0, memory_used: 0, memory_free: 0, memory_supported: false,
              temperature: 70, utilization: null, power_draw: null, power_limit: null,
            } as never,
          ],
        })}
      />,
    );
    expect(screen.getByText("70°C")).toHaveClass("text-warn");
    expect(screen.getAllByText("—")).toHaveLength(2);
    expect(screen.queryByText("GPU memory")).toBeNull();
  });

  it("shows the draw against the limit when the GPU publishes one, and the draw alone when it does not", () => {
    const gpu = (limit: number | null) =>
      ({
        index: 0, gpu: "0", uuid: "u0", name: "G0", memory_total: 0, memory_used: 0, memory_free: 0,
        memory_supported: false, temperature: 40, utilization: 10, power_draw: 46.5, power_limit: limit,
      }) as never;
    const { rerender } = render(
      <NodeStatStrip node={NODE} stats={stats({ gpu: [gpu(170)] })} layout={null} loading={false} />,
    );
    expect(screen.getByText("47 / 170 W")).toBeInTheDocument();
    rerender(<NodeStatStrip node={NODE} stats={stats({ gpu: [gpu(null)] })} layout={null} loading={false} />);
    expect(screen.getByText("47 W")).toBeInTheDocument();
  });

  it("shows a Mac's pressure and GPU time, and offers to kill nothing", () => {
    const mac = stats({
      gpu_source: "iokit",
      thermal_state: "serious",
      mac_pressure: { level: "warning", available_percent: 40, wired: 2048, compressed: 1024, swap_used: 0 },
      gpu: [
        {
          index: 0, gpu: "GPU 0", uuid: "", name: "Apple M6", memory_total: 0, memory_used: 110, memory_free: 0,
          memory_supported: false, temperature: null, utilization: 41, power_draw: 8.13, power_limit: null,
        },
      ],
      processes: [
        { gpu_uuid: "", pid: 7, process_name: "llama-server", used_memory: 0, gpu_percent: 41.5 },
        { gpu_uuid: "", pid: 8, process_name: "WindowServer", used_memory: 0, gpu_percent: null },
      ],
    });
    render(
      <>
        <NodeStatStrip node={NODE} stats={mac} layout={null} loading={false} />
        <NodeProcesses stats={mac} onChanged={() => {}} />
      </>,
    );
    expect(within(screen.getByTestId("mac-pressure-n")).getByText("Warning")).toHaveClass("text-warn");
    expect(screen.queryByText("Temperature")).toBeNull();
    expect(within(screen.getByTestId("mac-thermal-n")).getByText("Hot")).toHaveClass("text-warn");
    expect(screen.getByText("8.1 W")).toBeInTheDocument();
    expect(screen.getByText("41.5%")).toBeInTheDocument();
    expect(screen.getByText("—")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("says a Mac's thermal state and power were not read, never zero", () => {
    const quiet = stats({
      gpu_source: "iokit",
      gpu: [
        {
          index: 0, gpu: "GPU 0", uuid: "", name: "Apple M6", memory_total: 0, memory_used: 110, memory_free: 0,
          memory_supported: false, temperature: null, utilization: 3, power_draw: null, power_limit: null,
        },
      ],
    });
    render(<NodeStatStrip node={NODE} stats={quiet} layout={null} loading={false} />);
    expect(within(screen.getByTestId("mac-thermal-n")).getByText("—")).toBeInTheDocument();
    expect(screen.queryByText(/ W$/)).toBeNull();
  });

  it("reads several GPUs one value each, with their memory and a chart per reading", () => {
    const gpu = (i: number, over: object) =>
      ({
        index: i, gpu: String(i), uuid: `u${i}`, name: `G${i}`, memory_total: 100, memory_used: 50, memory_free: 50,
        memory_supported: true, temperature: 40, utilization: 10 * (i + 1), power_draw: 50, power_limit: null, ...over,
      }) as never;
    const two = stats({ gpu: [gpu(0, {}), gpu(1, { temperature: null })] });
    const history = {
      "n|u0": [
        { label: "GPU utilization", unit: "%", samples: [] },
        { label: "Temperature", unit: "°C", samples: [] },
      ],
    };
    render(
      <>
        <NodeStatStrip node={NODE} stats={two} layout={null} loading={false} />
        <NodeCharts stats={two} history={history} />
      </>,
    );
    expect(screen.getByText("10% · 20%")).toBeInTheDocument();
    expect(screen.getByText("50 W · 50 W")).toBeInTheDocument();
    expect(screen.getByText("40°C")).toBeInTheDocument();
    // Two charts for the first GPU, each naming it because there are two.
    expect(screen.getAllByRole("heading", { name: "GPU utilization" })).toHaveLength(1);
    expect(screen.getAllByText("G0")).toHaveLength(2);
  });

  it("names each run's share of the memory under the bar", () => {
    const layout = {
      totalMb: 1000, usedMb: 400, freeMb: 600,
      segments: [
        { kind: "run", id: "d1", label: "qwen", mb: 300, color: "var(--run-1)" },
        { kind: "system", id: "", label: "", mb: 100, color: "var(--color-line)" },
      ],
    } as never;
    render(<NodeStatStrip node={NODE} stats={stats()} layout={layout} loading={false} />);
    expect(screen.getByRole("listitem")).toHaveTextContent("qwen");
  });

  const SHAPE = {
    page_size_bytes: 4096,
    free_bytes: 2 * 1024 ** 3,
    contiguous_bytes: 1024 ** 3,
    contiguous_percent: 50,
    largest_block_bytes: 32 * 1024 ** 2,
    fragmented: false,
    blocks: [],
  };

  it("says how much of the free memory is in large blocks", () => {
    render(<NodeStatStrip node={NODE} stats={stats({ memory_shape: SHAPE })} layout={null} loading={false} />);
    const cell = screen.getByTestId("memory-shape-n");
    expect(cell).toHaveTextContent("50%");
    expect(cell).toHaveTextContent("1.0 GB of 2.0 GB in blocks of 2 MiB or more · largest 32.0 MB");
    expect(within(cell).queryByText(/Fragmented/)).toBeNull();
  });

  it("warns when the free memory is shredded", () => {
    const shredded = { ...SHAPE, contiguous_percent: 12, fragmented: true };
    render(<NodeStatStrip node={NODE} stats={stats({ memory_shape: shredded })} layout={null} loading={false} />);
    expect(screen.getByText("Fragmented. Compact it before the next run.")).toBeInTheDocument();
    expect(screen.getByText("12%")).toHaveClass("text-warn");
  });

  it("shows no shape for a card with memory of its own", () => {
    const discrete = stats({
      memory_shape: SHAPE,
      gpu: [{ index: 0, gpu: "0", uuid: "u", name: "G", memory_supported: true, memory_total: 12288, memory_used: 100 } as never],
    });
    render(<NodeStatStrip node={NODE} stats={discrete} layout={null} loading={false} />);
    expect(screen.queryByTestId("memory-shape-n")).toBeNull();
  });

  it("draws a chart once there are samples, with no label of its own", () => {
    const one = stats({
      gpu: [{ index: 0, gpu: "0", uuid: "u", name: "G", memory_supported: false, temperature: 1, utilization: 1 } as never],
    });
    const samples = [
      { t: 0, value: 1 },
      { t: 5000, value: 2 },
      { t: 10000, value: 2 },
      { t: 15000, value: 3 },
    ];
    render(
      <NodeCharts stats={one} history={{ "n|u": [{ label: "GPU utilization", unit: "%", samples }] }} />,
    );
    expect(screen.getByRole("img", { name: /^GPU utilization/ })).toBeInTheDocument();
    expect(screen.getByTestId("sparkline-value")).toHaveTextContent("3%");
  });

  it("renders nothing for an unreachable node's charts, processes and storage", () => {
    const { container } = render(
      <>
        <NodeCharts stats={stats({ reachable: false })} history={{}} />
        <NodeProcesses stats={stats({ reachable: false })} onChanged={() => {}} />
        <NodeStorage stats={stats({ reachable: false })} />
      </>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("says a tracked process belongs to its run, and reports a kill that throws", async () => {
    const user = userEvent.setup();
    const onChanged = vi.fn();
    vi.mocked(killGpuProcess).mockRejectedValue(new Error("agent gone"));
    render(
      <NodeProcesses
        stats={stats({
          name: "",
          address: "",
          processes: [{ gpu_uuid: "g", pid: 7, process_name: "vllm", used_memory: 10, is_tracked: true, deployment: "run-1" } as never],
        })}
        onChanged={onChanged}
      />,
    );
    const row = screen.getByTestId("gpu-process-n-7");
    expect(row).toHaveTextContent("run-1");
    await user.click(within(row).getByRole("button", { name: /^Kill / }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Kill process" }));
    expect(await screen.findByText("agent gone")).toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "OK" }));
    await waitFor(() => expect(screen.queryByText("agent gone")).toBeNull());
    await user.click(within(row).getByRole("button", { name: /^Kill / }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("asks the nodes again after a kill that worked", async () => {
    const user = userEvent.setup();
    const onChanged = vi.fn();
    vi.mocked(killGpuProcess).mockResolvedValue({ killed: true } as never);
    render(
      <NodeProcesses
        stats={stats({ processes: [{ gpu_uuid: "g", pid: 8, process_name: "x", used_memory: 1, is_tracked: true } as never] })}
        onChanged={onChanged}
      />,
    );
    await user.click(screen.getByRole("button", { name: /^Kill / }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Kill process" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });
});
