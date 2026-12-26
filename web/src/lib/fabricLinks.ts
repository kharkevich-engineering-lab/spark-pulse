/** Which cable joins which nodes, and what it carries.
 *
 * The plan names each port's peers by address: one peer is a cable straight to
 * that node, several are a switch. Both PCIe halves of one ConnectX port are
 * interfaces of their own on the same cable, so the lanes between two nodes are
 * one line with their traffic added up.
 */

import type { FabricNode, FabricPlan, FabricTraffic, NodeUsage } from "@/lib/types";

/** Readings older than this many seconds are not what a port is doing now. */
const STALE_SECONDS = 35;

export interface FabricLinkEnd {
  id: string;
  name: string;
  netdevs: string[];
}

export interface FabricLink {
  key: string;
  a: FabricLinkEnd;
  /** Null when the cable goes to a switch. */
  b: FabricLinkEnd | null;
  /** Every port on it has a link. */
  up: boolean;
  /** Every node on it holds the addresses the plan gives it. */
  configured: boolean;
}

const addressOf = (cidr: string) => cidr.split("/")[0];

export function fabricLinks(plan: FabricPlan | undefined, nodes: FabricNode[]): FabricLink[] {
  if (!plan) return [];
  const isUp = (id: string, netdev: string) =>
    nodes.find((n) => n.node_id === id)?.ports.find((p) => p.netdev === netdev)?.is_up ?? false;
  const owner = new Map(
    plan.nodes.flatMap((node) =>
      node.assignments.filter((a) => a.cidr).map((a) => [addressOf(a.cidr), { node, netdev: a.netdev }] as const),
    ),
  );
  const links = new Map<string, FabricLink>();
  for (const node of plan.nodes) {
    for (const port of node.assignments) {
      if (port.peers.length === 0) continue;
      const other = port.peers.length === 1 ? owner.get(port.peers[0].address) : undefined;
      // One peer nobody in the plan owns is not a cable we can draw.
      if (port.peers.length === 1 && !other) continue;
      const key = other ? [node.node_id, other.node.node_id].sort().join("|") : `${node.node_id}|`;
      const link = links.get(key) ?? {
        key,
        a: { id: node.node_id, name: node.name, netdevs: [] },
        b: other ? { id: other.node.node_id, name: other.node.name, netdevs: [] } : null,
        up: true,
        configured: true,
      };
      // Each end adds its own ports when the loop reaches its node.
      const end = link.a.id === node.node_id ? link.a : link.b;
      end?.netdevs.push(port.netdev);
      link.up &&= isUp(node.node_id, port.netdev);
      link.configured &&= node.status === "configured";
      links.set(key, link);
    }
  }
  return [...links.values()];
}

/** What a node's ports carry now, by interface. `undefined` when there is no
 *  fresh reading, `null` when the agent is too old to read the counters. */
export function liveTraffic(usage: NodeUsage | undefined, now: number): Map<string, FabricTraffic> | null | undefined {
  const last = usage?.series[usage.series.length - 1];
  if (!last || now - last.t > STALE_SECONDS) return undefined;
  return last.fabric ? new Map(last.fabric.map((p) => [p.netdev, p])) : null;
}

/** The ports' traffic one way, added up; null when any of it is unknown. */
export function carried(
  traffic: Map<string, FabricTraffic> | null | undefined,
  netdevs: string[],
  way: "tx" | "rx",
): number | null {
  if (!traffic || netdevs.length === 0) return null;
  let sum = 0;
  for (const netdev of netdevs) {
    const rate = traffic.get(netdev)?.[way];
    if (rate == null) return null;
    sum += rate;
  }
  return sum;
}

/** "5.3", "112", "<0.1", or a dash for a rate that is not known. */
export function formatGbps(rate: number | null | undefined, language: string): string {
  if (rate == null) return "—";
  if (rate > 0 && rate < 0.1) return `<${new Intl.NumberFormat(language).format(0.1)}`;
  return new Intl.NumberFormat(language, { maximumFractionDigits: rate < 100 ? 1 : 0 }).format(rate);
}
