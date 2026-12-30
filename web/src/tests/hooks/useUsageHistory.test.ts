import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fetchUsageHistory } from "@/lib/api";
import { mergeUsage, POLL_MS, useUsageHistory } from "@/hooks/useUsageHistory";
import type { UsageHistory, UsageReading } from "@/lib/types";

vi.mock("@/lib/api", () => ({ fetchUsageHistory: vi.fn() }));
const fetchMock = vi.mocked(fetchUsageHistory);

const reading = (t: number): UsageReading => ({ t, memory_used: 1, memory_total: 2, gpus: [] });
const answer = (now: number, times: number[], over: Partial<UsageHistory> = {}): UsageHistory => ({
  now, sample_interval_seconds: 10, step_seconds: null, started_at: 1,
  nodes: [{ id: "n", available: true, reason: null, detail: null, series: times.map(reading) }],
  ...over,
});
const times = (h: { nodes: Map<string, { series: UsageReading[] }> }) => h.nodes.get("n")?.series.map((r) => r.t);

describe("mergeUsage", () => {
  it("adds what is new, files a late reading in its place, and drops what left the window", () => {
    const merged = mergeUsage(answer(100, [10, 80, 100]), answer(120, [90, 100, 110, 120]), 100);
    expect(merged.nodes[0].series.map((r) => r.t)).toEqual([80, 90, 100, 110, 120]);
  });

  it("forgets a node the answer no longer names", () => {
    expect(mergeUsage(answer(1, [1]), answer(2, [], { nodes: [] }), 100).nodes).toEqual([]);
  });
});

describe("useUsageHistory", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockReset();
  });
  afterEach(() => vi.useRealTimers());

  const poll = () => act(() => vi.advanceTimersByTimeAsync(POLL_MS));

  it("loads the window once, then the difference, and keeps it over a failure", async () => {
    fetchMock.mockResolvedValueOnce(answer(1000, [990, 1000]));
    const { result } = renderHook(() => useUsageHistory(900, "n"));
    await waitFor(() => expect(times(result.current)).toEqual([990, 1000]));
    expect(fetchMock).toHaveBeenLastCalledWith(900, "n", undefined);

    fetchMock.mockResolvedValueOnce(answer(1010, [1000, 1010]));
    await poll();
    expect(fetchMock).toHaveBeenLastCalledWith(900, "n", 940);
    expect(times(result.current)).toEqual([990, 1000, 1010]);

    fetchMock.mockRejectedValueOnce(new Error("offline"));
    await poll();
    expect(result.current.error).toBe("offline");
    expect(times(result.current)).toEqual([990, 1000, 1010]);

    fetchMock.mockResolvedValueOnce(answer(1030, [1030]));
    await poll();
    expect(result.current.error).toBeNull();
  });

  it("starts over when the control plane restarted", async () => {
    fetchMock.mockResolvedValueOnce(answer(1000, [990]));
    const { result } = renderHook(() => useUsageHistory(900));
    await waitFor(() => expect(times(result.current)).toEqual([990]));
    fetchMock.mockResolvedValue(answer(1010, [1005], { started_at: 1001 }));
    await poll();
    expect(fetchMock).toHaveBeenLastCalledWith(900, undefined, undefined);
    expect(times(result.current)).toEqual([1005]);
  });

  it("reads a window of stored points whole, at their pace", async () => {
    fetchMock.mockResolvedValue(answer(1000, [990], { step_seconds: 300 }));
    renderHook(() => useUsageHistory(86_400, "n"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await poll();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(() => vi.advanceTimersByTimeAsync(140_000));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenLastCalledWith(86_400, "n", undefined);
  });

  it("shows nothing of one node under another's name", async () => {
    fetchMock.mockResolvedValueOnce(answer(1000, [990]));
    const { result, rerender } = renderHook(({ id }) => useUsageHistory(900, id), { initialProps: { id: "n" } });
    await waitFor(() => expect(result.current.nodes.size).toBe(1));
    fetchMock.mockReturnValue(new Promise(() => {}));
    rerender({ id: "m" });
    expect(result.current.nodes.size).toBe(0);
  });
});
