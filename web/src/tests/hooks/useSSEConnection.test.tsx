import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useEventStream, useSSEConnection } from "@/hooks/useSSEConnection";
import { useSSEStore } from "@/lib/operationStore";
import { SSEConnectionState } from "@/lib/operations";

class MockEventSource {
  url: string;
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
  }

  addEventListener() {}
  removeEventListener() {}
  close() {
    this.readyState = 2;
  }
}

describe("useSSEConnection", () => {
  beforeEach(() => {
    useSSEStore.setState({ connections: new Map() } as never);
    vi.useRealTimers();
  });

  it("does not reconnect when the store updates after the initial connection", () => {
    const EventSourceMock = vi.fn(function (this: MockEventSource, url: string) {
      return new MockEventSource(url);
    });
    vi.stubGlobal("EventSource", EventSourceMock as never);

    const onMessage = vi.fn();
    const { unmount } = renderHook(() =>
      useSSEConnection("/sse/health", onMessage, {
        maxRetries: 3,
        retryDelayMs: 1000,
      })
    );

    expect(EventSourceMock).toHaveBeenCalledTimes(1);

    act(() => {
      useSSEStore.getState().updateConnection("/sse/health", {
        state: SSEConnectionState.CONNECTED,
      });
    });

    expect(EventSourceMock).toHaveBeenCalledTimes(1);
    unmount();
  });
});

/** The reconnect path: what an operator's browser does when the stream drops.
 *
 * A live page whose SSE connection dies silently is worse than one that never
 * connected — the deployment list simply stops changing and nothing says so.
 * These drive a fake EventSource through the states a real one goes through,
 * because the backoff, the retry budget and the unmount cleanup are the parts
 * that fail quietly.
 */

/** An EventSource a test can open, feed, drop and close by hand. */
class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  static instances: FakeEventSource[] = [];

  url: string;
  readyState: number = FakeEventSource.CONNECTING;
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  private listeners = new Map<string, ((event: MessageEvent) => void)[]>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  removeEventListener() {}

  close() {
    this.closed = true;
    this.readyState = FakeEventSource.CLOSED;
  }

  /** The server accepting the connection. */
  open() {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.();
  }

  /** A named `event:` frame arriving on the wire. */
  emit(type: string, data: string) {
    for (const listener of this.listeners.get(type) ?? []) {
      listener({ data } as MessageEvent);
    }
  }

  /** An unnamed `data:` frame. */
  message(data: string) {
    this.onmessage?.({ data } as MessageEvent);
  }

  /** The stream dropping: the browser goes back to CONNECTING and fires error. */
  drop() {
    this.readyState = FakeEventSource.CONNECTING;
    this.onerror?.();
  }
}

const latest = () => FakeEventSource.instances[FakeEventSource.instances.length - 1];

describe("useSSEConnection, live", () => {
  beforeEach(() => {
    FakeEventSource.instances = [];
    useSSEStore.setState({ connections: new Map() } as never);
    vi.stubGlobal("EventSource", FakeEventSource as never);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("opens the stream it was given, and says it is still connecting", () => {
    const { result } = renderHook(() => useSSEConnection("/sse/deployments", vi.fn()));

    expect(FakeEventSource.instances).toHaveLength(1);
    expect(latest().url).toBe("/sse/deployments");
    expect(result.current.state).toBe(SSEConnectionState.RECONNECTING);
  });

  it("reports connected once the stream opens, and forgets the retry count", () => {
    const { result } = renderHook(() => useSSEConnection("/sse/deployments", vi.fn()));

    act(() => latest().open());

    expect(result.current.state).toBe(SSEConnectionState.CONNECTED);
    expect(result.current.reconnect_attempts).toBe(0);
    expect(result.current.last_connected_at).toBeTruthy();
    expect(result.current.error).toBeUndefined();
  });

  it("delivers each named event to the caller, parsed", () => {
    const onMessage = vi.fn();
    renderHook(() => useSSEConnection("/sse/deployments", onMessage));

    act(() => {
      latest().open();
      latest().emit("health", JSON.stringify({ status: "healthy" }));
      latest().emit("event", JSON.stringify({ type: "deployment_start" }));
      latest().emit("log", JSON.stringify({ text: "line" }));
      latest().message(JSON.stringify({ tick: 1 }));
    });

    expect(onMessage).toHaveBeenCalledWith("health", { status: "healthy" });
    expect(onMessage).toHaveBeenCalledWith("event", { type: "deployment_start" });
    expect(onMessage).toHaveBeenCalledWith("log", { text: "line" });
    expect(onMessage).toHaveBeenCalledWith("message", { tick: 1 });
  });

  /** A frame that is not JSON is still a frame. Dropping it would lose the
   *  one log line that explained a crash. */
  it("hands a non-JSON frame through as text rather than dropping it", () => {
    const onMessage = vi.fn();
    renderHook(() => useSSEConnection("/sse/logs/abc", onMessage));

    act(() => {
      latest().emit("health", "not json at all");
      latest().emit("event", "nor this");
      latest().emit("log", "vllm: CUDA error");
      latest().message("also not json");
    });

    expect(onMessage).toHaveBeenCalledWith("health", "not json at all");
    expect(onMessage).toHaveBeenCalledWith("event", "nor this");
    expect(onMessage).toHaveBeenCalledWith("log", "vllm: CUDA error");
    expect(onMessage).toHaveBeenCalledWith("message", "also not json");
  });

  /** The callback is held in a ref, so a page that rebuilds its handler on
   *  every render must not tear the connection down and start again. */
  it("keeps one connection when the caller's handler changes identity", () => {
    const first = vi.fn();
    const second = vi.fn();
    const { rerender } = renderHook(
      ({ handler }: { handler: (event: string, data: unknown) => void }) =>
        useSSEConnection("/sse/deployments", handler),
      { initialProps: { handler: first as (event: string, data: unknown) => void } },
    );

    rerender({ handler: second as (event: string, data: unknown) => void });
    act(() => latest().emit("event", JSON.stringify({ type: "x" })));

    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledWith("event", { type: "x" });
  });

  it("waits out a backoff before reconnecting, and doubles it each attempt", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { maxRetries: 5, retryDelayMs: 1000 }),
    );

    act(() => {
      latest().open();
      latest().drop();
    });
    expect(result.current.state).toBe(SSEConnectionState.RECONNECTING);
    expect(result.current.reconnect_attempts).toBe(1);
    expect(result.current.error).toContain("1/5");

    // The first attempt waits a full delay rather than retrying instantly:
    // hammering a backend that is restarting is how one drop becomes many.
    act(() => void vi.advanceTimersByTime(999));
    expect(FakeEventSource.instances).toHaveLength(1);
    act(() => void vi.advanceTimersByTime(1));
    expect(FakeEventSource.instances).toHaveLength(2);

    // The second failure waits twice as long.
    act(() => latest().drop());
    expect(result.current.reconnect_attempts).toBe(2);
    act(() => void vi.advanceTimersByTime(1999));
    expect(FakeEventSource.instances).toHaveLength(2);
    act(() => void vi.advanceTimersByTime(1));
    expect(FakeEventSource.instances).toHaveLength(3);
  });

  it("gives up after the retry budget and says when the stream last worked", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { maxRetries: 2, retryDelayMs: 1000 }),
    );

    act(() => latest().open());
    act(() => {
      latest().drop();
      vi.advanceTimersByTime(1000);
    });
    act(() => {
      latest().drop();
      vi.advanceTimersByTime(2000);
    });
    act(() => latest().drop());

    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    expect(result.current.error).toContain("Connection lost");
    // Naming the last good update is the point: "disconnected" on its own
    // leaves an operator unable to tell a stale page from an idle cluster.
    expect(result.current.error).not.toContain("unknown");
  });

  /** A control plane upgrade outlasts the retry budget; the tab is still on
   *  screen when it comes back. */
  it("keeps trying at the capped delay after reporting the stream lost", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { maxRetries: 1, retryDelayMs: 1000 }),
    );

    act(() => {
      latest().drop();
      vi.advanceTimersByTime(1000);
    });
    act(() => latest().drop());
    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    const before = FakeEventSource.instances.length;

    act(() => void vi.advanceTimersByTime(29_999));
    expect(FakeEventSource.instances).toHaveLength(before);
    act(() => void vi.advanceTimersByTime(1));
    expect(FakeEventSource.instances).toHaveLength(before + 1);

    // The attempt does not flicker the badge to "connecting".
    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    expect(result.current.error).toContain("Connection lost");

    // Still down: it says so again and waits the same capped delay.
    act(() => latest().drop());
    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    act(() => void vi.advanceTimersByTime(30_000));
    expect(FakeEventSource.instances).toHaveLength(before + 2);

    act(() => latest().open());
    expect(result.current.state).toBe(SSEConnectionState.CONNECTED);
  });

  /** A control plane restarting behind a proxy answers 502/503, which closes
   *  the stream outright instead of leaving it to the browser's retries. */
  it("retries a stream the server closed, once per capped delay", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useSSEConnection("/sse/deployments", vi.fn()));
    const close = () => {
      latest().readyState = FakeEventSource.CLOSED;
      latest().onerror?.();
    };

    act(() => close());
    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    // A second error while the retry is pending does not push it back.
    act(() => void vi.advanceTimersByTime(20_000));
    act(() => close());
    act(() => void vi.advanceTimersByTime(9_999));
    expect(FakeEventSource.instances).toHaveLength(1);
    act(() => void vi.advanceTimersByTime(1));
    expect(FakeEventSource.instances).toHaveLength(2);
    // The attempt does not flicker the badge to "connecting".
    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);

    act(() => latest().open());
    expect(result.current.state).toBe(SSEConnectionState.CONNECTED);
  });

  it("does not retry a closed stream from a hidden tab", () => {
    vi.useFakeTimers();
    let visibility: DocumentVisibilityState = "visible";
    vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
    renderHook(() => useSSEConnection("/sse/deployments", vi.fn()));
    act(() => {
      latest().readyState = FakeEventSource.CLOSED;
      latest().onerror?.();
    });

    visibility = "hidden";
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    act(() => void vi.advanceTimersByTime(60_000));

    expect(FakeEventSource.instances).toHaveLength(1);
    vi.restoreAllMocks();
  });

  it("leaves no slow retry behind when the page is left", () => {
    vi.useFakeTimers();
    const { unmount } = renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { maxRetries: 0, retryDelayMs: 1000 }),
    );

    act(() => latest().drop());
    unmount();
    act(() => void vi.advanceTimersByTime(60_000));

    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it("says the last update is unknown when the stream never opened at all", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { maxRetries: 1, retryDelayMs: 1000 }),
    );

    act(() => {
      latest().drop();
      vi.advanceTimersByTime(1000);
    });
    act(() => latest().drop());

    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    expect(result.current.error).toContain("unknown");
  });

  /** A stream we closed ourselves reports an error on the way out. Treating
   *  that as a drop would reopen a connection the page just abandoned. */
  it("does not reconnect a stream that was closed on purpose", () => {
    vi.useFakeTimers();
    renderHook(() => useSSEConnection("/sse/deployments", vi.fn(), { retryDelayMs: 1000 }));

    act(() => {
      const es = latest();
      es.close();
      es.onerror?.();
      vi.advanceTimersByTime(10_000);
    });

    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it("closes the stream on unmount and stops delivering events", () => {
    const onMessage = vi.fn();
    const { unmount } = renderHook(() => useSSEConnection("/sse/deployments", onMessage));
    const es = latest();

    act(() => es.open());
    unmount();

    expect(es.closed).toBe(true);
    es.emit("event", JSON.stringify({ type: "ignored" }));
    expect(onMessage).not.toHaveBeenCalled();
  });

  /** Leaving a reconnect timer armed on an unmounted page opens a connection
   *  nobody is reading, on a route the operator has already left. */
  it("cancels a pending reconnect when the page is left", () => {
    vi.useFakeTimers();
    const { unmount } = renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { retryDelayMs: 1000 }),
    );

    act(() => latest().drop());
    unmount();
    act(() => void vi.advanceTimersByTime(30_000));

    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it("reopens against the new url when the page switches streams", () => {
    const { rerender } = renderHook(
      ({ url }: { url: string }) => useSSEConnection(url, vi.fn()),
      { initialProps: { url: "/sse/logs/one" } },
    );
    const first = latest();

    rerender({ url: "/sse/logs/two" });

    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(latest().url).toBe("/sse/logs/two");
  });

  /** A browser closes an SSE stream itself, and does not retry, when the
   *  response is one it cannot use: a 401 after the session expires, a proxy
   *  error page, the wrong content-type. A dropped connection is different —
   *  it stays CONNECTING and the browser retries on its own. Treating the two
   *  the same left the indicator on "Connecting..." for the life of the page. */
  it("says the server closed the stream rather than sitting on 'connecting'", () => {
    const { result } = renderHook(() => useSSEConnection("/sse/deployments", vi.fn()));

    act(() => {
      const es = latest();
      es.readyState = FakeEventSource.CLOSED;
      es.onerror?.();
    });

    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    expect(result.current.error).toMatch(/refused by the server/i);
  });

  it("names when the stream last worked if it ever did", () => {
    const { result } = renderHook(() => useSSEConnection("/sse/deployments", vi.fn()));

    act(() => void latest().onopen?.());
    act(() => {
      const es = latest();
      es.readyState = FakeEventSource.CLOSED;
      es.onerror?.();
    });

    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    expect(result.current.error).toMatch(/closed by the server/i);
    expect(result.current.error).toMatch(/Last update:/);
  });

  it("does not report a stream this hook closed itself as server-closed", () => {
    // Switching streams closes the old one, which fires `onerror` with a
    // CLOSED readyState. That is our own doing and must not be reported as
    // the server hanging up.
    const { rerender } = renderHook(
      ({ url }: { url: string }) => useSSEConnection(url, vi.fn()),
      { initialProps: { url: "/sse/logs/one" } },
    );
    const first = FakeEventSource.instances[0];

    rerender({ url: "/sse/logs/two" });
    act(() => void first.onerror?.());

    const status = useSSEStore.getState().getConnection("/sse/logs/two");
    expect(status?.state).not.toBe(SSEConnectionState.DISCONNECTED);
  });

  /** The heartbeat exists to notice a browser that slept through a drop. It
   *  must not promote a stream that never opened to "seen just now". */
  it("does not claim a fresh update when the heartbeat fires on a dead stream", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { heartbeatIntervalMs: 15_000 }),
    );

    act(() => void vi.advanceTimersByTime(15_000));

    expect(result.current.last_connected_at).toBeUndefined();
    expect(result.current.state).toBe(SSEConnectionState.RECONNECTING);
  });

  /** The point of the heartbeat: a laptop that slept for minutes leaves the
   *  socket reporting OPEN to a browser that has not yet noticed anything is
   *  wrong. Nothing will ever call `onerror` on its own, so the heartbeat has
   *  to notice the gap in the wall clock itself and force the issue. */
  it("reconnects a stream still reporting OPEN after the clock jumps far past the heartbeat's own schedule", () => {
    vi.useFakeTimers();
    renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { heartbeatIntervalMs: 15_000 }),
    );

    act(() => latest().open());
    expect(FakeEventSource.instances).toHaveLength(1);

    // The machine sleeps for five minutes. No timer fires while it is
    // suspended, so the heartbeat's next tick lands long after it was
    // scheduled for.
    act(() => {
      vi.setSystemTime(new Date(Date.now() + 5 * 60_000));
      vi.advanceTimersByTime(15_000);
    });

    expect(FakeEventSource.instances).toHaveLength(2);
  });

  /** A heartbeat that ticks on schedule — the ordinary case — must not treat
   *  its own normal interval as a sign anything slept. */
  it("does not reconnect a healthy stream just because the heartbeat ticked", () => {
    vi.useFakeTimers();
    renderHook(() =>
      useSSEConnection("/sse/deployments", vi.fn(), { heartbeatIntervalMs: 15_000 }),
    );

    act(() => latest().open());
    act(() => void vi.advanceTimersByTime(15_000));

    expect(FakeEventSource.instances).toHaveLength(1);
  });
});

describe("useSSEConnection, after a failure", () => {
  beforeEach(() => {
    FakeEventSource.instances = [];
    useSSEStore.setState({ connections: new Map() } as never);
    vi.stubGlobal("EventSource", FakeEventSource as never);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("reads again on every reopen after an error, not only when a tab returns", () => {
    vi.useFakeTimers();
    const onResume = vi.fn();
    renderHook(() => useSSEConnection("/sse/x", vi.fn(), { onResume, retryDelayMs: 1000 }));

    act(() => latest().open());
    expect(onResume).not.toHaveBeenCalled();

    act(() => latest().drop());
    act(() => void vi.advanceTimersByTime(1000));
    expect(onResume).not.toHaveBeenCalled();
    act(() => latest().open());
    expect(onResume).toHaveBeenCalledTimes(1);

    // A second drop and recovery reads again; an uneventful open does not.
    act(() => latest().drop());
    act(() => void vi.advanceTimersByTime(1000));
    act(() => latest().open());
    expect(onResume).toHaveBeenCalledTimes(2);
  });

  it("opens one stream, not one per error the browser raises during a single outage", () => {
    vi.useFakeTimers();
    renderHook(() => useSSEConnection("/sse/x", vi.fn(), { retryDelayMs: 1000 }));
    act(() => latest().open());
    const before = FakeEventSource.instances.length;

    act(() => {
      const es = latest();
      es.drop();
      es.drop();
      es.drop();
    });
    act(() => void vi.advanceTimersByTime(30000));

    // The first retry opens one; the rest of the budget is spent on that one.
    const opened = FakeEventSource.instances.slice(before);
    expect(opened.filter((es) => !es.closed)).toHaveLength(1);
    expect(opened.length).toBeLessThanOrEqual(2);
  });

  it("is not held off by the browser's own errors while a retry is waiting", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() =>
      useSSEConnection("/sse/x", vi.fn(), { maxRetries: 2, retryDelayMs: 4000 }),
    );
    act(() => latest().open());
    const first = latest();

    // The browser keeps raising `error` every 3 s for attempts of its own.
    // Each one used to push our 4 s retry back, so it never came.
    act(() => first.drop());
    for (let i = 0; i < 2; i++) {
      act(() => void vi.advanceTimersByTime(3000));
      act(() => first.drop());
    }
    expect(FakeEventSource.instances.length).toBeGreaterThan(1);

    // And the budget runs out: a stream that keeps failing is said to be lost.
    for (let i = 0; i < 6; i++) {
      act(() => void vi.advanceTimersByTime(3000));
      act(() => latest().drop());
    }
    expect(result.current.state).toBe(SSEConnectionState.DISCONNECTED);
    expect(result.current.error).toContain("Connection lost");
  });

  it("answers a resync marker with a re-read instead of delivering it", () => {
    const onResume = vi.fn();
    const onMessage = vi.fn();
    renderHook(() => useSSEConnection("/sse/models", onMessage, { onResume }));
    act(() => latest().open());

    act(() => latest().message(JSON.stringify({ type: "stream.resync", metadata: { dropped: 9 } })));
    expect(onResume).toHaveBeenCalledTimes(1);
    expect(onMessage).not.toHaveBeenCalled();
  });

  it("delivers extra named events, and the server's own error frame but not a connection error", () => {
    const onMessage = vi.fn();
    renderHook(() => useSSEConnection("/sse/metrics", onMessage, { events: ["metrics", "error"] }));
    act(() => latest().open());

    act(() => latest().emit("metrics", '{"nodes":[]}'));
    act(() => latest().emit("error", '{"message":"boom"}'));
    expect(onMessage).toHaveBeenCalledWith("metrics", { nodes: [] });
    expect(onMessage).toHaveBeenCalledWith("error", { message: "boom" });
  });

  it("retries a stream the server refused, which the metrics stream used to give up on", () => {
    vi.useFakeTimers();
    renderHook(() => useSSEConnection("/sse/metrics", vi.fn(), { events: ["metrics"] }));
    act(() => {
      latest().readyState = FakeEventSource.CLOSED;
      latest().onerror?.();
    });
    act(() => void vi.advanceTimersByTime(30000));
    expect(FakeEventSource.instances.length).toBeGreaterThan(1);
  });
});

describe("the named stream hooks", () => {
  beforeEach(() => {
    FakeEventSource.instances = [];
    useSSEStore.setState({ connections: new Map() } as never);
    vi.stubGlobal("EventSource", FakeEventSource as never);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("useEventStream subscribes per resource, so two deployments do not share a stream", () => {
    const onEvent = vi.fn();
    renderHook(() => useEventStream("dep-abc", onEvent));

    expect(latest().url).toBe("/sse/events/dep-abc");
    act(() => latest().emit("event", JSON.stringify({ type: "deployment_stop" })));
    expect(onEvent).toHaveBeenCalledWith("event", { type: "deployment_stop" });
  });
});

/** A browser allows six connections to one host. A stream in every background
 * tab used them all, and then no tab could make a request. */
describe("useSSEConnection, in a tab nobody is looking at", () => {
  let visibility: DocumentVisibilityState = "visible";
  const show = (next: DocumentVisibilityState) =>
    act(() => {
      visibility = next;
      document.dispatchEvent(new Event("visibilitychange"));
    });

  beforeEach(() => {
    visibility = "visible";
    vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
    FakeEventSource.instances = [];
    useSSEStore.setState({ connections: new Map() } as never);
    vi.stubGlobal("EventSource", FakeEventSource as never);
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("closes the stream while hidden, reopens it on return and says so once", () => {
    const onResume = vi.fn();
    renderHook(() => useSSEConnection("/sse/deployments", vi.fn(), { onResume }));
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(onResume).not.toHaveBeenCalled();

    show("hidden");
    expect(latest().closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(1);

    show("visible");
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(latest().closed).toBe(false);
    expect(onResume).toHaveBeenCalledTimes(1);
  });

  it("opens nothing for a tab that starts in the background", () => {
    visibility = "hidden";
    const onResume = vi.fn();
    renderHook(() => useSSEConnection("/sse/deployments", vi.fn(), { onResume }));
    expect(FakeEventSource.instances).toHaveLength(0);
    show("visible");
    expect(FakeEventSource.instances).toHaveLength(1);
    // Nothing was missed: the page read everything when it loaded.
    expect(onResume).not.toHaveBeenCalled();
  });
});
