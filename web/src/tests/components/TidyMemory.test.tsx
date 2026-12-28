import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import TidyMemory, { canTidy, runsOnNode, TIDY_COMMAND } from "@/components/TidyMemory";
import PreflightPanel from "@/components/PreflightPanel";
import type { ClusterNode, Deployment, MemoryTidy, PreflightReport } from "@/lib/types";

vi.mock("@/lib/api", () => ({ fetchDeployments: vi.fn(), tidyNodeMemory: vi.fn() }));
import { fetchDeployments, tidyNodeMemory } from "@/lib/api";

const NODE = { id: "n2", name: "spark-02", address: "10.0.0.2", is_control_plane: false, platform: "linux/arm64" } as ClusterNode;
const reading = (unbroken: number) => ({ free_bytes: 20e9, unbroken_bytes: unbroken, unbroken_percent: 1, largest_block_bytes: 2e6 });
const answer = (over: Partial<MemoryTidy> = {}): MemoryTidy => ({
  node_id: "n2", node: "spark-02", status: "tidied", did: "", via: "helper", detail: "", seconds: 2.1,
  before: reading(1e6), after: reading(8e9), runs: [], ...over,
});
const run = (name: string, nodes: string[] | null, status = "running") => ({ name, nodes, status, phase: status }) as unknown as Deployment;

describe("TidyMemory", () => {
  beforeEach(() => vi.resetAllMocks());

  it("offers nothing on a Mac", () => {
    expect(canTidy({ platform: "darwin/arm64" })).toBe(false);
    const { container } = render(<TidyMemory node={{ ...NODE, platform: "darwin/arm64" }} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("names the runs on a node, and the control node carries a run that names none", () => {
    const all = [run("a", ["10.0.0.2"]), run("b", ["10.0.0.3"]), run("c", null), run("d", ["10.0.0.2"], "stopped")];
    expect(runsOnNode(all, NODE)).toEqual(["a"]);
    expect(runsOnNode(all, { address: "", is_control_plane: true })).toEqual(["c"]);
  });

  it("tidies at once when nothing runs there, and says what changed", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(tidyNodeMemory).mockResolvedValue(answer());
    const done = vi.fn();
    render(<TidyMemory node={NODE} onTidied={done} />);
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    expect(await screen.findByTestId("tidy-memory-done")).toHaveTextContent("2.1 s");
    expect(tidyNodeMemory).toHaveBeenCalledWith("n2");
    expect(done).toHaveBeenCalled();
    expect(screen.queryByTestId("tidy-memory-confirm")).toBeNull();
  });

  it("asks first when a run is on the node, and does nothing on cancel", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([run("qwen", ["10.0.0.2"])]);
    render(<TidyMemory node={NODE} />);
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    expect(await screen.findByTestId("tidy-memory-confirm")).toHaveTextContent("qwen");
    await userEvent.click(screen.getByText("Cancel"));
    expect(tidyNodeMemory).not.toHaveBeenCalled();
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    vi.mocked(tidyNodeMemory).mockResolvedValue(answer());
    await userEvent.click(await screen.findByTestId("tidy-memory-go"));
    await waitFor(() => expect(tidyNodeMemory).toHaveBeenCalledTimes(1));
  });

  it("asks in general words when the runs could not be read", async () => {
    vi.mocked(fetchDeployments).mockRejectedValue(new Error("down"));
    render(<TidyMemory node={NODE} />);
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    expect(await screen.findByTestId("tidy-memory-confirm")).toHaveTextContent("could not be read");
  });

  it("keeps not confirmed apart from failed, and shows the command only with neither path", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(tidyNodeMemory).mockResolvedValue(answer({ status: "not_confirmed", via: "unknown", detail: "the helper did not answer" }));
    render(<TidyMemory node={NODE} />);
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    expect(await screen.findByTestId("tidy-memory-unconfirmed")).toHaveTextContent("Not confirmed");
    expect(screen.queryByTestId("tidy-memory-command")).toBeNull();

    vi.mocked(tidyNodeMemory).mockResolvedValue(answer({ status: "failed", via: "sudo", detail: "no" }));
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    expect(await screen.findByTestId("tidy-memory-failed")).toHaveTextContent("Not tidied");
    expect(screen.queryByTestId("tidy-memory-command")).toBeNull();

    vi.mocked(tidyNodeMemory).mockResolvedValue(answer({ status: "failed", via: "none", detail: "no helper, no rule" }));
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    expect(await screen.findByTestId("tidy-memory-command")).toHaveTextContent(TIDY_COMMAND);
  });

  it("shows a refused request (a tidy already running) as an error", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(tidyNodeMemory).mockRejectedValue(new Error("a tidy is already running"));
    render(<TidyMemory node={NODE} />);
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    expect(await screen.findByTestId("tidy-memory-error")).toHaveTextContent("already running");
  });

  it("sits beside the pre-flight's memory-shape warning, which is asked again after a tidy", async () => {
    vi.mocked(fetchDeployments).mockResolvedValue([]);
    vi.mocked(tidyNodeMemory).mockResolvedValue(answer());
    const report = {
      verdict: "ready", counts: { pass: 0, warn: 1, fail: 0 }, nodes: [{ label: "spark-02" }], delay_bytes: 0, costs_time: false, estimated_seconds: null,
      blocking: [], delaying: [],
      checks: [],
      advisories: [{ id: "memory_shape", title: "Memory shape", node: "spark-02", node_id: "n2", status: "warn", observed: "x", remedy: "Tidy it", delay_bytes: 0, costs_time: false, detail: { no_unbroken_block: true } }],
    } as unknown as PreflightReport;
    const again = vi.fn();
    render(<PreflightPanel report={report} nodes={[NODE]} onTidied={again} />);
    await userEvent.click(screen.getByTestId("tidy-memory-button"));
    await waitFor(() => expect(again).toHaveBeenCalled());
  });
});
