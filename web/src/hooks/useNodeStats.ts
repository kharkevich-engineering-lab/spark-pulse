/** Every node's own stats: one read of `/api/memory`, then the metrics stream.
 *
 * The overview's node cards and the Nodes page read the latest answer here;
 * `useGpuHistory` keeps the readings that went past.
 */

import { useEffect, useState } from "react";
import { connectMetricsStream, fetchMemory } from "@/lib/api";
import { usePageVisible } from "@/hooks/usePageVisible";
import { useQuery } from "@/hooks/useQuery";
import type { MemoryResponse, NodeStats } from "@/lib/types";

export interface UseNodeStatsResult {
  nodes: NodeStats[];
  loading: boolean;
  error: string | null;
  /** Ask every node again, now — after a kill, say — rather than at the next frame. */
  refresh: () => void;
}

export function useNodeStats(): UseNodeStatsResult {
  const { data, loading, error } = useQuery(fetchMemory);
  const [live, setLive] = useState<MemoryResponse | null>(null);

  const visible = usePageVisible();

  useEffect(() => {
    if (!visible) return;
    return connectMetricsStream((event, payload) => {
      if (event === "metrics") setLive(payload as MemoryResponse);
    });
  }, [visible]);

  const current = live ?? data;
  return {
    nodes: current?.nodes ?? [],
    loading: loading && !current,
    error: current ? null : error,
    // The answer replaces the reading on screen when it lands; until then
    // the last one stays. Dropping `live` first showed the reading from page
    // mount, and the history chart took that for a new sample.
    refresh: () => {
      fetchMemory()
        .then(setLive)
        .catch(() => {});
    },
  };
}

export default useNodeStats;
