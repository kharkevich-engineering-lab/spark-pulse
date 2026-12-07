/** The node page's Events list: what the host reported, stored, newest first. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import NodeEvents, { eventDetail, whenOf } from "@/components/nodes/NodeEvents";
import type { NodeEvent, NodeEventsWindow } from "@/lib/types";

vi.mock("@/lib/api", () => ({ fetchNodeEvents: vi.fn() }));
import { fetchNodeEvents } from "@/lib/api";

const NOW = 1_800_000_000_000;

function event(id: number, over: Partial<NodeEvent> = {}): NodeEvent {
  return {
    id,
    node_id: "n1",
    boot_epoch: 7,
    seq: id,
    kind: "mem.oom_kill",
    source: "helper",
    severity: 3,
    pid: 4242,
    comm: "python3",
    container_id: "",
    run_id: "",
    detail: {},
    time_unix_ms: NOW - id * 1000,
    timestamp: new Date(NOW - id * 1000).toISOString(),
    gap: false,
    ...over,
  };
}

function win(events: NodeEvent[], over: Partial<NodeEventsWindow> = {}): NodeEventsWindow {
  return {
    node_id: "n1",
    events,
    total: events.length,
    limit: 50,
    next_before_id: null,
    reachable: true,
    reason: null,
    detail: null,
    ...over,
  };
}

function renderList() {
  return render(
    <MemoryRouter>
      <NodeEvents nodeId="n1" />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.mocked(fetchNodeEvents).mockReset();
});
afterEach(() => vi.useRealTimers());

describe("NodeEvents", () => {
  it("lists events newest first with the kind, process and container", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([
        event(1, { kind: "gpu.xid", detail: { code: "79" } }),
        event(2, { container_id: "abcdef1234567890", run_id: "run-9" }),
      ]),
    );
    renderList();
    const rows = await screen.findAllByTestId("node-event");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("gpu.xid")).toBeInTheDocument();
    expect(within(rows[0]).getByText(/python3 \(4242\) · code=79/)).toBeInTheDocument();
    const link = within(rows[1]).getByRole("link", { name: "abcdef123456" });
    expect(link).toHaveAttribute("href", "/jobs/run-9");
  });

  it("says events were missed rather than hiding the gap", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(2), event(1, { gap: true, kind: "gap" })]),
    );
    renderList();
    expect(await screen.findByTestId("node-event-gap")).toHaveTextContent(/events were missed here/i);
  });

  it("says not reachable, not no events, for a node that could not be asked", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], { reachable: false, reason: "unreachable", detail: "no agent connected" }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-unreachable")).toHaveTextContent("Not reachable");
    expect(screen.getByText("no agent connected")).toBeInTheDocument();
    expect(screen.queryByText("No events reported.")).not.toBeInTheDocument();
  });

  it("keeps what was stored when the node goes quiet", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(1)], { reachable: false, reason: "unreachable", detail: "gone" }),
    );
    renderList();
    expect(await screen.findAllByTestId("node-event")).toHaveLength(1);
    expect(screen.getByText(/stored before the node stopped answering/i)).toBeInTheDocument();
  });

  it("says there are none for a node that answered and reported nothing", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([]));
    renderList();
    expect(await screen.findByText("No events reported.")).toBeInTheDocument();
  });

  it("shows the agent's own note when it is too old", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], { reason: "agent_old", detail: "This node's agent is too old to report host events; update it." }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-note")).toHaveTextContent(/too old/);
  });

  it("says the events could not be stored instead of saying there are none", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], { reason: "store_failed", detail: "The node answered but its events could not be stored." }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-store-failed")).toHaveTextContent(/could not be stored/i);
    expect(screen.queryByText("No events reported.")).not.toBeInTheDocument();
  });

  it("shows a read failure as an error line", async () => {
    vi.mocked(fetchNodeEvents).mockRejectedValue(new Error("boom"));
    renderList();
    expect(await screen.findByText("boom")).toBeInTheDocument();
  });

  it("reads, then loads older events before the oldest one held", async () => {
    const newest = [event(5), event(4)];
    vi.mocked(fetchNodeEvents).mockImplementation((_id, opts) =>
      Promise.resolve(
        opts?.before_id === 4
          ? win([event(3), event(2)], { total: 5, next_before_id: 2 })
          : opts?.before_id === 2
            ? win([event(1)], { total: 5, next_before_id: null })
            : win(newest, { total: 5, next_before_id: 4 }),
      ),
    );
    renderList();
    expect(screen.getByText("Reading the node's events…")).toBeInTheDocument();
    await screen.findAllByTestId("node-event");
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    await waitFor(() => expect(screen.getAllByTestId("node-event")).toHaveLength(4));
    expect(vi.mocked(fetchNodeEvents)).toHaveBeenLastCalledWith("n1", { limit: 50, before_id: 4 });
    // The next page follows the cursor the last one returned, and the last page ends it.
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    await waitFor(() => expect(screen.getAllByTestId("node-event")).toHaveLength(5));
    expect(vi.mocked(fetchNodeEvents)).toHaveBeenLastCalledWith("n1", { limit: 50, before_id: 2 });
    expect(screen.queryByRole("button", { name: "Show older" })).not.toBeInTheDocument();
  });

  it("polls for new events while the page is open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(1)]));
    renderList();
    await screen.findAllByTestId("node-event");
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(2), event(1)]));
    await vi.advanceTimersByTimeAsync(10_500);
    await waitFor(() => expect(screen.getAllByTestId("node-event")).toHaveLength(2));
  });
});

describe("helpers", () => {
  it("describes the process, the pid alone and the extra detail", () => {
    expect(eventDetail(event(1, { comm: "", pid: 7 }))).toBe("7");
    expect(eventDetail(event(1, { comm: "", pid: 0 }))).toBe("");
    expect(eventDetail(event(1, { comm: "x", pid: 0, detail: { a: "1", b: "2" } }))).toBe("x · a=1 b=2");
  });

  it("formats the time from the event's own milliseconds", () => {
    expect(whenOf(event(0))).toBe(new Date(NOW).toLocaleString());
  });
});
