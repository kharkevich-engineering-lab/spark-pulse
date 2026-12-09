/** The node page's doctor history: rows, paging, and the limits it states. */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import NodeDoctorHistory, { mergeHistory, replaceFirstPage, summary } from "@/components/nodes/NodeDoctorHistory";
import type { DoctorHistoryEvent, DoctorHistoryWindow } from "@/lib/types";

vi.mock("@/lib/api", () => ({ fetchNodeDoctorHistory: vi.fn() }));
import { fetchNodeDoctorHistory } from "@/lib/api";

function row(id: string, over: Partial<DoctorHistoryEvent> = {}): DoctorHistoryEvent {
  return {
    seq: Number(id),
    event_id: id,
    node_id: "n1",
    timestamp: `2026-12-0${id}T10:00:00+00:00`,
    kind: "repair",
    trigger: "manual",
    principal: "",
    check: "linger",
    status_from: "",
    status_to: "",
    via: "helper",
    action: "enable-linger",
    applied: true,
    detail: "done",
    report: null,
    ...over,
  };
}

function win(events: DoctorHistoryEvent[], total = events.length): DoctorHistoryWindow {
  return { node_id: "n1", events, total, limit: 25, next_before_seq: null, max_per_node: 500, retention_days: 90 };
}

describe("NodeDoctorHistory", () => {
  beforeEach(() => {
    vi.mocked(fetchNodeDoctorHistory).mockReset();
  });

  it("lists rows with how each repair ran and states the limits", async () => {
    vi.mocked(fetchNodeDoctorHistory).mockResolvedValue(
      win([row("2", { via: "human", applied: false }), row("1", { kind: "treat", via: "", check: "" })]),
    );
    render(<NodeDoctorHistory nodeId="n1" />);
    expect(await screen.findAllByTestId(/doctor-history-(repair|treat)/)).toHaveLength(2);
    expect(screen.getByText(/by hand/)).toBeTruthy();
    expect(screen.getByText(/not applied/)).toBeTruthy();
    expect(screen.getByTestId("doctor-history-retention").textContent).toContain("500");
    expect(screen.getByTestId("doctor-history-retention").textContent).toContain("90");
  });

  it("says when nothing is kept and offers older rows when there are more", async () => {
    vi.mocked(fetchNodeDoctorHistory).mockResolvedValueOnce(win([]));
    const { unmount } = render(<NodeDoctorHistory nodeId="n1" />);
    expect(await screen.findByText("The doctor has found nothing to keep yet.")).toBeTruthy();
    unmount();

    vi.mocked(fetchNodeDoctorHistory)
      .mockResolvedValueOnce(win([row("2")], 2))
      .mockResolvedValueOnce(win([row("1")], 2));
    render(<NodeDoctorHistory nodeId="n1" />);
    await userEvent.click(await screen.findByRole("button", { name: "Show older" }));
    await waitFor(() => expect(screen.getAllByTestId("doctor-history-repair")).toHaveLength(2));
    expect(vi.mocked(fetchNodeDoctorHistory).mock.calls[2][1]).toMatchObject({
      before_seq: 2,
    });
  });

  it("shows an error instead of an empty list", async () => {
    vi.mocked(fetchNodeDoctorHistory).mockImplementation(() => Promise.reject(new Error("boom")));
    render(<NodeDoctorHistory nodeId="n1" />);
    expect(await screen.findByText("boom")).toBeTruthy();
  });

  it("merges by id, newest first, and summarises a transition", () => {
    const merged = mergeHistory([row("1")], [row("2"), row("1", { detail: "again" })]);
    expect(merged.map((e) => e.event_id)).toEqual(["2", "1"]);
    expect(merged[1].detail).toBe("again");
    const t = (k: string) => k;
    expect(
      summary(row("3", { kind: "transition", status_from: "ok", status_to: "broken", via: "" }), t),
    ).toContain("ok → broken");
  });

  it("replaces the newest page and drops held rows the server trimmed", () => {
    const held = [row("5"), row("4"), row("3"), row("2"), row("1")];
    // Page of two: 5 and 4 stay, 3 is below the floor and kept, nothing newer vanishes.
    expect(replaceFirstPage(held, [row("5"), row("4")], true).map((e) => e.seq)).toEqual([5, 4, 3, 2, 1]);
    // Row 4 was trimmed: the page (5, 3) no longer carries it.
    expect(replaceFirstPage(held, [row("5"), row("3")], true).map((e) => e.seq)).toEqual([5, 3, 2, 1]);
    // A short page is everything the server holds.
    expect(replaceFirstPage(held, [row("5")], false).map((e) => e.seq)).toEqual([5]);
  });
});
