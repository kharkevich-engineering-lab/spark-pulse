import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({ fetchNodeHealth: vi.fn() }));

import { fetchNodeHealth } from "@/lib/api";
import {
  nodeHealthFrame,
  useNodeHealthFeed,
  useSharedNodeHealth,
} from "@/hooks/useNodeHealth";

const health = (node_id: string, stale = false) => ({
  node_id,
  findings: [],
  checked_at: 1,
  stale,
  reason: "",
  swept: true,
});

describe("useSharedNodeHealth", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("opens no connection of its own and refetches on a frame the feed hands it", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a"));
    const { feed, publish } = renderHook(() => useNodeHealthFeed()).result.current;
    const { result } = renderHook(() => useSharedNodeHealth("a", feed));
    await waitFor(() => expect(result.current.health?.node_id).toBe("a"));

    publish("b");
    expect(fetchNodeHealth).toHaveBeenCalledTimes(1);
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a", true));
    act(() => publish("a"));
    await waitFor(() => expect(result.current.health?.stale).toBe(true));
    expect(fetchNodeHealth).toHaveBeenCalledTimes(2);
  });

  it("reads again when any node may have changed", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a"));
    const { feed, publish } = renderHook(() => useNodeHealthFeed()).result.current;
    const { result } = renderHook(() => useSharedNodeHealth("a", feed));
    await waitFor(() => expect(result.current.health?.node_id).toBe("a"));
    act(() => publish(null));
    await waitFor(() => expect(fetchNodeHealth).toHaveBeenCalledTimes(2));
  });

  it("never shows another node's reading under this one", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a"));
    const { feed } = renderHook(() => useNodeHealthFeed()).result.current;
    const { result, rerender } = renderHook(({ id }) => useSharedNodeHealth(id, feed), {
      initialProps: { id: "a" },
    });
    await waitFor(() => expect(result.current.health?.node_id).toBe("a"));
    vi.mocked(fetchNodeHealth).mockReturnValue(new Promise(() => {}));
    rerender({ id: "b" });
    expect(result.current.health).toBeNull();
  });

  it("stops listening when the page goes", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a"));
    const { feed, publish } = renderHook(() => useNodeHealthFeed()).result.current;
    const { result, unmount } = renderHook(() => useSharedNodeHealth("a", feed));
    await waitFor(() => expect(result.current.health).not.toBeNull());
    unmount();
    publish("a");
    expect(fetchNodeHealth).toHaveBeenCalledTimes(1);
  });

  it("reads a node_health frame and nothing else", () => {
    expect(nodeHealthFrame({ type: "node_health", resource: "n1" })).toBe("n1");
    expect(nodeHealthFrame({ type: "node_health" })).toBeNull();
    expect(nodeHealthFrame({ type: "deployment_ready", resource: "n1" })).toBeNull();
    expect(nodeHealthFrame(null)).toBeNull();
  });
});
