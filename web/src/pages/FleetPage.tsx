/** Nodes: every machine, what it is doing, and the cables between them.
 *
 * One full-width table of nodes with their live memory, GPU and agent; a
 * node's name opens its own page (`/cluster/:id`) with its stats, history,
 * GPU processes, fabric ports and the doctor. Monitoring used to be a page of
 * its own describing the same machines a second time, and the two disagreed
 * (a node "Unknown" on one and "Healthy" on the other); `/monitoring` now
 * opens this page.
 */

import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { KeyRound, Plus } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { fetchNodes } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import { useNodeStats } from "@/hooks/useNodeStats";
import StatsStreamNote from "@/components/StatsStreamNote";
import { isLiveRun, useDeployments } from "@/hooks/useDeployments";
import { memoryLayout, runColors, type MemoryLayout } from "@/lib/memoryLayout";
import type { ClusterNode } from "@/lib/types";
import { Button, ErrorLine, PageHeader } from "@/ui";
import NodeRegistry from "@/components/NodeRegistry";
import NetworkDiscovery from "@/components/NetworkDiscovery";
import FabricCard from "@/components/FabricCard";

export default function FleetPage() {
  const { t, plural } = useI18n();
  const { data: nodes } = useQuery<ClusterNode[]>(fetchNodes); // silent-read: the counts in the header drop out; the node list below reads the same request and says why
  const stats = useNodeStats();
  const { deployments, nodeHealth } = useDeployments();
  const [addOpen, setAddOpen] = useState(false);
  const [joinOpen, setJoinOpen] = useState(false);

  const live = useMemo(() => (deployments ?? []).filter(isLiveRun), [deployments]);
  const layouts = useMemo(() => {
    const colors = runColors(live);
    const out: Record<string, MemoryLayout | null> = {};
    for (const s of stats.nodes) out[s.id] = memoryLayout(s, live, colors);
    return out;
  }, [stats.nodes, live]);

  const healthy = (nodes ?? []).filter((n) => n.state === "healthy").length;
  // A node awaiting approval is not part of the fleet yet.
  const admitted = (nodes ?? []).filter((n) => n.state !== "awaiting_approval").length;
  return (
    <div className="space-y-3">
      <PageHeader
        eyebrow={t("nav.nodes")}
        title={t("cluster.heading")}
        description={
          <>
            {nodes && (
              <>
                {plural("fleet.nodes", admitted)} · {t("nodesPage.healthy", { count: healthy })} ·{" "}
              </>
            )}
            {t("fleet.runsPrefix")} <Link to="/jobs">{t("nav.runs")}</Link>
          </>
        }
        actions={
          <>
            <Button icon={KeyRound} onClick={() => setJoinOpen(true)}>
              {t("nodes.join.action")}
            </Button>
            <Button variant="primary" icon={Plus} onClick={() => setAddOpen(true)}>
              {t("nodes.addNode")}
            </Button>
          </>
        }
      />

      <ErrorLine>{stats.error}</ErrorLine>
      <StatsStreamNote stats={stats} />

      <NodeRegistry
        addOpen={addOpen}
        onAddOpenChange={setAddOpen}
        joinOpen={joinOpen}
        onJoinOpenChange={setJoinOpen}
        stats={stats.nodes}
        layouts={layouts}
        nodeHealth={nodeHealth}
      />

      <FabricCard />

      {/* How a machine not yet registered is found: last, and folded. */}
      <NetworkDiscovery />
    </div>
  );
}
