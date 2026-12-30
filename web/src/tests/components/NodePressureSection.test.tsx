import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fetchNodeSignals } from "@/lib/api";
import NodePressureSection from "@/components/nodes/NodePressureSection";
import type { NodeSignalSample, NodeSignalsWindow } from "@/lib/types";

vi.mock("@/lib/api", () => ({ fetchNodeSignals: vi.fn() }));
const fetchMock = vi.mocked(fetchNodeSignals);

const answer = (times: number[], over: Partial<NodeSignalsWindow> = {}): NodeSignalsWindow => ({
  node_id: "n", available: true, reason: null, detail: null,
  sample_interval_seconds: 5, step_seconds: null, started_at: 1,
  series: times.map((t) => ({ t, psi_some_avg10: t, counter_reset: false }) as NodeSignalSample),
  ...over,
});
const peak = (n: number) => screen.findByText(new RegExp(`peak ${n}%`));

describe("NodePressureSection", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockReset();
  });
  afterEach(() => vi.useRealTimers());
  const poll = () => act(() => vi.advanceTimersByTimeAsync(10_000));

  it("reads the hour once, then the difference, and starts over after a restart", async () => {
    fetchMock.mockResolvedValueOnce(answer([10, 15, 20, 25]));
    render(<NodePressureSection nodeId="n" />);
    await peak(25);
    expect(fetchMock).toHaveBeenLastCalledWith("n", 3600, undefined);

    fetchMock.mockResolvedValueOnce(answer([30]));
    await poll();
    await peak(30);
    expect(fetchMock).toHaveBeenLastCalledWith("n", 3600, 25);

    fetchMock.mockResolvedValueOnce(answer([], { started_at: 2 })).mockResolvedValueOnce(answer([1, 2, 3, 4], { started_at: 2 }));
    await poll();
    await peak(4);
    expect(fetchMock).toHaveBeenLastCalledWith("n", 3600);
  });

  it("asks for the window that is picked, and keeps the lines over a failure", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    fetchMock.mockResolvedValue(answer([10, 15, 20, 25]));
    render(<NodePressureSection nodeId="n" />);
    await peak(25);
    fetchMock.mockResolvedValue(answer([30, 60, 90, 99], { step_seconds: 1800 }));
    await user.click(screen.getByRole("tab", { name: "7 d" }));
    await peak(99);
    expect(fetchMock).toHaveBeenLastCalledWith("n", 604800, undefined);

    fetchMock.mockRejectedValue(new Error("offline"));
    await act(() => vi.advanceTimersByTimeAsync(900_000));
    await waitFor(() => expect(screen.getByText("offline")).toBeInTheDocument());
    await peak(99);
  });

  it("draws nothing of another node's answer", async () => {
    fetchMock.mockResolvedValue(answer([10, 15, 20, 25], { node_id: "other" }));
    render(<NodePressureSection nodeId="n" />);
    expect(await screen.findByText("No pressure samples yet.")).toBeInTheDocument();
  });
});
