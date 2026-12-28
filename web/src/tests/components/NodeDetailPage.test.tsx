/** A node's own page: what it is, how full it is, and what is wrong with it.
 *
 * It replaced a panel beside the node list that scrolled on its own inside a
 * scrolling page. What is pinned: the figures stay above the tabs, a tab is an
 * address, every reading comes from the node's own agent, the doctor is asked only when
 * somebody runs it, a node that could not be asked says why, and forgetting
 * the node leaves its page for the list.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import NodeDetailPage from "@/pages/NodeDetailPage";
import type { ClusterNode, NodeStats } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  fetchNodes: vi.fn(),
  fetchNodeDiagnostics: vi.fn(),
  fetchUsageHistory: vi.fn(() => Promise.resolve({ now: 40, started_at: 0, nodes: [] })),
  fetchNodeSignals: vi.fn(() => Promise.reject(new Error("not asked"))),
  fetchNodeHelper: vi.fn(() => Promise.reject(new Error("not asked"))),
  fetchGpuClockLimit: vi.fn(() => Promise.reject(new Error("not asked"))),
  setGpuClockLimit: vi.fn(),
  fetchNodeHealth: vi.fn(() => Promise.reject(new Error("not asked"))),
  fetchNodeEvents: vi.fn(() => Promise.reject(new Error("not asked"))),
  fetchNodeDoctorHistory: vi.fn(() => Promise.reject(new Error("not asked"))),
  fetchFabric: vi.fn(),
  fetchCache: vi.fn(() => Promise.reject(new Error("not asked"))),
  cleanCache: vi.fn(),
  cleanAllCache: vi.fn(),
  fetchMemory: vi.fn(),
  killGpuProcess: vi.fn(),
  fetchNodeDoctor: vi.fn(),
  treatNode: vi.fn(),
  removeNode: vi.fn(),
  updateNode: vi.fn(),
  updateNodeAgent: vi.fn(),
  probeNodeOutbound: vi.fn(),
  installNodeAgent: vi.fn(),
  fetchNodeHostKey: vi.fn(),
  addNode: vi.fn(),
  discoverNodes: vi.fn(),
  fetchDeployments: vi.fn(() => Promise.resolve([])),
  connectEventStream: vi.fn(() => () => {}),
}));

// The metrics stream is the shared SSE hook; its callback is kept so a test
// can push a frame.
let metricsFrame: (event: string, data: unknown) => void = () => {};
vi.mock("@/hooks/useSSEConnection", () => ({
  useSSEConnection: vi.fn((url: string, cb: (event: string, data: unknown) => void) => {
    if (url === "/sse/metrics") metricsFrame = cb;
    return { state: "connected", reconnect_attempts: 0 };
  }),
}));

import {
  fetchCache,
  fetchFabric,
  fetchMemory,
  fetchNodeDiagnostics,
  fetchNodeDoctor,
  fetchNodeDoctorHistory,
  fetchNodeHealth,
  fetchNodeHelper,
  fetchGpuClockLimit,
  fetchNodes,
  killGpuProcess,
  probeNodeOutbound,
  removeNode,
  updateNode,
  updateNodeAgent,
} from "@/lib/api";

function node(over: Partial<ClusterNode> = {}): ClusterNode {
  return {
    id: "peer",
    name: "spark-02",
    address: "10.0.0.11",
    is_control_plane: false,
    ssh_user: "spark",
    ssh_key_path: "",
    ethernet_interface: "enp1s0",
    infiniband_interfaces: ["ib0", "ib1"],
    state: "healthy",
    last_seen: null,
    machine_id: "",
    ...over,
  };
}

const CONTROL = node({ id: "control", name: "spark-01", is_control_plane: true, address: "10.0.0.10", infiniband_interfaces: [] });
const PEER = node({
  agent: {
    enrolled: true,
    connected: true,
    version: "1.2.3",
    current: false,
    runtime: { name: "podman", version: "4.9.3", rootless: true, cdi_devices: [] },
  },
});

function stats(over: Partial<NodeStats> = {}): NodeStats {
  return {
    id: "peer",
    name: "spark-02",
    address: "10.0.0.11",
    is_control_plane: false,
    reachable: true,
    error: null,
    unavailable: ["disk"],
    gpu: [
      {
        index: 0, gpu: "0", uuid: "g", name: "GB10", memory_total: 1000, memory_used: 250, memory_free: 750,
        memory_supported: true, temperature: 82, utilization: 64, power_draw: 90.4, power_limit: 140,
      },
    ],
    cpu: { total: 121 * 1024, used: 60 * 1024, free: 61 * 1024, available: 61 * 1024, usage_percent: 50 },
    disk: [{ mount: "/", total: 2 * 1024 ** 4, used: 1024 ** 4, free: 1024 ** 4, usage_percent: 50 }],
    processes: [{ gpu_uuid: "g", pid: 42, process_name: "python3", used_memory: 2048, is_tracked: false }],
    ...over,
  } as NodeStats;
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/cluster/:id" element={<NodeDetailPage />} />
        <Route path="/cluster" element={<p>the node list</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("NodeDetailPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL, PEER]);
    vi.mocked(fetchNodeDiagnostics).mockResolvedValue({ findings: [] });
    vi.mocked(fetchMemory).mockResolvedValue({ nodes: [stats()] } as never);
    vi.mocked(fetchFabric).mockResolvedValue({
      transport: true,
      nodes: [
        {
          node_id: "peer", name: "spark-02", is_control_plane: false, reported: true, mode: "direct",
          ports: [{ hca: "rocep1s0f1", netdev: "enp1s0f1np1", is_up: true, cidr: "192.168.177.12/24", mtu: 9000 }],
          ib_hca: "rocep1s0f1", errors: [], warnings: [],
        },
      ],
      plan: { mode: "direct", nodes: [], problems: [], proposed: [] },
    });
    vi.mocked(fetchNodeDoctor).mockResolvedValue({
      node_id: "peer", host: "10.0.0.11", healthy: false, channels: ["agent"],
      findings: [
        { check: "docker-socket", status: "warn", detail: "spark is not in the docker group", channel: "agent", verdict: "fixable-here", remedy: "usermod -aG docker spark" },
      ],
      repairs: [],
    });
  });

  it("names the node, where it is, and the way back", async () => {
    renderAt("/cluster/peer");

    const page = await screen.findByTestId("node-detail-peer");
    expect(within(page).getByRole("heading", { level: 1 })).toHaveTextContent("spark-02");
    // The header holds the address and the role, and the agent's version.
    expect(page).toHaveTextContent("10.0.0.11Worker");
    expect(page).toHaveTextContent("Agent 1.2.3 update available");
    expect(screen.getByRole("link", { name: "Nodes" })).toHaveAttribute("href", "/cluster");
    expect(screen.getByTestId("node-runtime-peer")).toHaveTextContent("podman 4.9.3 · rootless");
    // The stale agent's action is an update, as a labelled button here.
    expect(screen.getByRole("button", { name: "Update" })).toBeInTheDocument();
  });

  it("opens the tab its address names, keeps the figures above it, and goes back to the list", async () => {
    const user = userEvent.setup();
    renderAt("/cluster/peer?tab=hardware");
    expect(await screen.findByRole("tab", { name: "Hardware" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("64%")).toBeInTheDocument();
    // Derived, not guessed: the management link and both fabric links.
    expect(screen.getByTestId("node-detail-peer")).toHaveTextContent("enp1s0, ib0, ib1");
    await user.click(screen.getByRole("tab", { name: "Events" }));
    expect(screen.getByRole("heading", { name: "Events" })).toBeInTheDocument();
    expect(screen.getByText("64%")).toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Overview" }));
    expect(await screen.findByText("No findings.")).toBeInTheDocument();
  });

  it("opens on the overview for a tab it does not know", async () => {
    renderAt("/cluster/peer?tab=nonsense");
    expect(await screen.findByRole("tab", { name: "Overview" })).toHaveAttribute("aria-selected", "true");
  });

  it("shows this node's caches and disks under Storage, and cleans them here", async () => {
    const user = userEvent.setup();
    const entry = { cache_type: "vllm", name: "vLLM Cache", path: "/c/vllm", exists: true, size_bytes: 1024 ** 3, size_human: "1.0 GB", file_count: 3 };
    vi.mocked(fetchCache).mockResolvedValue({
      nodes: [
        { node_id: "peer", name: "spark-02", address: "10.0.0.11", is_control_plane: false, reachable: true, reason: null, total_bytes: 1024 ** 3, dirs: [entry] },
        { node_id: "control", name: "spark-01", address: "10.0.0.10", is_control_plane: true, reachable: true, reason: null, total_bytes: 1024 ** 3, dirs: [{ ...entry, path: "/other/vllm" }] },
      ],
    } as never);
    renderAt("/cluster/peer?tab=storage");
    expect(await screen.findByText("/c/vllm")).toBeInTheDocument();
    expect(screen.queryByText("/other/vllm")).toBeNull();
    expect(screen.getByTestId("disk-peer-/")).toHaveTextContent("1024.0 GB free · 50% used");
    await user.click(screen.getByRole("button", { name: "Clean all on this node" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("lists a throttled GPU as a finding, and drops it on the poll that clears it", async () => {
    let push: (event: string, data: unknown) => void = () => {};
    push = (event, data) => metricsFrame(event, data);
    const throttled = stats();
    throttled.gpu = [{ ...throttled.gpu[0], throttle_reasons: ["sw_power_cap"], throttle_faults: ["power_cap"] }];
    vi.mocked(fetchMemory).mockResolvedValue({ nodes: [throttled] } as never);
    renderAt("/cluster/peer");

    const finding = await screen.findByTestId("node-finding-peer");
    expect(finding).toHaveTextContent("GB10: Held at the power limit.");

    const idle = stats();
    idle.gpu = [{ ...idle.gpu[0], throttle_reasons: ["idle"], throttle_faults: [] }];
    act(() => push("metrics", { nodes: [idle] }));
    await waitFor(() => expect(screen.queryByTestId("node-finding-peer")).toBeNull());
    expect(screen.getByText("No findings.")).toBeInTheDocument();
  });

  it("marks a throttled GPU under Hardware too", async () => {
    const throttled = stats();
    throttled.gpu = [{ ...throttled.gpu[0], throttle_reasons: ["sw_power_cap"], throttle_faults: ["power_cap"] }];
    vi.mocked(fetchMemory).mockResolvedValue({ nodes: [throttled] } as never);
    renderAt("/cluster/peer?tab=hardware");
    expect(await screen.findByTestId("gpu-throttle-chip")).toHaveTextContent("Held at the power limit");
  });

  it("shows what the health sweep found, beside the findings, and offers the doctor", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodeHealth).mockResolvedValue({
      node_id: "peer", checked_at: 1_700_000_000, stale: false, reason: "", swept: true,
      findings: [
        { check: "time-sync", status: "broken", detail: "the clock is not synchronised", channel: "agent", verdict: "fixable-here", remedy: "sudo timedatectl set-ntp true" },
        { check: "disk", status: "ok", detail: "400 GiB free", channel: "agent", verdict: "nothing-to-do", remedy: "" },
      ],
    });
    renderAt("/cluster/peer");
    const sweep = await screen.findByTestId("node-sweep-peer");
    expect(sweep).toHaveTextContent("the clock is not synchronised");
    expect(sweep).not.toHaveTextContent("400 GiB free");
    expect(screen.queryByText("No findings.")).toBeNull();
    expect(screen.queryByTestId("node-sweep-stale-peer")).toBeNull();
    await user.click(within(sweep).getByRole("button", { name: "Open the doctor" }));
    await waitFor(() => expect(fetchNodeDoctor).toHaveBeenCalledWith("peer"));
  });

  it("says the findings may be out of date when the sweep is off, with their age", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue({
      node_id: "peer", checked_at: 1_700_000_000, stale: true, reason: "the health sweep is off", swept: true, off: true,
      findings: [],
    });
    renderAt("/cluster/peer");
    const stale = await screen.findByTestId("node-sweep-stale-peer");
    expect(stale).toHaveTextContent("The health sweep is off, so these findings may be out of date.");
    expect(stale).toHaveTextContent("These are its findings from");
    // And how old they are, since the date alone makes the reader do the sum.
    expect(stale).toHaveTextContent(/Last answer .+ ago\./);
  });

  it("reads the sweep's age exactly, from unix seconds or an ISO time", async () => {
    const twoHoursAgo = Date.now() / 1000 - 7200;
    vi.mocked(fetchNodeHealth).mockResolvedValue({
      node_id: "peer", checked_at: twoHoursAgo, stale: true, reason: "no answer", swept: true, findings: [],
    });
    const first = renderAt("/cluster/peer");
    expect(await screen.findByTestId("node-sweep-stale-peer")).toHaveTextContent("Last answer 2h 0m ago.");
    first.unmount();

    vi.mocked(fetchNodeHealth).mockResolvedValue({
      node_id: "peer", checked_at: new Date(twoHoursAgo * 1000).toISOString(), stale: true, reason: "no answer", swept: true, findings: [],
    });
    renderAt("/cluster/peer");
    const stale = await screen.findByTestId("node-sweep-stale-peer");
    expect(stale).toHaveTextContent("Last answer 2h 0m ago.");
    expect(stale).not.toHaveTextContent("NaN");
  });

  it("offers a Mac its helper, and no fabric or Linux pressure", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL, { ...PEER, platform: "darwin/arm64" }]);
    vi.mocked(fetchNodeHelper).mockResolvedValue({
      units: [{ unit: "ACTIONS", state: "ABSENT", version: "", protocol: 0, features: [], detail: "" }],
      reason: "",
    } as never);
    vi.mocked(fetchMemory).mockResolvedValue({
      nodes: [
        stats({
          id: "peer",
          mac_pressure: { level: "normal", available_percent: 85, wired: 1600, compressed: 600, swap_used: 0 },
        }),
      ],
    } as never);
    renderAt("/cluster/peer?tab=health");
    expect(await screen.findByText(/this Mac gives up the GPU memory limit/)).toBeInTheDocument();
    expect(await screen.findByTestId("mac-pressure-peer")).toHaveTextContent("Normal");
    expect(screen.getByRole("button", { name: "Install" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Fabric ports" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Pressure" })).toBeNull();
  });

  it("keeps the doctor's history behind a disclosure and reads it only when opened", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodeDoctorHistory).mockResolvedValue({
      node_id: "peer", events: [], total: 0, limit: 25, next_before_seq: null, max_per_node: 1000, retention_days: 30,
    });
    renderAt("/cluster/peer?tab=health");
    await screen.findByRole("button", { name: "Show history" });
    expect(screen.queryByTestId("doctor-history")).toBeNull();
    expect(fetchNodeDoctorHistory).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Show history" }));
    expect(await screen.findByTestId("doctor-history")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Hide history" }));
    expect(screen.queryByTestId("doctor-history")).toBeNull();
  });

  it("lists what a check could not say, without counting it as a problem", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue({
      node_id: "peer", checked_at: 1_700_000_000, stale: false, reason: "", swept: true,
      findings: [
        { check: "nvme-health", status: "unknown", detail: "the drive's state could not be read", channel: "agent", verdict: "nothing-to-do", remedy: "" },
      ],
    });
    renderAt("/cluster/peer");
    const sweep = await screen.findByTestId("node-sweep-peer");
    expect(sweep).toHaveTextContent("the drive's state could not be read");
    expect(screen.queryByText("No findings.")).toBeNull();
    // Not a problem: the section carries no count.
    const section = sweep.closest("section") ?? sweep.parentElement!;
    expect(within(section as HTMLElement).queryByText("1")).toBeNull();
  });

  it("says a node the sweep could not ask is stale, with the reason, never fine", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue({
      node_id: "peer", checked_at: 1_700_000_000, stale: true, reason: "no answer within 20s", swept: true,
      findings: [],
    });
    renderAt("/cluster/peer");
    const stale = await screen.findByTestId("node-sweep-stale-peer");
    expect(stale).toHaveTextContent("Could not ask this node at the last sweep: no answer within 20s.");
    expect(screen.queryByText("No findings.")).toBeNull();
  });

  it("says nothing extra for a node the sweep has not reached", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue({
      node_id: "peer", checked_at: null, stale: false, reason: "", swept: false, findings: [],
    });
    renderAt("/cluster/peer");
    await screen.findByTestId("node-detail-peer");
    expect(screen.queryByTestId("node-sweep-peer")).toBeNull();
    expect(await screen.findByText("No findings.")).toBeInTheDocument();
  });

  it("shows the helper's two units on the page", async () => {
    const units = ["RUNNING", "STOPPED"].map((state, i) => ({
      unit: i ? "ACTIONS" : "SERVE", state, version: "1.30.0", binary_sha256: "", protocol_version: 1,
      capabilities: [], unavailable: [], detail: "",
    }));
    vi.mocked(fetchNodeHelper).mockResolvedValue({ units, reason: "" } as never);
    renderAt("/cluster/peer?tab=health");
    const chip = await screen.findByTestId("node-helper-peer");
    expect(within(chip).getByTestId("helper-unit-serve")).toHaveAttribute("data-state", "RUNNING");
    expect(within(chip).getByTestId("helper-unit-actions")).toHaveAttribute("data-state", "STOPPED");
  });

  it("reads the helper again once the doctor has run", async () => {
    const user = userEvent.setup();
    const unit = (name: string, state: string) => ({
      unit: name, state, version: "", binary_sha256: "", protocol_version: 1, capabilities: [], unavailable: [], detail: "",
    });
    vi.mocked(fetchNodeHelper)
      .mockResolvedValueOnce({ units: [unit("SERVE", "ABSENT"), unit("ACTIONS", "ABSENT")], reason: "" } as never)
      .mockResolvedValue({ units: [unit("SERVE", "RUNNING"), unit("ACTIONS", "RUNNING")], reason: "" } as never);
    renderAt("/cluster/peer?tab=health");
    expect(await screen.findByTestId("helper-unit-serve")).toHaveAttribute("data-state", "ABSENT");
    await user.click(screen.getByRole("button", { name: "Run checks" }));
    await waitFor(() => expect(screen.getByTestId("helper-unit-serve")).toHaveAttribute("data-state", "RUNNING"));
  });

  it("shows the fabric under Hardware", async () => {
    renderAt("/cluster/peer?tab=hardware");
    expect(await screen.findByText("192.168.177.12/24")).toBeInTheDocument();
    expect(screen.getByText("enp1s0f1np1")).toBeInTheDocument();
  });

  it("asks the doctor only when checks are run", async () => {
    const user = userEvent.setup();
    renderAt("/cluster/peer?tab=health");
    await screen.findByRole("button", { name: "Run checks" });
    expect(fetchNodeDoctor).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Run checks" }));
    expect(await screen.findByTestId("doctor-findings")).toHaveTextContent("docker-socket");
    expect(fetchNodeDoctor).toHaveBeenCalledWith("peer");

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await waitFor(() => expect(fetchNodeDoctor).toHaveBeenCalledTimes(2));
  });

  it("says why when the fabric could not be read, and does not call unread findings 'none'", async () => {
    vi.mocked(fetchFabric).mockRejectedValue(new Error("fabric gone"));
    vi.mocked(fetchNodeDiagnostics).mockRejectedValue(new Error("no"));
    renderAt("/cluster/peer?tab=hardware");
    expect(await screen.findByText("fabric gone")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", { name: "Overview" }));
    expect(await screen.findByText("Could not read the node findings: no")).toBeInTheDocument();
    expect(screen.queryByText("No findings.")).toBeNull();
  });

  it("offers the clock limit to a GB10 and to no other GPU", async () => {
    vi.mocked(fetchGpuClockLimit).mockResolvedValue({
      supported: true,
      measuring: false,
      reason: "",
      detail: "",
      limit_mhz: 0,
      max_mhz: 3003,
      persisted: false,
      active: false,
      min_mhz: 1400,
      recommended_mhz: 2200,
    });
    const first = renderAt("/cluster/peer?tab=hardware");
    expect(await screen.findByRole("heading", { name: "GPU clock limit" })).toBeInTheDocument();
    first.unmount();
    vi.mocked(fetchMemory).mockResolvedValue({
      nodes: [stats({ gpu: [{ ...stats().gpu[0], name: "NVIDIA GeForce RTX 3060" }] })],
    } as never);
    renderAt("/cluster/peer?tab=hardware");
    await screen.findByText("64%");
    expect(screen.queryByRole("heading", { name: "GPU clock limit" })).toBeNull();
  });

  it("shows the memory, the GPU, the findings and what could not be read first", async () => {
    renderAt("/cluster/peer");
    expect(await screen.findByText("64%")).toBeInTheDocument();
    expect(screen.getByText("82°C")).toHaveClass("text-bad");
    expect(screen.getByText("90 / 140 W")).toBeInTheDocument();
    expect(screen.getByText(/disk/, { selector: "li" })).toBeInTheDocument();
    expect(screen.getByText("No findings.")).toBeInTheDocument();
  });

  it("lists the GPU processes, and kills one only after confirming", async () => {
    const user = userEvent.setup();
    vi.mocked(killGpuProcess).mockResolvedValue({ killed: false, error: "not ours" } as never);
    renderAt("/cluster/peer");

    const row = await screen.findByTestId("gpu-process-peer-42");
    expect(row).toHaveTextContent("python3");
    await user.click(within(row).getByRole("button", { name: /^Kill / }));
    const dialog = screen.getByRole("dialog");
    expect(killGpuProcess).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Kill process" }));
    await waitFor(() => expect(killGpuProcess).toHaveBeenCalledWith(42, "10.0.0.11"));
    expect(await screen.findByText("not ours")).toBeInTheDocument();
  });

  it("says why when the node could not be asked, and leaves out what it could not give", async () => {
    vi.mocked(fetchMemory).mockResolvedValue({
      nodes: [stats({ reachable: false, error: "agent unreachable", gpu: [], disk: [], processes: [], unavailable: [] })],
    } as never);
    renderAt("/cluster/peer");
    expect(await screen.findByTestId("node-live-unreachable-peer")).toHaveTextContent("agent unreachable");
    expect(screen.queryByText("Nothing is holding the GPU.")).toBeNull();
    await userEvent.click(screen.getByRole("tab", { name: "Storage" }));
    expect(screen.queryByText("Disks")).toBeNull();
  });

  it("says nothing was reported for a node the stats do not name", async () => {
    vi.mocked(fetchMemory).mockResolvedValue({ nodes: [] } as never);
    renderAt("/cluster/control");
    await screen.findByTestId("node-detail-control");
    expect(await screen.findByText("Could not be asked")).toBeInTheDocument();
  });

  it("puts a finding about this node on its page, with the remedy behind a tip", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodeDiagnostics).mockResolvedValue({
      findings: [
        { code: "agent_outdated", severity: "warning", summary: "The agent on spark-02 is behind.", remedy: "Update it.", node_ids: ["peer"] },
        { code: "dup", severity: "warning", summary: "Two nodes share an id.", remedy: "Re-image one.", node_ids: ["peer", "control"] },
      ],
    });
    renderAt("/cluster/peer");
    const finding = await screen.findByTestId("node-finding-peer");
    expect(finding).toHaveTextContent("The agent on spark-02 is behind.");
    // A finding about the fleet stays on the list.
    expect(finding).not.toHaveTextContent("Two nodes share an id.");
    await user.click(within(finding).getByRole("button", { name: "How to fix" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent("Update it.");
  });

  it("goes back to the list once the node is forgotten", async () => {
    const user = userEvent.setup();
    vi.mocked(removeNode).mockResolvedValue(undefined as never);
    renderAt("/cluster/peer");
    await screen.findByTestId("node-detail-peer");
    await user.click(screen.getByRole("button", { name: "Forget" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Forget" }));
    expect(await screen.findByText("the node list")).toBeInTheDocument();
    expect(removeNode).toHaveBeenCalledWith("peer");
  });

  it("updates the agent from the header", async () => {
    const user = userEvent.setup();
    vi.mocked(updateNodeAgent).mockResolvedValue({ updated: false, needs_reinstall: false, detail: "agent refused" } as never);
    renderAt("/cluster/peer");
    await screen.findByTestId("node-detail-peer");
    await user.click(screen.getByRole("button", { name: "Update" }));
    expect(await screen.findByText("spark-02: agent refused")).toBeInTheDocument();
  });

  it("says a node was never checked, and what it found once it is", async () => {
    const user = userEvent.setup();
    vi.mocked(probeNodeOutbound).mockResolvedValue({
      huggingface: "unreachable",
      registries: [{ host: "ghcr.io", state: "reachable" }],
      checked_unix: 1_700_000_000,
    });
    renderAt("/cluster/peer?tab=health");
    const line = await screen.findByTestId("node-reach-peer");
    expect(line).toHaveTextContent("Not checked yet.");
    await user.click(screen.getByRole("button", { name: "Check now" }));
    expect(probeNodeOutbound).toHaveBeenCalledWith("peer");
    await waitFor(() => expect(line).toHaveTextContent("Hugging Face: unreachable"));
    expect(line).toHaveTextContent("ghcr.io: reachable");
  });

  describe("a reading made here", () => {
    const FOUND = {
      huggingface: "reachable" as const,
      registries: [{ host: "ghcr.io", state: "reachable" as const }],
      checked_unix: 1_700_000_000,
    };
    const NEVER = { huggingface: "unknown" as const, registries: [], checked_unix: 0 };

    afterEach(() => vi.useRealTimers());

    // Check now, then have the node re-read (Update reloads after the agent
    // restarts, 4s on), returning `refetched` as the node's own reading.
    async function checkThenRefetch(refetched: object) {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      vi.mocked(probeNodeOutbound).mockResolvedValue(FOUND);
      vi.mocked(updateNodeAgent).mockResolvedValue({ updated: true, needs_reinstall: false, detail: "" } as never);
      renderAt("/cluster/peer?tab=health");
      const line = await screen.findByTestId("node-reach-peer");
      await user.click(screen.getByRole("button", { name: "Check now" }));
      await waitFor(() => expect(line).toHaveTextContent("Hugging Face: reachable"));
      vi.mocked(fetchNodes).mockClear();
      vi.mocked(fetchNodes).mockResolvedValue([CONTROL, { ...PEER, outbound: refetched as never }]);
      const again = async () => {
        await user.click(screen.getByRole("button", { name: "Update" }));
        await vi.advanceTimersByTimeAsync(4100);
      };
      await again();
      await waitFor(() => expect(fetchNodes).toHaveBeenCalledTimes(1));
      return { line, again };
    }

    it("still shows when the node refetches with no reading of its own", async () => {
      const { line } = await checkThenRefetch(NEVER);
      expect(line).toHaveTextContent("Hugging Face: reachable");
    });

    it("gives way to a reading the node reports that is older than it", async () => {
      const { line } = await checkThenRefetch({
        huggingface: "unreachable",
        registries: [],
        checked_unix: 1_600_000_000,
      });
      await waitFor(() => expect(line).toHaveTextContent("Hugging Face: unreachable"));
    });

    it("is dropped once it is past the twenty minute window", async () => {
      const { line, again } = await checkThenRefetch(NEVER);
      expect(line).toHaveTextContent("Hugging Face: reachable");
      await vi.advanceTimersByTimeAsync(21 * 60 * 1000);
      await again();
      await waitFor(() => expect(line).toHaveTextContent("Not checked yet."));
    });
  });

  it("lists each Hub endpoint, with why a reachable one is not trusted", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([
      CONTROL,
      {
        ...PEER,
        outbound: {
          huggingface: "reachable",
          hubs: [
            { host: "https://huggingface.co", state: "reachable" },
            { host: "https://hf.corp", state: "reachable", detail: "certificate not trusted" },
          ],
          registries: [],
          checked_unix: 1_700_000_000,
        },
      },
    ]);
    renderAt("/cluster/peer?tab=health");
    const line = await screen.findByTestId("node-reach-peer");
    expect(line).toHaveTextContent("https://huggingface.co: reachable");
    expect(line).toHaveTextContent("https://hf.corp: reachable (certificate not trusted)");
  });

  it("says not checked only when there is no reading, not for a reading of unknowns", async () => {
    vi.mocked(fetchNodes).mockResolvedValue([
      CONTROL,
      { ...PEER, outbound: { huggingface: "unknown", hubs: [{ host: "", state: "unknown" }], registries: [], checked_unix: 1_700_000_000 } },
    ]);
    renderAt("/cluster/peer?tab=health");
    const line = await screen.findByTestId("node-reach-peer");
    expect(line).not.toHaveTextContent("Not checked yet.");
    expect(line).toHaveTextContent("Hugging Face: unknown");
  });

  it("shows the newer reading, and says when a proxy carried it", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodes).mockResolvedValue([
      CONTROL,
      { ...PEER, outbound: { huggingface: "reachable", registries: [], checked_unix: 2_000_000_000, via_proxy: true } },
    ]);
    // A manual check older than the agent's own periodic one does not win.
    vi.mocked(probeNodeOutbound).mockResolvedValue({ huggingface: "unreachable", registries: [], checked_unix: 1_000_000_000 });
    renderAt("/cluster/peer?tab=health");
    const line = await screen.findByTestId("node-reach-peer");
    expect(line).toHaveTextContent("via proxy");
    await user.click(screen.getByRole("button", { name: "Check now" }));
    await waitFor(() => expect(probeNodeOutbound).toHaveBeenCalled());
    expect(line).toHaveTextContent("Hugging Face: reachable");
  });

  it("shows what the agent last reported and why a check failed", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodes).mockResolvedValue([
      CONTROL,
      { ...PEER, outbound: { huggingface: "reachable", registries: [], checked_unix: 1_700_000_000 } },
    ]);
    vi.mocked(probeNodeOutbound).mockRejectedValue(new Error("agent too old"));
    renderAt("/cluster/peer?tab=health");
    const line = await screen.findByTestId("node-reach-peer");
    expect(line).toHaveTextContent("Hugging Face: reachable");
    await user.click(screen.getByRole("button", { name: "Check now" }));
    expect(await screen.findByText("Could not check: agent too old")).toBeInTheDocument();
  });

  it("says so, with the way back, for a node it does not know", async () => {
    renderAt("/cluster/nope");
    expect(await screen.findByText("No node with id nope.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to nodes" })).toHaveAttribute("href", "/cluster");
  });

  it("offers no forget and no install on the control plane", async () => {
    vi.mocked(fetchMemory).mockResolvedValue({ nodes: [] } as never);
    renderAt("/cluster/control");
    await screen.findByTestId("node-detail-control");
    expect(screen.queryByRole("button", { name: "Forget" })).toBeNull();
    expect(screen.getByRole("button", { name: "Edit node" })).toBeInTheDocument();
    expect(screen.getByTestId("node-detail-control")).toHaveTextContent("Control plane");
  });

  describe("scheduling", () => {
    it("shows the role and a switch that is on for a schedulable node", async () => {
      renderAt("/cluster/peer");
      await screen.findByTestId("node-detail-peer");
      expect(screen.getByTestId("node-role-peer")).toHaveTextContent("Worker");
      const toggle = screen.getByRole("switch", { name: "Schedulable" });
      expect(toggle).toHaveAttribute("aria-checked", "true");
    });

    it("reads control-only when the control node is switched off", async () => {
      vi.mocked(fetchNodes).mockResolvedValue([{ ...CONTROL, schedulable: false }, PEER]);
      renderAt("/cluster/control");
      await screen.findByTestId("node-detail-control");
      expect(screen.getByTestId("node-role-control")).toHaveTextContent("Control plane only");
      expect(screen.getByRole("switch", { name: "Schedulable" })).toHaveAttribute("aria-checked", "false");
    });

    it("patches schedulable and refetches", async () => {
      vi.mocked(updateNode).mockResolvedValue({ ...PEER, schedulable: false });
      renderAt("/cluster/peer");
      await screen.findByTestId("node-detail-peer");
      const calls = vi.mocked(fetchNodes).mock.calls.length;
      await userEvent.click(screen.getByRole("switch", { name: "Schedulable" }));
      await waitFor(() => expect(updateNode).toHaveBeenCalledWith("peer", { schedulable: false }));
      await waitFor(() => expect(vi.mocked(fetchNodes).mock.calls.length).toBeGreaterThan(calls));
    });

    it("shows the server's reason when it refuses", async () => {
      vi.mocked(updateNode).mockRejectedValue(new Error("this is the only schedulable node"));
      renderAt("/cluster/peer");
      await screen.findByTestId("node-detail-peer");
      await userEvent.click(screen.getByRole("switch", { name: "Schedulable" }));
      expect(await screen.findByText(/only schedulable node/)).toBeInTheDocument();
    });

    it("reads a non-schedulable peer as such, and a bare error as text", async () => {
      vi.mocked(fetchNodes).mockResolvedValue([CONTROL, { ...PEER, schedulable: false }]);
      vi.mocked(updateNode).mockRejectedValue("boom");
      renderAt("/cluster/peer");
      await screen.findByTestId("node-detail-peer");
      expect(screen.getByTestId("node-role-peer")).toHaveTextContent("Not schedulable");
      await userEvent.click(screen.getByRole("switch", { name: "Schedulable" }));
      expect(await screen.findByText(/boom/)).toBeInTheDocument();
    });
  });
});
