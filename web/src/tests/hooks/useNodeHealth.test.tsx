import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const sse = vi.hoisted(() => ({ onMessage: null as null | ((event: string, data: unknown) => void) }));

vi.mock("@/hooks/useSSEConnection", () => ({
  useSSEConnection: (_url: string, onMessage: (event: string, data: unknown) => void) => {
    sse.onMessage = onMessage;
  },
}));
vi.mock("@/lib/api", () => ({ fetchNodeHealth: vi.fn() }));

import { fetchNodeHealth } from "@/lib/api";
import {
  nodeHealthFrame,
  useNodeHealth,
  useNodeHealthChanged,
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

describe("useNodeHealth", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sse.onMessage = null;
  });

  it("reads a node's health once and again only on a frame for that node", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a"));
    const { result } = renderHook(() => useNodeHealth("a"));
    await waitFor(() => expect(result.current.health?.node_id).toBe("a"));
    expect(fetchNodeHealth).toHaveBeenCalledTimes(1);

    // Another node's frame, and a frame of another kind: nothing is read.
    act(() => sse.onMessage?.("message", { type: "node_health", resource: "b" }));
    act(() => sse.onMessage?.("message", { type: "deployment_ready", resource: "a" }));
    act(() => sse.onMessage?.("message", null));
    expect(fetchNodeHealth).toHaveBeenCalledTimes(1);

    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a", true));
    act(() => sse.onMessage?.("message", { type: "node_health", resource: "a" }));
    await waitFor(() => expect(result.current.health?.stale).toBe(true));
    expect(fetchNodeHealth).toHaveBeenCalledTimes(2);
  });

  it("never shows another node's reading under this one", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a"));
    const { result, rerender } = renderHook(({ id }) => useNodeHealth(id), { initialProps: { id: "a" } });
    await waitFor(() => expect(result.current.health?.node_id).toBe("a"));
    vi.mocked(fetchNodeHealth).mockReturnValue(new Promise(() => {}));
    rerender({ id: "b" });
    expect(result.current.health).toBeNull();
  });

  it("tells a listener which node changed", () => {
    const seen: string[] = [];
    renderHook(() => useNodeHealthChanged((id) => seen.push(id)));
    act(() => sse.onMessage?.("message", { type: "node_health", resource: "n1" }));
    act(() => sse.onMessage?.("message", { type: "node_health" }));
    expect(seen).toEqual(["n1"]);
  });
});

describe("useSharedNodeHealth", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sse.onMessage = null;
  });

  it("opens no connection of its own and refetches on a frame the feed hands it", async () => {
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a"));
    const { feed, publish } = renderHook(() => useNodeHealthFeed()).result.current;
    const { result } = renderHook(() => useSharedNodeHealth("a", feed));
    await waitFor(() => expect(result.current.health?.node_id).toBe("a"));
    // Nothing subscribed to the stream: the feed is the only way in.
    expect(sse.onMessage).toBeNull();

    publish("b");
    expect(fetchNodeHealth).toHaveBeenCalledTimes(1);
    vi.mocked(fetchNodeHealth).mockResolvedValue(health("a", true));
    act(() => publish("a"));
    await waitFor(() => expect(result.current.health?.stale).toBe(true));
    expect(fetchNodeHealth).toHaveBeenCalledTimes(2);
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
