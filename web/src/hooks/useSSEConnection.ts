import { useEffect, useRef, useCallback, useMemo } from "react";
import {
  SSEConnectionState,
  type SSEConnectionStatus,
} from "@/lib/operations";
import { useSSEStore } from "@/lib/operationStore";
import { usePageVisible } from "@/hooks/usePageVisible";

interface UseSSEConnectionOptions {
  maxRetries?: number;
  retryDelayMs?: number;
  heartbeatIntervalMs?: number;
  /** The tab is visible again and the stream is being reopened. Frames sent
   *  while it was hidden are not replayed, so read again what they drive. */
  onResume?: () => void;
  /** Further named `event:` frames to deliver, beyond the ones every stream
   *  here uses. A frame named `error` is the server's own, never the
   *  connection failing. Give a stable array (a module constant). */
  events?: readonly string[];
}

/** What the server sends when this subscriber fell behind and events were
 *  dropped. It is not an event: the hook answers it with `onResume`, as for a
 *  stream that was down, because the page has to read again what it missed. */
const RESYNC_TYPE = "stream.resync";

const DEFAULT_OPTIONS: Required<Omit<UseSSEConnectionOptions, "onResume" | "events">> = {
  maxRetries: 5,
  retryDelayMs: 1000,
  heartbeatIntervalMs: 15000,
};

/** The longest wait between reconnects, however many have failed. */
const MAX_RETRY_DELAY_MS = 30000;

/**
 * SSE Connection Hook (AF-3)
 *
 * Manages EventSource connections with automatic reconnection,
 * exponential backoff, and browser sleep/wake handling. The connection is
 * closed while the tab is hidden (see `usePageVisible`).
 *
 * Usage:
 * ```ts
 * const handleHealthEvent = useCallback((event: string, data: unknown) => {
 *   console.log(event, data);
 * }, []);
 *
 * const status = useSSEConnection("/sse/health", handleHealthEvent);
 *
 * if (status.state === SSEConnectionState.CONNECTED) {
 *   // Real-time updates active
 * }
 * ```
 */
export function useSSEConnection(
  url: string,
  onMessage: (event: string, data: unknown) => void,
  options: UseSSEConnectionOptions = {}
): SSEConnectionStatus {
  const mergedOptions = useMemo(
    () => ({ ...DEFAULT_OPTIONS, ...options }),
    [options.maxRetries, options.retryDelayMs, options.heartbeatIntervalMs]
  );
  const esRef = useRef<EventSource | null>(null);
  const retryCountRef = useRef(0);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const heartbeatRef = useRef<ReturnType<typeof setInterval> | null>(null);
  /** When the heartbeat interval last actually fired. Not "when the server
   *  last spoke" — a quiet stream is not a dead one — but "when this timer
   *  was last given a turn on the event loop at all". */
  const lastHeartbeatTickRef = useRef<number>(Date.now());
  /** Whether the most recent close was ours rather than the server's. */
  const intentionalCloseRef = useRef(false);
  const isMountedRef = useRef(true);
  const lastConnectedRef = useRef<string | undefined>(undefined);
  /** `connect`, kept current for the heartbeat's own closure so starting it
   *  does not have to depend on — and thereby be redefined by — `connect`. */
  const connectRef = useRef<() => void>(() => {});
  /** Set while a capped retry after giving up is under way, so the indicator
   *  keeps saying disconnected instead of flickering to "connecting". */
  const slowRetryRef = useRef(false);
  /** An error broke the stream since it last opened, so frames may have been
   *  lost: the next open reads again, not only a tab coming back to view. */
  const resyncOnOpenRef = useRef(false);

  const connectionStatus = useSSEStore((s) => s.getConnection(url));
  const updateConnection = useSSEStore((s) => s.updateConnection);

  const stableOnMessage = useRef(onMessage);
  const stableOnResume = useRef(options.onResume);
  const extraEvents = useRef(options.events);
  useEffect(() => {
    stableOnMessage.current = onMessage;
    stableOnResume.current = options.onResume;
    extraEvents.current = options.events;
  }, [onMessage, options.onResume, options.events]);

  const visible = usePageVisible();
  /** Whether this hook has had a stream open, so a tab that starts in the
   *  background does not read everything twice when it is first looked at. */
  const openedRef = useRef(false);

  const clearHeartbeat = useCallback(() => {
    if (heartbeatRef.current) {
      clearInterval(heartbeatRef.current);
      heartbeatRef.current = null;
    }
  }, []);

  /** Starts once the stream is actually open, and stops as soon as it is not.
   *
   *  The check is not "has a message arrived lately" — a quiet deployment
   *  stream can go minutes between real events — it is "did this timer fire
   *  on schedule". Suspending a laptop pauses its whole JS event loop, timers
   *  included; on wake, a repeating timer fires far later than the interval
   *  it was given, which a machine that never slept does not do. That gap is
   *  treated as a sleep/wake, and a socket the browser still calls OPEN is
   *  forced to reconnect, because the wake can leave it dead on the far end
   *  without ever raising `onerror`.
   */
  const startHeartbeat = useCallback(() => {
    clearHeartbeat();
    lastHeartbeatTickRef.current = Date.now();
    heartbeatRef.current = setInterval(() => {
      if (!isMountedRef.current) return;
      const now = Date.now();
      const elapsed = now - lastHeartbeatTickRef.current;
      lastHeartbeatTickRef.current = now;
      if (
        elapsed > mergedOptions.heartbeatIntervalMs * 2 &&
        esRef.current?.readyState === EventSource.OPEN
      ) {
        connectRef.current();
      }
    }, mergedOptions.heartbeatIntervalMs);
  }, [clearHeartbeat, mergedOptions.heartbeatIntervalMs]);

  /** The retry after the budget is spent: the capped delay, once. A timer
   *  already pending is left alone, or the browser's own error events would
   *  keep pushing it back. */
  const scheduleSlowRetry = useCallback(() => {
    if (!isMountedRef.current || reconnectTimerRef.current) return;
    reconnectTimerRef.current = setTimeout(() => {
      reconnectTimerRef.current = null;
      slowRetryRef.current = true;
      connectRef.current();
    }, MAX_RETRY_DELAY_MS);
  }, []);

  const scheduleReconnect = useCallback(
    (attempt: number) => {
      // One pending retry at a time, and a pending one is left alone. The
      // browser raises `error` again every few seconds for attempts of its
      // own; re-arming the timer on each pushed the retry back every time, so
      // the budget never ran out and the stream never said it was lost. Only
      // `connect()` cancels the timer, because that is the retry itself.
      if (!isMountedRef.current || reconnectTimerRef.current) return;

      const delay = Math.min(
        mergedOptions.retryDelayMs * Math.pow(2, attempt - 1),
        MAX_RETRY_DELAY_MS
      );

      updateConnection(url, {
        state: SSEConnectionState.RECONNECTING,
        reconnect_attempts: attempt,
        error: `Reconnecting... (${attempt}/${mergedOptions.maxRetries})`,
      });

      reconnectTimerRef.current = setTimeout(() => {
        reconnectTimerRef.current = null;
        retryCountRef.current = attempt;
        connect();
      }, delay);
    },
    [url, mergedOptions, updateConnection]
  );

  const connect = useCallback(() => {
    if (!isMountedRef.current) return;

    // Whatever opens now is the retry; one still waiting would open a second.
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }

    // A reconnect leaves the previous connection's heartbeat with nothing to
    // watch; `onopen` below starts a fresh one once this attempt succeeds.
    clearHeartbeat();

    // Close existing connection. Flagged, so the `onerror` this provokes is
    // not mistaken for the server hanging up on us.
    if (esRef.current) {
      intentionalCloseRef.current = true;
      esRef.current.close();
    }

    const es = new EventSource(url);
    esRef.current = es;
    intentionalCloseRef.current = false;

    if (!slowRetryRef.current) {
      updateConnection(url, {
        state: SSEConnectionState.RECONNECTING,
        reconnect_attempts: retryCountRef.current,
        error: `Connecting... (${retryCountRef.current}/${mergedOptions.maxRetries})`,
      });
    }

    es.onopen = () => {
      if (!isMountedRef.current) return;

      slowRetryRef.current = false;
      lastConnectedRef.current = new Date().toISOString();
      updateConnection(url, {
        state: SSEConnectionState.CONNECTED,
        reconnect_attempts: 0,
        last_connected_at: lastConnectedRef.current,
        error: undefined,
      });
      retryCountRef.current = 0;
      startHeartbeat();
      if (resyncOnOpenRef.current) {
        resyncOnOpenRef.current = false;
        stableOnResume.current?.();
      }
    };

    /** Parse a frame and hand it on; a resync marker is answered here. */
    const deliver = (name: string, raw: string) => {
      let data: unknown = raw;
      try {
        data = JSON.parse(raw);
      } catch {
        // Not JSON: handed on as text.
      }
      if ((data as { type?: unknown } | null)?.type === RESYNC_TYPE) {
        stableOnResume.current?.();
        return;
      }
      stableOnMessage.current(name, data);
    };

    es.onmessage = (event: MessageEvent) => {
      if (!isMountedRef.current) return;
      deliver("message", event.data);
    };

    // Listen for specific event types
    const named = new Set(["health", "event", "log", ...(extraEvents.current ?? [])]);
    for (const name of named) {
      es.addEventListener(name, (e: MessageEvent) => {
        if (!isMountedRef.current) return;
        // `error` is also what the browser raises for a failed connection,
        // which carries no data: only the server's own frame is a message.
        if (name === "error" && typeof e.data !== "string") return;
        deliver(name, e.data);
      });
    }

    es.onerror = () => {
      if (!isMountedRef.current) return;

      // Whatever this stream was doing, it is not OPEN any more — nothing
      // left for the wake heartbeat to watch until a future `onopen` starts
      // it again.
      clearHeartbeat();
      resyncOnOpenRef.current = true;

      if (es.readyState === EventSource.CLOSED) {
        if (intentionalCloseRef.current) return;
        // The browser closed the stream itself and will not retry. That is
        // what it does for a response it cannot use — a 401 once the session
        // expires, a proxy error page, the wrong content-type — as opposed to
        // a dropped connection, which leaves it CONNECTING and retrying.
        //
        // Returning here treated the two as the same thing, so the indicator
        // sat on "Connecting..." for the rest of the page's life and the
        // operator watched a spinner instead of being told the stream was
        // dead.
        updateConnection(url, {
          state: SSEConnectionState.DISCONNECTED,
          error: lastConnectedRef.current
            ? `Connection closed by the server. Last update: ${new Date(lastConnectedRef.current).toLocaleTimeString()}`
            : "Connection refused by the server.",
        });
        // A control plane restarting behind a proxy answers with an error
        // page, which closes the stream the same way; a 401 does too and
        // cannot be told apart, and a retry every 30 s costs nothing.
        scheduleSlowRetry();
        return;
      }

      // Connection error - attempt reconnect
      if (retryCountRef.current < mergedOptions.maxRetries) {
        scheduleReconnect(retryCountRef.current + 1);
      } else {
        updateConnection(url, {
          state: SSEConnectionState.DISCONNECTED,
          error: `Connection lost. Last update: ${lastConnectedRef.current ? new Date(lastConnectedRef.current).toLocaleTimeString() : "unknown"}`,
        });
        // The retries it had are spent and the indicator says so, but a
        // control plane that is restarting comes back after them. Keep trying
        // at the capped delay rather than leave a visible tab dead for good.
        scheduleSlowRetry();
      }
    };
  }, [url, mergedOptions, updateConnection, clearHeartbeat, startHeartbeat, scheduleSlowRetry]);

  useEffect(() => {
    connectRef.current = connect;
  }, [connect]);

  useEffect(() => {
    if (!visible) {
      updateConnection(url, { state: SSEConnectionState.DISCONNECTED, reconnect_attempts: 0 });
      return;
    }
    isMountedRef.current = true;
    // A page coming back starts afresh: the retries it had used up belong to
    // the connection that was closed.
    retryCountRef.current = 0;
    slowRetryRef.current = false;
    resyncOnOpenRef.current = false;
    connect();
    if (openedRef.current) stableOnResume.current?.();
    openedRef.current = true;

    return () => {
      isMountedRef.current = false;
      if (esRef.current) {
        intentionalCloseRef.current = true;
        esRef.current.close();
        esRef.current = null;
      }
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      clearHeartbeat();
    };
  }, [url, connect, visible, updateConnection]);

  // Return current status or defaults
  return (
    connectionStatus ?? {
      state: SSEConnectionState.DISCONNECTED,
      reconnect_attempts: 0,
    }
  );
}

/**
 * Hook for connecting to a deployment event SSE stream.
 *
 * Usage:
 * ```ts
 * const handleEvent = useCallback((event: string, data: unknown) => {
 *   if (event === "event") {
 *     addEvent(data as DeploymentEvent);
 *   }
 * }, []);
 *
 * const eventStatus = useEventStream("my-cluster", handleEvent);
 * ```
 */
export function useEventStream(
  resource: string,
  onEventUpdate: (event: string, data: unknown) => void
): SSEConnectionStatus {
  return useSSEConnection(
    `/sse/events/${resource}`,
    onEventUpdate,
    { maxRetries: 5, retryDelayMs: 1000 }
  );
}
