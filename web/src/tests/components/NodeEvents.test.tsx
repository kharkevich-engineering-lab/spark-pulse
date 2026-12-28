/** The node page's Events list: what the host reported, stored, newest first. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import NodeEvents, {
  eventDetail,
  gapText,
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
    offset: 0,
    oldest_id: events.length ? 1 : null,
    limit: 25,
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

  /** A server holding events 5 to 1, two to a page. */
  function paged(ids = [5, 4, 3, 2, 1]) {
    vi.mocked(fetchNodeEvents).mockImplementation((_id, opts) => {
      const older = ids.filter((id) => id < (opts?.before_id ?? Infinity));
      const page = older.slice(0, 2);
      return Promise.resolve(
        win(
          page.map((id) => event(id, { comm: `p${id}`, pid: 0 })),
          {
            total: ids.length,
            offset: ids.length - older.length,
            next_before_id: older.length > 2 ? page[1] : null,
          },
        ),
      );
    });
  }
  const shownRows = () =>
    screen.getAllByTestId("node-event").map((r) => r.textContent?.slice(-2));
  const button = (name: string) => screen.getByRole("button", { name });

  it("goes a page older and back, saying which events are shown", async () => {
    paged();
    renderList();
    expect(screen.getByText("Reading the node's events…")).toBeInTheDocument();
    expect(await screen.findByText("1–2 of 5")).toBeInTheDocument();
    expect(button("Newer")).toBeDisabled();
    await userEvent.click(button("Older"));
    expect(await screen.findByText("3–4 of 5")).toBeInTheDocument();
    expect(shownRows()).toEqual(["p3", "p2"]);
    await userEvent.click(button("Older"));
    expect(await screen.findByText("5–5 of 5")).toBeInTheDocument();
    expect(button("Older")).toBeDisabled();
    await userEvent.click(button("Newer"));
    expect(await screen.findByText("3–4 of 5")).toBeInTheDocument();
  });

  it("draws no pager for a single page", async () => {
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([event(1)]));
    renderList();
    await screen.findAllByTestId("node-event");
    expect(
      screen.queryByRole("button", { name: "Older" }),
    ).not.toBeInTheDocument();
  });

  it("polls for new events, and keeps an older page's rows while they arrive", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    paged();
    renderList();
    await screen.findByText("1–2 of 5");
    paged([6, 5, 4, 3, 2, 1]);
    await vi.advanceTimersByTimeAsync(10_500);
    await waitFor(() => expect(shownRows()).toEqual(["p6", "p5"]));
    await userEvent.click(button("Older"));
    await screen.findByText("3–4 of 6");
    paged([7, 6, 5, 4, 3, 2, 1]);
    await vi.advanceTimersByTimeAsync(10_500);
    expect(await screen.findByText("4–5 of 7")).toBeInTheDocument();
    expect(shownRows()).toEqual(["p4", "p3"]);
  });

  it("goes back a page when retention removed the one shown", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    paged();
    renderList();
    await screen.findByText("1–2 of 5");
    await userEvent.click(button("Older"));
    await screen.findByText("3–4 of 5");
    paged([7, 6, 5, 4]);
    await vi.advanceTimersByTimeAsync(10_500);
    expect(await screen.findByText("1–2 of 4")).toBeInTheDocument();
  });

  it("searches on the server from the first page, and says when nothing matches", async () => {
    paged();
    renderList();
    await screen.findByText("1–2 of 5");
    await userEvent.click(button("Older"));
    await screen.findByText("3–4 of 5");
    vi.mocked(fetchNodeEvents).mockResolvedValue(win([]));
    const box = screen.getByRole("searchbox", { name: "Search events" });
    await userEvent.type(box, " power cap ");
    expect(
      await screen.findByText("No stored event matches."),
    ).toBeInTheDocument();
    expect(vi.mocked(fetchNodeEvents)).toHaveBeenLastCalledWith("n1", {
      limit: 25,
      before_id: undefined,
      q: "power cap",
    });
    paged();
    await userEvent.click(button("Clear"));
    expect(await screen.findByText("1–2 of 5")).toBeInTheDocument();
  });

  it("keeps what is shown when a page cannot be read, and can ask again", async () => {
    paged();
    renderList();
    await screen.findByText("1–2 of 5");
    vi.mocked(fetchNodeEvents).mockRejectedValue(new Error("boom"));
    await userEvent.click(button("Older"));
    expect(await screen.findByText("boom")).toBeInTheDocument();
    expect(shownRows()).toEqual(["p5", "p4"]);
    paged();
    await userEvent.click(button("Older"));
    expect(await screen.findByText("3–4 of 5")).toBeInTheDocument();
    expect(screen.queryByText("boom")).not.toBeInTheDocument();
  });

  it("drops an answer that arrives after the node changed", async () => {
    let release: (w: NodeEventsWindow) => void = () => {};
    vi.mocked(fetchNodeEvents).mockImplementation((id) =>
      id === "n1"
        ? new Promise<NodeEventsWindow>((resolve) => (release = resolve))
        : Promise.resolve(win([event(90)])),
    );
    const view = renderList();
    view.rerender(
      <MemoryRouter>
        <NodeEvents nodeId="n2" />
      </MemoryRouter>,
    );
    await screen.findAllByTestId("node-event");
    release(win([event(4), event(3)]));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getAllByTestId("node-event")).toHaveLength(1);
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

describe("gap text", () => {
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

  it("says in words that an event was kept across a restart", () => {
    const e = event(1, { comm: "", pid: 0, detail: { reported_after_restart: "true", x: "1" } });
    expect(eventDetail(e, (k) => `T:${k}`)).toBe("T:nodeEvents.afterRestart · x=1");
    expect(eventDetail(e)).toBe("reported_after_restart=true x=1");
  });

  it("formats the time from the event's own milliseconds", () => {
    expect(whenOf(event(0))).toBe(new Date(NOW).toLocaleString());
  });
});
