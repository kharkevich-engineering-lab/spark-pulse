/** The node page's Events list: what the host reported, stored, newest first. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import NodeEvents, {
  dropRetired,
  eventDetail,
  gapText,
  mergeEvents,
  whenOf,
} from "@/components/nodes/NodeEvents";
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

function win(
  events: NodeEvent[],
  over: Partial<NodeEventsWindow> = {},
): NodeEventsWindow {
  return {
    node_id: "n1",
    events,
    total: events.length,
    oldest_id: events.length ? 1 : null,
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
  it("names the kinds an operator reads and keeps the raw id as a tooltip", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(1, { kind: "mem.oom_kill" }), event(2, { kind: "net.rdma_reg_mr_failed" })]),
    );
    renderList();
    const chip = await screen.findByText("OOM kill");
    expect(chip).toHaveAttribute("title", "mem.oom_kill");
    expect(screen.getByText("RDMA registration failed")).toBeInTheDocument();
  });

  it("lists events newest first with the kind, process and container", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([
        event(2, { kind: "gpu.xid", detail: { code: "79" } }),
        event(1, { container_id: "abcdef1234567890", run_id: "run-9" }),
      ]),
    );
    renderList();
    const rows = await screen.findAllByTestId("node-event");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("gpu.xid")).toBeInTheDocument();
    expect(
      within(rows[0]).getByText(/python3 \(4242\) · code=79/),
    ).toBeInTheDocument();
    const link = within(rows[1]).getByRole("link", { name: "abcdef123456" });
    expect(link).toHaveAttribute("href", "/jobs/run-9");
  });

  it("says events were missed rather than hiding the gap", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(2), event(1, { gap: true, kind: "gap" })]),
    );
    renderList();
    expect(await screen.findByTestId("node-event-gap")).toHaveTextContent(
      /events were missed here/i,
    );
  });

  it("says not reachable, not no events, for a node that could not be asked", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        reachable: false,
        reason: "unreachable",
        detail: "no agent connected",
      }),
    );
    renderList();
    expect(
      await screen.findByTestId("node-events-unreachable"),
    ).toHaveTextContent("Not reachable");
    expect(screen.getByText("no agent connected")).toBeInTheDocument();
    expect(screen.queryByText("No events reported.")).not.toBeInTheDocument();
  });

  it("says GPU errors are not watched, with the reason, when the sensor is down", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        sources: [
          { source: "sensor", available: false, reason: "NVML did not start" },
        ],
      }),
    );
    renderList();
    const note = await screen.findByTestId("node-events-sensor");
    expect(note).toHaveTextContent("GPU errors are not being watched");
    expect(note).toHaveTextContent("NVML did not start");
  });

  it("says it is not known yet while the sensor is starting", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        sources: [{ source: "sensor", available: null, reason: null }],
      }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-sensor")).toHaveTextContent(
      "not known yet",
    );
  });

  it("says nothing extra while the sensor is watching or the server does not say", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        sources: [{ source: "sensor", available: true, reason: null }],
      }),
    );
    const { unmount } = renderList();
    expect(await screen.findByText("No events reported.")).toBeInTheDocument();
    expect(screen.queryByTestId("node-events-sensor")).not.toBeInTheDocument();
    unmount();
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([]));
    renderList();
    expect(await screen.findByText("No events reported.")).toBeInTheDocument();
    expect(screen.queryByTestId("node-events-sensor")).not.toBeInTheDocument();
  });

  it("keeps what was stored when the node goes quiet", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(1)], {
        reachable: false,
        reason: "unreachable",
        detail: "gone",
      }),
    );
    renderList();
    expect(await screen.findAllByTestId("node-event")).toHaveLength(1);
    expect(
      screen.getByText(/stored before the node stopped answering/i),
    ).toBeInTheDocument();
  });

  it("says there are none for a node that answered and reported nothing", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([]));
    renderList();
    expect(await screen.findByText("No events reported.")).toBeInTheDocument();
  });

  it("shows the agent's own note when it is too old", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        reason: "agent_old",
        detail:
          "This node's agent is too old to report host events; update it.",
      }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-note")).toHaveTextContent(
      /too old/,
    );
  });

  it("says the events could not be stored instead of saying there are none", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        reason: "store_failed",
        detail: "The node answered but its events could not be stored.",
      }),
    );
    renderList();
    expect(
      await screen.findByTestId("node-events-store-failed"),
    ).toHaveTextContent(/could not be stored/i);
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
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(4),
    );
    expect(vi.mocked(fetchNodeEvents)).toHaveBeenLastCalledWith("n1", {
      limit: 50,
      before_id: 4,
    });
    // The next page follows the cursor the last one returned, and the last page ends it.
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(5),
    );
    expect(vi.mocked(fetchNodeEvents)).toHaveBeenLastCalledWith("n1", {
      limit: 50,
      before_id: 2,
    });
    expect(
      screen.queryByRole("button", { name: "Show older" }),
    ).not.toBeInTheDocument();
  });

  it("polls for new events while the page is open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(1)]));
    renderList();
    await screen.findAllByTestId("node-event");
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(2), event(1)]));
    await vi.advanceTimersByTimeAsync(10_500);
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(2),
    );
  });

  it("merges a poll into what is held: older pages stay and nothing vanishes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(fetchNodeEvents).mockImplementation((_id, opts) =>
      Promise.resolve(
        opts?.before_id === 4
          ? win([event(3), event(2)], { next_before_id: null })
          : win([event(5), event(4)], { next_before_id: 4 }),
      ),
    );
    renderList();
    await screen.findAllByTestId("node-event");
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(4),
    );
    // A poll arrives with one new row and the same newest page.
    vi.mocked(fetchNodeEvents).mockImplementation((_id, opts) =>
      Promise.resolve(
        opts?.before_id === 4
          ? win([event(3), event(2)], { next_before_id: null })
          : win([event(6), event(5)], { next_before_id: 5, oldest_id: 2 }),
      ),
    );
    await vi.advanceTimersByTimeAsync(10_500);
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(5),
    );
    // Row 4 sat between the new page and the older ones: it is still there.
    const kinds = screen.getAllByTestId("node-event").length;
    expect(kinds).toBe(5);
    expect(
      screen.queryByRole("button", { name: "Show older" }),
    ).not.toBeInTheDocument();
  });

  it("follows the cursor down when more arrived between polls than a page holds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(2), event(1)]));
    renderList();
    await screen.findAllByTestId("node-event");
    vi.mocked(fetchNodeEvents).mockImplementation((_id, opts) =>
      Promise.resolve(
        opts?.before_id === 6
          ? win([event(5), event(4), event(3)], { next_before_id: 3 })
          : opts?.before_id === 3
            ? win([event(2)], { next_before_id: null })
            : win([event(8), event(7), event(6)], { next_before_id: 6 }),
      ),
    );
    await vi.advanceTimersByTimeAsync(10_500);
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(8),
    );
  });

  it("drops an older page that arrives after the node changed", async () => {
    let release: (w: NodeEventsWindow) => void = () => {};
    vi.mocked(fetchNodeEvents).mockImplementation((id, opts) => {
      if (opts?.before_id)
        return new Promise<NodeEventsWindow>((resolve) => (release = resolve));
      return Promise.resolve(
        id === "n1"
          ? win([event(5)], { next_before_id: 5 })
          : win([event(90, { node_id: "n2" })], { node_id: "n2" }),
      );
    });
    const view = render(
      <MemoryRouter>
        <NodeEvents nodeId="n1" />
      </MemoryRouter>,
    );
    await screen.findAllByTestId("node-event");
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    view.rerender(
      <MemoryRouter>
        <NodeEvents nodeId="n2" />
      </MemoryRouter>,
    );
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(1),
    );
    release(win([event(4), event(3)]));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getAllByTestId("node-event")).toHaveLength(1);
  });

  it("drops an older page that arrives after unmount without a warning", async () => {
    let release: (w: NodeEventsWindow) => void = () => {};
    vi.mocked(fetchNodeEvents).mockImplementation((_id, opts) => {
      if (opts?.before_id)
        return new Promise<NodeEventsWindow>((resolve) => (release = resolve));
      return Promise.resolve(win([event(5)], { next_before_id: 5 }));
    });
    const view = renderList();
    await screen.findAllByTestId("node-event");
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    view.unmount();
    release(win([event(4)]));
    await new Promise((r) => setTimeout(r, 20));
    expect(vi.mocked(fetchNodeEvents)).toHaveBeenCalledTimes(2);
  });

  it("says why a gap row exists, and stays neutral about a reason it does not know", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([
        event(4, {
          gap: true,
          kind: "gap",
          detail: { reason: "agent_restart" },
        }),
        event(3, {
          gap: true,
          kind: "gap",
          detail: { reason: "source_restart" },
        }),
        event(2, { gap: true, kind: "gap", detail: { reason: "overflow" } }),
        event(1, {
          gap: true,
          kind: "gap",
          detail: { reason: "something_new" },
        }),
      ]),
    );
    renderList();
    const rows = await screen.findAllByTestId("node-event-gap");
    expect(rows[0]).toHaveTextContent(/agent restarted/i);
    expect(rows[1]).toHaveTextContent(/helper restarted/i);
    expect(rows[2]).toHaveTextContent(/ring filled/i);
    expect(rows[3]).toHaveTextContent("Events were missed here.");
    expect(rows[3]).not.toHaveTextContent(/ring|restart/i);
  });
});

describe("reason codes", () => {
  it("words a reason in the operator's language and ignores server text for it", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], { reason: "agent_old", detail: "SERVER WORDS" }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-note")).toHaveTextContent(
      "This node's agent is too old to report host events; update it.",
    );
    expect(screen.queryByText("SERVER WORDS")).not.toBeInTheDocument();
  });

  it("shows the error text only for a node that could not be reached", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        reachable: false,
        reason: "unreachable",
        detail: "connection refused",
      }),
    );
    renderList();
    expect(await screen.findByText("connection refused")).toBeInTheDocument();
  });
});

describe("not read", () => {
  it("does not say there is nothing for a node that was never read", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        reachable: null,
        reason: "no_poll",
        detail: "This node's ring has not been read yet.",
      }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-note")).toHaveTextContent(
      /not been read yet/,
    );
    expect(screen.queryByText("No events reported.")).not.toBeInTheDocument();
  });

  it("says the agent needs updating rather than that nothing happened", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], {
        reason: "agent_old",
        detail:
          "This node's agent is too old to report host events; update it.",
      }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-note")).toHaveTextContent(
      /update it/,
    );
    expect(screen.queryByText("No events reported.")).not.toBeInTheDocument();
  });

  it("falls back to a neutral line when no detail comes with it", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([], { reachable: null, reason: "no_poll", detail: null }),
    );
    renderList();
    expect(await screen.findByTestId("node-events-note")).toHaveTextContent(
      /not been read yet/,
    );
  });
});

describe("a catch-up that cannot close the gap", () => {
  it("starts the list over from the newest page instead of showing a hole", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(2), event(1)]));
    renderList();
    await screen.findAllByTestId("node-event");
    // Far more arrived than five pages hold: every page is full and the gap
    // to what is held never closes.
    vi.mocked(fetchNodeEvents).mockImplementation((_id, opts) => {
      const before = opts?.before_id ?? 1000;
      return Promise.resolve(
        win([event(before - 1), event(before - 2)], {
          next_before_id: before - 2,
          oldest_id: 1,
        }),
      );
    });
    await vi.advanceTimersByTimeAsync(10_500);
    await waitFor(() => {
      const rows = screen.getAllByTestId("node-event");
      // Newest page and its catch-up only: 6 pages of 2 rows, no old row 2 or 1.
      expect(rows).toHaveLength(12);
    });
    expect(
      screen.getByRole("button", { name: "Show older" }),
    ).toBeInTheDocument();
  });
});

describe("a cursor that appears later", () => {
  it("is taken from the oldest row held when older events show up after a poll", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(3), event(2)]));
    renderList();
    await screen.findAllByTestId("node-event");
    expect(
      screen.queryByRole("button", { name: "Show older" }),
    ).not.toBeInTheDocument();
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(5), event(4)], { next_before_id: 4 }),
    );
    await vi.advanceTimersByTimeAsync(10_500);
    expect(
      await screen.findByRole("button", { name: "Show older" }),
    ).toBeInTheDocument();
  });
});

describe("retention", () => {
  it("drops rows the server no longer holds, and all of them when it holds none", () => {
    const rows = [event(5), event(4), event(3)];
    expect(dropRetired(rows, 4).map((e) => e.id)).toEqual([5, 4]);
    expect(dropRetired(rows, null)).toEqual([]);
  });

  it("takes the node's standing from the newest page and drops what retention removed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(3), event(2), event(1)]),
    );
    renderList();
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(3),
    );
    // The server trimmed id 1 and the node stopped answering.
    vi.mocked(fetchNodeEvents).mockResolvedValue(
      win([event(4), event(3), event(2)], {
        oldest_id: 2,
        reachable: false,
        reason: "unreachable",
        detail: "gone",
      }),
    );
    await vi.advanceTimersByTimeAsync(10_500);
    await waitFor(() =>
      expect(screen.getAllByTestId("node-event")).toHaveLength(3),
    );
    expect(screen.getByTestId("node-events-unreachable")).toBeInTheDocument();
    expect(
      screen.queryByText(new Date(NOW - 1000).toLocaleString()),
    ).not.toBeInTheDocument();
  });
});

describe("merge", () => {
  it("keeps one row per id, newest first, the incoming copy winning", () => {
    const merged = mergeEvents(
      [event(1), event(3)],
      [event(2), event(3, { run_id: "run-1" })],
    );
    expect(merged.map((e) => e.id)).toEqual([3, 2, 1]);
    expect(merged[0].run_id).toBe("run-1");
  });

  it("falls back to the neutral text without a detail", () => {
    expect(
      gapText(
        { ...event(1), detail: undefined as unknown as Record<string, string> },
        (k) => k,
      ),
    ).toBe("nodeEvents.gap");
  });
});

describe("helpers", () => {
  it("describes the process, the pid alone and the extra detail", () => {
    expect(eventDetail(event(1, { comm: "", pid: 7 }))).toBe("7");
    expect(eventDetail(event(1, { comm: "", pid: 0 }))).toBe("");
    expect(
      eventDetail(event(1, { comm: "x", pid: 0, detail: { a: "1", b: "2" } })),
    ).toBe("x · a=1 b=2");
  });

  it("formats the time from the event's own milliseconds", () => {
    expect(whenOf(event(0))).toBe(new Date(NOW).toLocaleString());
  });
});
