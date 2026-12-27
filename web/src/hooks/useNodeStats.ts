/** Every node's own stats: one read of `/api/memory`, then the metrics stream.
 *
 * The overview's node cards and the Nodes page read the latest answer here;
 * `useUsageHistory` reads the hour the control plane keeps.
 *
 * The stream is the shared `useSSEConnection`, so a refused or dropped
 * connection is retried and an error frame from the server is kept. A reading
 * with no frame behind it for `STALE_AFTER_MS` is flagged `stale` rather than
 * left looking current: the server sends one every 5 s.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { fetchMemory } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import { useSSEConnection } from "@/hooks/useSSEConnection";
import { SSEConnectionState } from "@/lib/operations";
import type { MemoryResponse, NodeStats } from "@/lib/types";

/** How long a reading may go without a frame before it is called stale. */
export const STALE_AFTER_MS = 15000;

/** `error` here is the server's own frame; `metrics` is the reading. */
const STREAM_EVENTS = ["metrics", "error"] as const;

export interface UseNodeStatsResult {
  nodes: NodeStats[];
  loading: boolean;
  /** Why there is nothing to show. Not set once there is a reading. */
  error: string | null;
  /** The readings on screen are old: no frame for about 15 s. */
  stale: boolean;
  /** Why the stream is not delivering (a refused connection, an error frame),
   *  while the last readings stay on screen. */
  streamError: string | null;
  /** Ask every node again, now — after a kill, say — rather than at the next frame. */
  refresh: () => void;
}

export function useNodeStats(): UseNodeStatsResult {
  const { data, loading, error } = useQuery(fetchMemory);
  const [live, setLive] = useState<MemoryResponse | null>(null);
  const [stale, setStale] = useState(false);
  const [frameError, setFrameError] = useState<string | null>(null);

  /** Counts every reading that took over the screen and every refresh that
   *  started, so an answer that lost the race to a newer one is dropped. */
  const latest = useRef(0);
  const staleTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  /** A reading just arrived: the clock starts again. */
  const fresh = useCallback(() => {
    setStale(false);
    if (staleTimer.current) clearTimeout(staleTimer.current);
    staleTimer.current = setTimeout(() => setStale(true), STALE_AFTER_MS);
  }, []);
  useEffect(() => {
    fresh();
    return () => {
      if (staleTimer.current) clearTimeout(staleTimer.current);
    };
  }, [fresh]);

  const onFrame = useCallback(
    (event: string, payload: unknown) => {
      if (event === "error") {
        const message = (payload as { message?: string } | null)?.message;
        setFrameError(message || String(payload));
        return;
      }
      if (event !== "metrics") return;
      latest.current += 1;
      setFrameError(null);
      setLive(payload as MemoryResponse);
      fresh();
    },
    [fresh],
  );

  /** Ask every node again. The answer replaces the reading on screen when it
   *  lands; until then the last one stays. Dropping `live` first showed the
   *  reading from page mount, and the history chart took that for a new sample. */
  const read = useCallback(() => {
    const mine = ++latest.current;
    fetchMemory()
      .then((r) => {
        if (mine === latest.current) {
          setLive(r);
          fresh();
        }
      })
      .catch(() => {});
  }, [fresh]);

  // Frames sent while the stream was down are gone, so read once on reopening.
  const connection = useSSEConnection("/sse/metrics", onFrame, {
    events: STREAM_EVENTS,
    onResume: read,
  });

  const connectionError =
    connection.state === SSEConnectionState.DISCONNECTED || connection.state === SSEConnectionState.RECONNECTING
      ? (connection.error ?? null)
      : null;

  const current = live ?? data;
  return {
    nodes: current?.nodes ?? [],
    loading: loading && !current,
    error: current ? null : error,
    stale,
    streamError: frameError ?? (stale ? connectionError : null),
    refresh: read,
  };
}

export default useNodeStats;
