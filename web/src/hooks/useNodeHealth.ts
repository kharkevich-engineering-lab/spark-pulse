/** What the health sweep found on a node, kept current by the stream.
 *
 * The sweep runs every few minutes and says so on `/sse/events/deployments`
 * only when what it found changed, so the page reads the answer once and again
 * on a `node_health` frame for its node, with no poll of its own.
 */

import { useCallback } from "react";
import { fetchNodeHealth } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import { useSSEConnection } from "@/hooks/useSSEConnection";
import type { NodeHealth } from "@/lib/types";

/** Calls `onChange` with the node id each time the sweep reports a change. */
export function useNodeHealthChanged(onChange: (nodeId: string) => void): void {
  const onMessage = useCallback(
    (_event: string, payload: unknown) => {
      if (!payload || typeof payload !== "object") return;
      const frame = payload as { type?: string; resource?: string };
      if (frame.type === "node_health" && frame.resource) onChange(frame.resource);
    },
    [onChange],
  );
  useSSEConnection("/sse/events/deployments", onMessage);
}

export function useNodeHealth(id: string): { health: NodeHealth | null; refetch: () => void } {
  const read = useCallback(() => fetchNodeHealth(id), [id]);
  const { data, refetch } = useQuery<NodeHealth>(read);
  useNodeHealthChanged(
    useCallback(
      (nodeId: string) => {
        if (nodeId === id) refetch();
      },
      [id, refetch],
    ),
  );
  // A node's reading carries its id, so a page that moves to another node never
  // shows the last one's findings under the new heading.
  return { health: data && data.node_id === id ? data : null, refetch };
}

export default useNodeHealth;
