import { describe, expect, it } from "vitest";
import { carried, fabricLinks, formatGbps, liveTraffic } from "@/lib/fabricLinks";
import type { FabricNode, FabricPlan, FabricTraffic, NodeUsage } from "@/lib/types";

type Peer = { name: string; address: string };
const port = (netdev: string, ip: string, peers: Peer[]) => ({
  netdev, hca: netdev, cidr: `${ip}/24`, mtu: 9000, current_cidr: "", current_mtu: 0, changes: false, peers,
});
const planned = (id: string, assignments: ReturnType<typeof port>[], status = "configured") => ({
  node_id: id, name: id, status, is_control_plane: false, assignments, reasons: [], netplan: "", netplan_path: "",
});
const plan = (...nodes: ReturnType<typeof planned>[]) => ({ mode: "direct", nodes, problems: [], proposed: [] }) as unknown as FabricPlan;
const node = (id: string, ports: Record<string, boolean>) =>
  ({ node_id: id, ports: Object.entries(ports).map(([netdev, is_up]) => ({ netdev, is_up })) }) as unknown as FabricNode;
const b1 = { name: "b", address: "10.0.1.12" };
const b2 = { name: "b", address: "10.0.2.12" };
const a1 = { name: "a", address: "10.0.1.11" };
const a2 = { name: "a", address: "10.0.2.11" };

describe("fabricLinks", () => {
  const pair = plan(
    planned("a", [port("p1", "10.0.1.11", [b1]), port("p2", "10.0.2.11", [b2])]),
    planned("b", [port("q1", "10.0.1.12", [a1]), port("q2", "10.0.2.12", [a2])], "proposed"),
  );

  it("draws the two halves of one cable as one line", () => {
    const [link, ...rest] = fabricLinks(pair, [node("a", { p1: true, p2: true }), node("b", { q1: true, q2: true })]);
    expect(rest).toEqual([]);
    expect(link.a).toEqual({ id: "a", name: "a", netdevs: ["p1", "p2"] });
    expect(link.b).toEqual({ id: "b", name: "b", netdevs: ["q1", "q2"] });
    expect(link).toMatchObject({ up: true, configured: false });
  });

  it("is down when either end is", () => {
    expect(fabricLinks(pair, [node("a", { p1: true, p2: true }), node("b", { q1: true, q2: false })])[0].up).toBe(false);
  });

  it("draws a node with several peers to a switch, and nothing to a peer nobody owns", () => {
    const many = plan(
      planned("a", [port("p1", "10.0.1.11", [b1, { name: "c", address: "10.0.1.13" }])]),
      planned("d", [port("r1", "10.0.9.1", [{ name: "x", address: "10.0.9.9" }]), port("r2", "10.0.8.1", [])]),
    );
    expect(fabricLinks(many, []).map((l) => [l.a.id, l.b])).toEqual([["a", null]]);
    expect(fabricLinks(undefined, [])).toEqual([]);
  });
});

describe("the traffic", () => {
  const rate = (netdev: string, tx: number | null): FabricTraffic => ({ hca: netdev, netdev, speed: 200, tx, rx: 1 });
  const usage = (fabric: FabricTraffic[] | null) =>
    ({ id: "a", series: [{ t: 100, memory_used: null, memory_total: null, gpus: [], fabric }] }) as unknown as NodeUsage;

  it("tells an old agent from a stale or missing reading", () => {
    expect(liveTraffic(usage(null), 101)).toBeNull();
    expect(liveTraffic(usage([]), 200)).toBeUndefined();
    expect(liveTraffic(undefined, 0)).toBeUndefined();
    expect(liveTraffic(usage([rate("p1", 2)]), 101)?.get("p1")?.tx).toBe(2);
  });

  it("adds the ports up, and does not add up what it does not know", () => {
    const live = liveTraffic(usage([rate("p1", 2), rate("p2", 3), rate("p3", null)]), 101);
    expect(carried(live, ["p1", "p2"], "tx")).toBe(5);
    expect(carried(live, ["p1", "p3"], "tx")).toBeNull();
    expect(carried(live, ["p1", "p9"], "tx")).toBeNull();
    expect(carried(live, [], "tx")).toBeNull();
    expect(carried(null, ["p1"], "tx")).toBeNull();
  });

  it("prints a trickle as a trickle, never as none", () => {
    expect([0, 0.004, 5.28, 112.4, null].map((r) => formatGbps(r, "en"))).toEqual(["0", "<0.1", "5.3", "112", "—"]);
  });
});
