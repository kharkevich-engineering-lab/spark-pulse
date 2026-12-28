/** What the health sweep found on a node, kept current by the stream.
 *
 * The sweep runs every few minutes and says so on `/sse/events/deployments`
 * only when what it found changed, so the page reads the answer once and again
 * on a `node_health` frame for its node, with no poll of its own.
 *
 * That stream is also the one `useDeployments` reads, so nothing here opens a
 * connection: a page hands the deployments hook's `nodeHealth` feed on.
 */

import { useCallback, useEffect, useMemo, useRef } from "react";
import { fetchNodeHealth } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import type { NodeHealth } from "@/lib/types";

/** The ids of the nodes whose health changed, handed on from a stream some
 * other hook already holds open; `null` when any of them may have. */
export interface NodeHealthFeed {
  subscribe: (listener: (nodeId: string | null) => void) => () => void;
}

/** A feed and the way to push into it: what `useDeployments` owns. */
export function useNodeHealthFeed(): { feed: NodeHealthFeed; publish: (nodeId: string | null) => void } {
  const listeners = useRef(new Set<(nodeId: string | null) => void>());
  return useMemo(
    () => ({
      feed: {
        subscribe: (listener) => {
          listeners.current.add(listener);
          return () => {
            listeners.current.delete(listener);
          };
        },
      },
      publish: (nodeId) => listeners.current.forEach((listener) => listener(nodeId)),
    }),
    [],
  );
}

/** The `resource` of a `node_health` frame, or null for any other payload. */
export function nodeHealthFrame(payload: unknown): string | null {
  if (!payload || typeof payload !== "object") return null;
  const frame = payload as { type?: string; resource?: string };
  return frame.type === "node_health" && frame.resource ? frame.resource : null;
}

function useHealthRead(id: string) {
  const read = useCallback(() => fetchNodeHealth(id), [id]);
  const { data, loading, refetch } = useQuery<NodeHealth>(read); // silent-read: no chip is the unknown state: the page shows its own reads' failures
  const onChange = useCallback(
    (nodeId: string | null) => {
      if (nodeId === null || nodeId === id) void refetch();
    },
    [id, refetch],
  );
  // A node's reading carries its id, so a page that moves to another node never
  // shows the last one's findings under the new heading.
  const health = data && data.node_id === id ? data : null;
  return { health, loading: loading && health === null, refetch, onChange };
}

/** One node's health, over the feed the page's `useDeployments` publishes. */
export function useSharedNodeHealth(
  id: string,
  feed: NodeHealthFeed,
): { health: NodeHealth | null; loading: boolean; refetch: () => void } {
  const { health, loading, refetch, onChange } = useHealthRead(id);
  useEffect(() => feed.subscribe(onChange), [feed, onChange]);
  return { health, loading, refetch };
}

export default useSharedNodeHealth;
