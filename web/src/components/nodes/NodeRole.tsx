/** The role chip: `gpu`, `control-only`, `control + gpu`. */

import { useT } from "@/lib/i18n";
import { nodeRole, type NodeRoleKind } from "@/lib/nodeRole";
import type { ClusterNode } from "@/lib/types";

const LABEL: Record<NodeRoleKind, string> = {
  gpu: "nodeRole.gpu",
  control_only: "nodeRole.controlOnly",
  control_gpu: "nodeRole.controlGpu",
  unschedulable: "nodeRole.unschedulable",
};

export default function NodeRole({ node }: { node: Pick<ClusterNode, "schedulable" | "is_control_plane" | "id"> }) {
  const t = useT();
  const role = nodeRole(node);
  return (
    <span
      data-testid={`node-role-${node.id}`}
      data-role={role}
      className="inline-block whitespace-nowrap rounded-full border border-line px-1.5 py-px text-[11px] text-muted"
    >
      {t(LABEL[role])}
    </span>
  );
}
