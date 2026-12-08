/** What a node is for: derived from `schedulable` and `is_control_plane`.
 *
 * `schedulable` is absent from a control plane older than the field, and an
 * absent flag means schedulable: that is what every node was before it. */

import type { ClusterNode } from "@/lib/types";

export type NodeRoleKind = "gpu" | "control_only" | "control_gpu" | "unschedulable";

export function isSchedulable(node: Pick<ClusterNode, "schedulable"> & { state?: string }): boolean {
  return node.schedulable !== false && node.state !== "awaiting_approval";
}

export function nodeRole(node: Pick<ClusterNode, "schedulable" | "is_control_plane">): NodeRoleKind {
  const schedulable = isSchedulable(node);
  if (node.is_control_plane) return schedulable ? "control_gpu" : "control_only";
  return schedulable ? "gpu" : "unschedulable";
}
