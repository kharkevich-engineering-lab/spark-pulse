/** Overview: the fleet on one screen.
 *
 * What is worth pinning: a node card per node with its memory cut by run (and
 * a node that cannot be asked keeping its card, saying why), the live runs
 * linking to their row on Runs, a fleet problem said once, and the activity
 * column seeded from stored timelines so a page opened late is not empty.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import OverviewPage from "@/pages/OverviewPage";
import NodeCard, { nodeCondition, nodeUpgrade } from "@/components/overview/NodeCard";
import type { ClusterNode, Deployment, MemoryResponse, NodeStats } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  fetchDeployments: vi.fn(),
  fetchDeploymentEvents: vi.fn(),
  fetchMemory: vi.fn(),
  fetchUsageHistory: vi.fn(() => Promise.reject(new Error("not asked"))),
  fetchNodes: vi.fn(),
  fetchNodeDiagnostics: vi.fn(),
  fetchControlPlaneHealth: vi.fn(),
  fetchRecipes: vi.fn(() => Promise.resolve([])),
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
  fetchControlPlaneHealth,
  fetchDeploymentEvents,
  fetchDeployments,
  fetchMemory,
  fetchNodeDiagnostics,
  fetchNodes,
} from "@/lib/api";

const GB = 1024;

function stats(over: Partial<NodeStats> = {}): NodeStats {
  return {
    id: "n1",
    name: "spark-01",
    address: "10.0.0.1",
    is_control_plane: true,
    reachable: true,
    error: null,
    unavailable: [],
    gpu: [
      {
        index: 0,
        gpu: "0",
        uuid: "g",
        name: "GB10",
        memory_total: 0,
        memory_used: 0,
        memory_free: 0,
        memory_supported: false,
        temperature: 58,
        utilization: 71,
        power_draw: 112.4,
        power_limit: 140,
      },
    ],
    cpu: { total: 121 * GB, used: 95 * GB, free: 26 * GB, available: 26 * GB, usage_percent: 78 },
    disk: [],
    processes: [{ gpu_uuid: "g", pid: 9, process_name: "vllm", used_memory: 83 * GB, deployment: "r1" }],
    ...over,
  };
}

function run(over: Partial<Deployment> = {}): Deployment {
  return {
    id: "r1",
    recipe_id: "bundled/qwen",
    name: "qwen3.8-27b",
    params: {},
    nodes: ["10.0.0.1"],
    status: "running",
    phase: "running",
    pid: null,
    port: 9000,
    created_at: "2026-11-22T10:00:00Z",
    started_at: "2026-11-22T10:00:00Z",
    stopped_at: null,
    error_message: null,
    engine: "vllm",
    ...over,
  };
}

const NODE = { id: "n1", name: "spark-01", state: "healthy", agent: { enrolled: true, connected: true, current: true } } as unknown as ClusterNode;

function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname + location.search}</p>;
}

function show() {
  return render(
    <MemoryRouter>
      <OverviewPage />
      <Where />
    </MemoryRouter>,
  );
}

let pushMetrics: ((event: string, data: unknown) => void) | null = null;

beforeEach(() => {
  vi.clearAllMocks();
  pushMetrics = null;
  vi.mocked(fetchMemory).mockResolvedValue({ nodes: [stats(), stats({ id: "n2", name: "spark-02", is_control_plane: false, processes: [] })] });
  pushMetrics = (event, data) => metricsFrame(event, data);
  vi.mocked(fetchDeployments).mockResolvedValue([run(), run({ id: "old", name: "old run", status: "stopped", phase: "stopped", created_at: "2026-11-01T00:00:00Z" })]);
  vi.mocked(fetchNodes).mockResolvedValue([NODE]);
  vi.mocked(fetchControlPlaneHealth).mockResolvedValue({ status: "ok", role: "leader", problems: [] });
  vi.mocked(fetchNodeDiagnostics).mockResolvedValue({
    findings: [
      { code: "dup", severity: "warning", summary: "2 nodes report the same machine-id", remedy: "", node_ids: ["n1", "n2"] },
      { code: "mdns", severity: "info", summary: "mDNS is off", remedy: "", node_ids: [] },
    ],
  });
  vi.mocked(fetchDeploymentEvents).mockImplementation((id) =>
    Promise.resolve({
      resource: id,
      total: 1,
      limit: 8,
      events:
        id === "r1"
          ? [
              { event_id: "e1", type: "deployment_ready", message: "ready in 94s", resource: "r1", timestamp: "2026-11-22T10:02:00Z" },
              { event_id: "e2", type: "deployment_log", message: "a log line", resource: "r1", timestamp: "2026-11-22T10:03:00Z" },
              { event_id: "e3", type: "deployment_error", message: "boom", resource: "r1", severity: "error", timestamp: "2026-11-22T10:01:00Z" },
            ]
          : [],
    }),
  );
});

describe("OverviewPage", () => {
  it("draws a card per node with its memory cut by run", async () => {
    show();
    const card = await screen.findByTestId("node-card-n1");
    expect(within(card).getByText("spark-01")).toBeInTheDocument();
    expect(within(card).getByText("Control plane")).toBeInTheDocument();
    expect(within(card).getByRole("img")).toHaveAttribute("aria-label", "Unified memory: 26.0 GB free of 121.0 GB");
    expect(within(card).getByText("qwen3.8-27b")).toBeInTheDocument();
    expect(within(card).getByText("71%")).toBeInTheDocument();
    expect(within(card).getByText("58°")).toBeInTheDocument();
    expect(within(card).getByText("112 W")).toBeInTheDocument();
    expect(screen.getByText("2 nodes · 1 run serving")).toBeInTheDocument();
  });

  it("follows the metrics stream once it speaks", async () => {
    show();
    await screen.findByTestId("node-card-n1");
    const next: MemoryResponse = { nodes: [stats({ name: "renamed" })] };
    act(() => {
      pushMetrics?.("metrics", next);
      pushMetrics?.("other", {});
    });
    expect(screen.getByText("renamed")).toBeInTheDocument();
    expect(screen.queryByTestId("node-card-n2")).toBeNull();
  });

  it("lists the live runs, linking each to its own page", async () => {
    show();
    const table = await screen.findByTestId("overview-runs");
    expect(within(table).getByText("qwen3.8-27b")).toBeInTheDocument();
    expect(within(table).queryByText("old run")).toBeNull();
    expect(within(table).getByText(":9000")).toBeInTheDocument();
    fireEvent.click(within(table).getByText("qwen3.8-27b"));
    expect(screen.getByTestId("where")).toHaveTextContent("/jobs/r1");
  });

  it("puts the runs that just ended under the live ones", async () => {
    show();
    const recent = await screen.findByTestId("overview-recent");
    expect(within(recent).getByText("old run")).toBeInTheDocument();
    expect(within(recent).queryByText("qwen3.8-27b")).toBeNull();
  });

  it("says a fleet warning once, and leaves the informational ones to Fleet", async () => {
    show();
    const findings = await screen.findByTestId("fleet-findings");
    expect(findings).toHaveTextContent("2 nodes report the same machine-id");
    expect(findings).not.toHaveTextContent("mDNS");
  });

  it("seeds the activity from stored timelines, without log lines", async () => {
    show();
    const activity = await screen.findByTestId("overview-activity");
    expect(await within(activity).findByText("ready in 94s")).toBeInTheDocument();
    expect(within(activity).getByText("boom").closest("[title]")).toHaveClass("text-bad");
    expect(within(activity).queryByText("a log line")).toBeNull();
  });

  it("says so when the control plane's health cannot be read: silence would read as healthy", async () => {
    vi.mocked(fetchControlPlaneHealth).mockRejectedValue(new Error("boom"));
    show();
    expect(await screen.findByText(/Could not read the control plane's health: boom/)).toBeInTheDocument();
    expect(screen.queryByTestId("control-plane-problem")).not.toBeInTheDocument();
  });

  it("says nothing about the control plane while it is healthy", async () => {
    vi.mocked(fetchControlPlaneHealth).mockResolvedValue({ status: "ok", role: "leader", problems: [] });
    show();
    await screen.findByText("spark-01");
    expect(screen.queryByTestId("control-plane-problem")).toBeNull();
  });

  it("says in one line what is wrong with the control plane, and how many more", async () => {
    vi.mocked(fetchControlPlaneHealth).mockResolvedValue({
      status: "degraded",
      role: "leader",
      problems: [
        { kind: "loop", name: "reconciler", why: "late" },
        { kind: "agent", name: "control-node-agent", why: "dying" },
        { kind: "database", name: "database", why: "x" },
      ],
    });
    show();
    const line = await screen.findByTestId("control-plane-problem");
    expect(line).toHaveTextContent(
      "Spark Pulse itself is not working properly: the reconciler task has stopped running, and 2 more",
    );
  });

  it("names a single failing loop, a down agent and a database that does not answer", async () => {
    for (const [problem, text] of [
      [{ kind: "loop", name: "footprints", why: "failing" }, "the footprints task keeps failing"],
      [{ kind: "agent", name: "a", why: "down" }, "the agent on this machine is not running"],
      [{ kind: "agent", name: "a", why: "unreachable" }, "running but not connected"],
      [{ kind: "database", name: "d", why: "x" }, "the database does not answer"],
    ] as const) {
      vi.mocked(fetchControlPlaneHealth).mockResolvedValue({ status: "degraded", role: "leader", problems: [problem] });
      const { unmount } = show();
      expect(await screen.findByTestId("control-plane-problem")).toHaveTextContent(text);
      unmount();
    }
  });

  it("offers a way to deploy when nothing is running", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(fetchNodeDiagnostics).mockResolvedValue({ findings: [] });
    show();
    expect(await screen.findByText("Nothing is running.")).toBeInTheDocument();
    expect(screen.getByText("Nothing has happened yet.")).toBeInTheDocument();
    expect(screen.queryByTestId("fleet-findings")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Browse recipes" }));
    expect(screen.getByTestId("where")).toHaveTextContent("/recipes");
  });

  it("says why when the runs or the stats cannot be read", async () => {
    vi.mocked(fetchDeployments).mockRejectedValue(new Error("runs unavailable"));
    vi.mocked(fetchMemory).mockRejectedValue(new Error("stats unavailable"));
    vi.mocked(fetchDeploymentEvents).mockRejectedValue(new Error("no"));
    show();
    expect(await screen.findByText("runs unavailable")).toBeInTheDocument();
    expect(await screen.findByText("stats unavailable")).toBeInTheDocument();
  });

  it("says when the registry, the findings or the stored activity could not be read, instead of showing none", async () => {
    vi.mocked(fetchNodes).mockRejectedValue(new Error("registry down"));
    vi.mocked(fetchNodeDiagnostics).mockRejectedValue(new Error("diagnostics down"));
    vi.mocked(fetchDeploymentEvents).mockRejectedValue(new Error("events down"));
    show();
    expect(await screen.findByText("Could not read the node list: registry down")).toBeInTheDocument();
    expect(await screen.findByText("Could not read the node findings: diagnostics down")).toBeInTheDocument();
    expect(await screen.findByText("Could not read the run's events: events down")).toBeInTheDocument();
  });

  it("keeps a run's earlier events when a later read of them fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(fetchDeployments).mockResolvedValueOnce([run()]);
      show();
      const activity = await screen.findByTestId("overview-activity");
      expect(await within(activity).findByText("ready in 94s")).toBeInTheDocument();

      // The runs are read again on a timer; a second run appears, and the read
      // of the first run's events fails this time.
      vi.mocked(fetchDeployments).mockResolvedValue([run(), run({ id: "r2", name: "second", created_at: "2026-11-22T11:00:00Z" })]);
      vi.mocked(fetchDeploymentEvents).mockImplementation((id) =>
        id === "r1" ? Promise.reject(new Error("events down")) : Promise.resolve({ resource: id, total: 0, limit: 8, events: [] }),
      );
      await act(async () => void (await vi.advanceTimersByTimeAsync(10500)));

      expect(await screen.findByText("Could not read the run's events: events down")).toBeInTheDocument();
      expect(within(screen.getByTestId("overview-activity")).getByText("ready in 94s")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not keep what a read the page had moved on from brought back", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let answerOld!: (v: unknown) => void;
      let failNew!: (e: Error) => void;
      vi.mocked(fetchDeployments).mockResolvedValueOnce([run()]);
      vi.mocked(fetchDeploymentEvents).mockImplementationOnce(() => new Promise((r) => (answerOld = r)) as never);
      show();
      await screen.findByTestId("overview-runs");
      await act(async () => {});

      // A second run appears: the effect runs again, and its read of r1 is pending too.
      vi.mocked(fetchDeployments).mockResolvedValue([run(), run({ id: "r2", name: "second", created_at: "2026-11-22T11:00:00Z" })]);
      vi.mocked(fetchDeploymentEvents).mockImplementation((id) =>
        id === "r1"
          ? (new Promise((_, reject) => (failNew = reject)) as never)
          : (Promise.resolve({ resource: id, total: 0, limit: 8, events: [] }) as never),
      );
      await act(async () => void (await vi.advanceTimersByTimeAsync(10500)));

      // The first read lands late, after its effect was cancelled; then the new one fails.
      await act(async () =>
        answerOld({
          resource: "r1",
          total: 1,
          limit: 8,
          events: [{ event_id: "old", type: "deployment_ready", message: "from a cancelled read", resource: "r1", timestamp: "2026-11-22T10:02:00Z" }],
        }),
      );
      await act(async () => failNew(new Error("events down")));

      expect(await screen.findByText("Could not read the run's events: events down")).toBeInTheDocument();
      expect(screen.queryByText("from a cancelled read")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows no uptime for a run that is not yet serving", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([
      run({ status: "pulling", phase: "pulling", port: null, started_at: null }),
    ]);
    show();
    const table = await screen.findByTestId("overview-runs");
    expect(within(table).getAllByText("—").length).toBeGreaterThanOrEqual(2);
  });
});

describe("NodeCard", () => {
  it("keeps the card for a node that did not answer, and says why", () => {
    render(
      <MemoryRouter>
        <NodeCard stats={stats({ reachable: false, error: "agent unreachable", gpu: [] })} layout={null} />
      </MemoryRouter>,
    );
    expect(screen.getAllByText("agent unreachable").length).toBeGreaterThan(0);
    expect(screen.getAllByText("—")).toHaveLength(3);
  });

  it("falls back to a generic line when an answering node reports no memory", () => {
    render(
      <MemoryRouter>
        <NodeCard stats={stats({ is_control_plane: false })} layout={null} />
      </MemoryRouter>,
    );
    expect(screen.getByText("Memory not reported")).toBeInTheDocument();
  });

  it("shows an open memory warning on the card, and only a current one", () => {
    const guard = (over: object) => ({
      mode: "warn" as const,
      state: "warning" as const,
      reason: null,
      locked: true,
      age_seconds: 3,
      last_known: false,
      ...over,
    });
    const draw = (memory_guard: object | null) =>
      render(
        <MemoryRouter>
          <NodeCard stats={stats({ memory_guard } as never)} layout={null} />
        </MemoryRouter>,
      );
    const first = draw(guard({}));
    expect(screen.getByTestId("node-memory-warning")).toHaveTextContent("Memory is running out");
    first.unmount();
    // A node that cannot be asked shows no warning it cannot vouch for.
    const second = draw(guard({ last_known: true }));
    expect(screen.queryByTestId("node-memory-warning")).toBeNull();
    second.unmount();
    draw(guard({ state: "watching" }));
    expect(screen.queryByTestId("node-memory-warning")).toBeNull();
  });

  it("keeps the warning, the CPU figure and the three GPU figures on one card", () => {
    render(
      <MemoryRouter>
        <NodeCard
          stats={stats({
            cpu_percent: 41.6,
            cpu_busiest_core_percent: 88,
            memory_guard: { mode: "warn", state: "warning", reason: null, locked: true, age_seconds: 3, last_known: false },
          } as never)}
          layout={null}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("node-memory-warning")).toBeInTheDocument();
    expect(screen.getByText("42%")).toBeInTheDocument();
    // Four figures, two a row on a phone: the warning is its own line above.
    const grid = screen.getByText("42%").closest(".grid");
    expect(grid?.className).toContain("grid-cols-2");
  });

  it("reads the condition from reachability, the agent and the registry", () => {
    expect(nodeCondition(stats({ reachable: false }))).toBe("bad");
    expect(nodeCondition(stats())).toBe("ok");
    expect(nodeCondition(stats(), { ...NODE, state: "dead" })).toBe("bad");
    expect(nodeCondition(stats(), { ...NODE, state: "weird" as never })).toBe("unknown");
    expect(
      nodeCondition(stats(), { ...NODE, agent: { enrolled: true, connected: true, current: false } }),
    ).toBe("warn");
  });

  it("tells an agent on its way from one nobody is moving, and a helper that follows", () => {
    const agent = { enrolled: true, connected: true, current: false };
    // Behind and being moved: said as updating, not as outdated.
    expect(nodeUpgrade({ ...NODE, agent: { ...agent, updating: true } })).toBe("agent");
    // Restarting onto the pushed build: off the wire, and still updating.
    expect(nodeUpgrade({ ...NODE, agent: { enrolled: true, connected: false, current: null, updating: true } })).toBe("agent");
    expect(nodeUpgrade({ ...NODE, agent })).toBe("outdated");
    const current = { enrolled: true, connected: true, current: true };
    expect(nodeUpgrade({ ...NODE, agent: current, helper_update: "pending", helper_updating: true })).toBe("helper");
    // Behind with automatic updates off: nobody is moving it.
    expect(nodeUpgrade({ ...NODE, agent: current, helper_update: "pending", helper_updating: false })).toBeNull();
    expect(nodeUpgrade({ ...NODE, agent: current, helper_update: "current" })).toBeNull();
    expect(nodeUpgrade({ ...NODE, agent: current, helper_update: "unavailable: unsigned release" })).toBeNull();
    expect(nodeUpgrade(undefined)).toBeNull();
    expect(nodeCondition(stats(), { ...NODE, agent: current, helper_update: "pending", helper_updating: true })).toBe("warn");
    // Not answering because its agent restarts, and not answering at all.
    const restarting = { enrolled: true, connected: false, current: null };
    expect(nodeCondition(stats({ reachable: false }), { ...NODE, agent: { ...restarting, updating: true } })).toBe("warn");
    expect(nodeCondition(stats({ reachable: false }), { ...NODE, agent: { ...restarting, updating: false } })).toBe("bad");
  });

  it.each([
    [{ enrolled: true, connected: true, current: false, updating: true }, undefined, "Updating agent"],
    [{ enrolled: true, connected: true, current: true }, true, "Updating helper"],
  ])("says on the card what is being updated", (agent, helper_updating, label) => {
    render(
      <MemoryRouter>
        <NodeCard stats={stats()} node={{ ...NODE, agent, helper_updating }} layout={null} />
      </MemoryRouter>,
    );
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByText("Agent outdated")).not.toBeInTheDocument();
  });

  it("names an outdated agent on the card", () => {
    render(
      <MemoryRouter>
        <NodeCard
          stats={stats()}
          node={{ ...NODE, agent: { enrolled: true, connected: true, current: false } }}
          layout={{
            totalMb: 100,
            usedMb: 30,
            freeMb: 70,
            segments: [
              { kind: "system", id: "", label: "", mb: 10, color: "x" },
              { kind: "other", id: "", label: "", mb: 20, color: "y" },
            ],
          }}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText("Agent outdated")).toBeInTheDocument();
    expect(screen.getByTitle(/System and other processes/)).toBeInTheDocument();
    expect(screen.getByTitle(/not started by Spark Pulse/)).toBeInTheDocument();
  });
});
