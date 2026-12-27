/** One plain sentence on a serving run's page when a single CPU core, not the
 *  GPU, looks like what the node is waiting on. Information, not a finding: it
 *  appears only while the readings of the last minute all agree, and says
 *  nothing when any of them is missing. */

import { useCallback } from "react";
import { fetchNodes } from "@/lib/api";
import { coreIsTheBottleneck, WINDOW_SECONDS } from "@/lib/cpuBound";
import { useT } from "@/lib/i18n";
import { useQuery } from "@/hooks/useQuery";
import { useUsageHistory } from "@/hooks/useUsageHistory";
import type { ClusterNode, Deployment } from "@/lib/types";

/** The registry's nodes a run's ranks sit on. A rank with no address is on the
 *  control node. */
export function nodesOf(run: Deployment, nodes: ClusterNode[]): ClusterNode[] {
  const addresses = run.ranks?.length ? run.ranks.map((r) => r.node) : run.nodes?.length ? run.nodes : [""];
  const found = addresses.flatMap((a) => {
    const node = a ? nodes.find((n) => n.address === a) : nodes.find((n) => n.is_control_plane);
    return node ? [node] : [];
  });
  return [...new Map(found.map((n) => [n.id, n])).values()];
}

export default function CpuBoundNote({ run }: { run: Deployment }) {
  const t = useT();
  const serving = run.status === "running" && (run.phase === undefined || run.phase === "running");
  const read = useCallback((signal?: AbortSignal) => (serving ? fetchNodes(signal) : Promise.resolve([])), [serving]);
  const { data: nodes } = useQuery(read);
  // Two minutes reach back past the minute that is judged.
  const usage = useUsageHistory(WINDOW_SECONDS * 2);
  if (!serving || !nodes) return null;
  const bound = nodesOf(run, nodes).find((n) => coreIsTheBottleneck(usage.nodes.get(n.id), usage.now));
  if (!bound) return null;
  return (
    <p className="text-[12.5px] text-muted" data-testid="cpu-bound-note">
      {t("nodesPage.cpuBoundNote", { node: bound.name || bound.address })}
    </p>
  );
}
