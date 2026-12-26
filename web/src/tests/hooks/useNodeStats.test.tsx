/** useNodeStats: the latest reading of every node. A refresh asks again
 * without throwing away the reading on screen, so the page does not jump back
 * to the one from mount and the history chart does not take it for a sample.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import useNodeStats from "@/hooks/useNodeStats";
import type { MemoryResponse } from "@/lib/types";

let push: (event: string, payload: unknown) => void = () => {};

vi.mock("@/lib/api", () => ({
  fetchMemory: vi.fn(),
  connectMetricsStream: vi.fn((cb: (event: string, payload: unknown) => void) => {
    push = cb;
    return () => {};
  }),
}));

import { fetchMemory } from "@/lib/api";

const reading = (name: string) => ({ nodes: [{ name }] }) as unknown as MemoryResponse;
const names = (r: { nodes: { name: string }[] }) => r.nodes.map((n) => n.name);

describe("useNodeStats", () => {
  beforeEach(() => {
    vi.mocked(fetchMemory).mockReset();
  });

  it("keeps the newest reading on screen while a refresh is in flight", async () => {
    vi.mocked(fetchMemory).mockResolvedValueOnce(reading("mount"));
    const { result } = renderHook(() => useNodeStats());
    await waitFor(() => expect(names(result.current)).toEqual(["mount"]));
    act(() => push("metrics", reading("streamed")));
    expect(names(result.current)).toEqual(["streamed"]);

    let land!: (v: MemoryResponse) => void;
    vi.mocked(fetchMemory).mockReturnValueOnce(new Promise((r) => (land = r)));
    act(() => result.current.refresh());
    expect(names(result.current)).toEqual(["streamed"]);

    await act(async () => land(reading("refreshed")));
    expect(names(result.current)).toEqual(["refreshed"]);
  });

  it("drops a refresh answer that lands after a newer frame", async () => {
    vi.mocked(fetchMemory).mockResolvedValueOnce(reading("mount"));
    const { result } = renderHook(() => useNodeStats());
    await waitFor(() => expect(names(result.current)).toEqual(["mount"]));

    let land!: (v: MemoryResponse) => void;
    vi.mocked(fetchMemory).mockReturnValueOnce(new Promise((r) => (land = r)));
    act(() => result.current.refresh());
    act(() => push("metrics", reading("newer frame")));
    await act(async () => land(reading("older answer")));

    expect(names(result.current)).toEqual(["newer frame"]);
  });

  it("keeps the last reading when the refresh fails", async () => {
    vi.mocked(fetchMemory).mockResolvedValueOnce(reading("mount"));
    const { result } = renderHook(() => useNodeStats());
    await waitFor(() => expect(names(result.current)).toEqual(["mount"]));

    vi.mocked(fetchMemory).mockRejectedValueOnce(new Error("down"));
    await act(async () => result.current.refresh());
    expect(names(result.current)).toEqual(["mount"]);
  });
});
