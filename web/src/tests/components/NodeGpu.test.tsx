/** The node page's GPU section: only what the device reported, a chip only for
 *  a fault, and never "0 MHz" for a field nobody measured. */

import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import NodeGpu, { gpuThrottleFindings } from "@/components/nodes/NodeGpu";
import { translate } from "@/lib/i18n";
import type { GPUStats, NodeStats } from "@/lib/types";

const t = (key: string, vars?: Record<string, string | number>) => translate("en", key, vars);

function gpu(over: Partial<GPUStats> = {}): GPUStats {
  return {
    index: 0, gpu: "GPU 0", uuid: "g0", name: "NVIDIA GB10", memory_total: 0, memory_used: 0, memory_free: 0,
    memory_supported: false, temperature: 57, utilization: 12, power_draw: 15.3, power_limit: null,
    ...over,
  };
}

/** What the SPARK simulation profile reports: the GB10 subset. */
const GB10 = gpu({
  graphics_clock_mhz: 2405, graphics_clock_max_mhz: 3003,
  sm_clock_mhz: 2405, sm_clock_max_mhz: 3003,
  video_clock_mhz: 2080, video_clock_max_mhz: 3003,
  mem_clock_mhz: null, mem_clock_max_mhz: null,
  performance_state: "P0",
  throttle_reasons: [], throttle_faults: [],
  ecc_corrected: null, ecc_uncorrected: null,
  energy_millijoules: 50_648_483_783,
  pcie_gen: null, pcie_width: null,
  driver_version: "580.159.03", cuda_driver_version: "13.0",
});

function stats(over: Partial<NodeStats> = {}): NodeStats {
  return {
    id: "n", name: "n", address: "", is_control_plane: true, reachable: true, error: null, unavailable: [],
    gpu: [GB10], gpu_source: "nvml", cpu: { total: 0, used: 0, free: 0, available: 0, usage_percent: 0 },
    disk: [], processes: [],
    ...over,
  } as NodeStats;
}

describe("NodeGpu", () => {
  it("shows the GB10 subset and hides what it does not report", () => {
    render(<NodeGpu stats={stats()} />);
    expect(screen.getByText("Graphics clock")).toBeInTheDocument();
    expect(screen.getAllByText("2405 / 3003 MHz")).toHaveLength(2);
    expect(screen.getByText("2080 / 3003 MHz")).toBeInTheDocument();
    expect(screen.getByText("P0")).toBeInTheDocument();
    expect(screen.getByText("14.1 kWh")).toBeInTheDocument();
    expect(screen.getByText("580.159.03 (CUDA 13.0)")).toBeInTheDocument();
    expect(screen.queryByText("Memory clock")).toBeNull();
    expect(screen.queryByText("ECC errors")).toBeNull();
    expect(screen.queryByText("PCIe link")).toBeNull();
    expect(screen.queryByText(/0 MHz$/)).toBeNull();
    expect(screen.queryAllByTestId("gpu-throttle-chip")).toHaveLength(0);
    expect(screen.getByTestId("gpu-source")).toHaveTextContent("Measured by NVML.");
  });

  it("shows a Mac's working set and who sets its limit", () => {
    const mac = (wired: number) =>
      stats({ gpu_source: "iokit", gpu: [gpu({ name: "Apple M6", memory_used: 0, working_set_used: null, working_set: 12288, wired_limit_mb: wired })] });
    const { rerender } = render(<NodeGpu stats={mac(0)} />);
    // Not read is a dash, never "0 MB in use".
    expect(screen.getByText(/^— in use, .* recommended at most$/)).toBeInTheDocument();
    expect(screen.getByText("Set by macOS")).toBeInTheDocument();
    expect(screen.getByTestId("gpu-source")).toHaveTextContent("Measured by macOS.");
    rerender(<NodeGpu stats={mac(14336)} />);
    expect(screen.queryByText("Set by macOS")).toBeNull();
  });

  it("shows a Mac's clock against its fastest state, or says why there is none", () => {
    const mac = (detail: string | null, clock: number | null) =>
      stats({
        gpu_source: "iokit",
        gpu_source_detail: detail,
        gpu: [gpu({ name: "Apple M6", working_set: 12288, graphics_clock_mhz: clock, graphics_clock_max_mhz: clock && 1735 })],
      });
    const { rerender } = render(<NodeGpu stats={mac(null, 1354)} />);
    expect(screen.getByText(/1354.*1735/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Why there is no clock" })).toBeNull();
    rerender(<NodeGpu stats={mac("GPU clock: helper: not running", null)} />);
    expect(screen.getByRole("button", { name: "Why there is no clock" })).toBeInTheDocument();
  });

  it("draws no card when nvidia-smi answered and reported none of it", () => {
    const { container } = render(
      <NodeGpu
        stats={stats({ gpu: [gpu()], gpu_source: "nvidia-smi", gpu_source_detail: "the sensor is not beside the agent" })}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("says nvidia-smi measured it, and why not NVML, when there is something to show", () => {
    render(
      <NodeGpu
        stats={stats({
          gpu: [gpu({ driver_version: "580.1" })],
          gpu_source: "nvidia-smi",
          gpu_source_detail: "the sensor is not beside the agent",
        })}
      />,
    );
    expect(screen.getByTestId("gpu-source")).toHaveTextContent("Measured by nvidia-smi.");
    expect(screen.getByRole("button", { name: "Why not NVML" })).toBeInTheDocument();
  });

  it("says when one GPU of several reported nothing, each named with its index", () => {
    render(<NodeGpu stats={stats({ gpu: [GB10, gpu({ index: 1, uuid: "g1" })] })} />);
    expect(screen.getByTestId("gpu-block-0")).toHaveTextContent("NVIDIA GB10 #0");
    expect(screen.getByTestId("gpu-block-1")).toHaveTextContent("NVIDIA GB10 #1");
    expect(screen.getByTestId("gpu-block-1")).toHaveTextContent("No clocks or counters reported.");
  });

  it("still shows a fault on a GPU with no rows", () => {
    render(<NodeGpu stats={stats({ gpu: [gpu({ throttle_faults: ["thermal"] })] })} />);
    expect(screen.getByTestId("gpu-throttle-chip")).toHaveTextContent("Slowed down by heat");
  });

  it("ignores a fault name it does not know, inherited keys included", () => {
    const { container } = render(
      <NodeGpu stats={stats({ gpu: [gpu({ throttle_faults: ["constructor", "toString"] as never })] })} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("shows the memory clock, ECC and PCIe when a card reports them", () => {
    render(
      <NodeGpu
        stats={stats({
          gpu_source: null,
          gpu: [
            gpu({
              mem_clock_mhz: 7501, mem_clock_max_mhz: null,
              ecc_corrected: 3, ecc_uncorrected: 1,
              pcie_gen: 4, pcie_width: 16,
              driver_version: "580.1",
            }),
            gpu({ index: 1, uuid: "g1", name: "", ecc_corrected: 0, pcie_gen: 3 }),
          ],
        })}
      />,
    );
    expect(screen.getByText("7501 MHz")).toBeInTheDocument();
    expect(screen.getByText("3 corrected · 1 uncorrected")).toHaveClass("text-bad");
    expect(screen.getByText("0 corrected")).not.toHaveClass("text-bad");
    expect(screen.getByText("Gen 4 x16")).toBeInTheDocument();
    expect(screen.getByText("Gen 3")).toBeInTheDocument();
    expect(screen.getByText("580.1")).toBeInTheDocument();
    // Two GPUs: each is named, with its index.
    expect(screen.getByText("NVIDIA GB10 #0")).toBeInTheDocument();
    expect(screen.getByText("GPU 0 #1")).toBeInTheDocument();
    expect(screen.queryByTestId("gpu-source")).toBeNull();
  });

  it("chips a fault and never idle", () => {
    const { rerender } = render(
      <NodeGpu
        stats={stats({
          gpu: [{ ...GB10, throttle_reasons: ["idle", "sw_power_cap", "hw_thermal_slowdown"], throttle_faults: ["power_cap", "thermal"] }],
        })}
      />,
    );
    const chips = screen.getAllByTestId("gpu-throttle-chip");
    expect(chips.map((c) => c.textContent)).toEqual(["Held at the power limit", "Slowed down by heat"]);
    rerender(<NodeGpu stats={stats({ gpu: [{ ...GB10, throttle_reasons: ["idle"], throttle_faults: [] }] })} />);
    expect(screen.queryAllByTestId("gpu-throttle-chip")).toHaveLength(0);
    expect(screen.queryByText(/idle/i)).toBeNull();
  });

  it("draws nothing for a node with no GPU or that could not be asked", () => {
    const { container, rerender } = render(<NodeGpu stats={stats({ gpu: [] })} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<NodeGpu stats={stats({ reachable: false })} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("gpuThrottleFindings", () => {
  it("is one finding per throttled GPU, indexed on a multi-GPU node, and none for idle", () => {
    const throttled = stats({
      gpu: [
        { ...GB10, throttle_faults: ["power_cap", "power_brake", "hw_slowdown"] },
        { ...GB10, index: 1, throttle_reasons: ["idle"], throttle_faults: [] },
        { ...GB10, index: 2, throttle_faults: null },
      ],
    });
    const findings = gpuThrottleFindings(throttled, t);
    expect(findings).toEqual([
      {
        code: "gpu-throttled-0",
        severity: "warning",
        summary: "NVIDIA GB10 #0: Held at the power limit, Slowed down by the power brake, Slowed down by the hardware.",
        remedy: "",
        node_ids: ["n"],
      },
    ]);
    expect(gpuThrottleFindings(undefined, t)).toEqual([]);
    expect(gpuThrottleFindings({ ...throttled, reachable: false }, t)).toEqual([]);
  });

  it("reads holding at the power cap as information, not a warning", () => {
    const [cap] = gpuThrottleFindings(stats({ gpu: [{ ...GB10, throttle_faults: ["power_cap"] }] }), t);
    expect(cap.severity).toBe("info");
    expect(cap.summary).toBe("NVIDIA GB10: Held at the power limit.");
    const [hot] = gpuThrottleFindings(stats({ gpu: [{ ...GB10, throttle_faults: ["power_cap", "thermal"] }] }), t);
    expect(hot.severity).toBe("warning");
  });

  it("names a GPU with no name by its slot", () => {
    const [finding] = gpuThrottleFindings(stats({ gpu: [gpu({ name: "", throttle_faults: ["thermal"] })] }), t);
    expect(finding.summary).toBe("GPU 0: Slowed down by heat.");
  });
});
