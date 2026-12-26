import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { FabricLinks } from "@/components/FabricLinks";
import { NodeFabricPorts } from "@/components/FabricCard";
import type { FabricLink } from "@/lib/fabricLinks";
import type { FabricNode, FabricTraffic, NodeUsage } from "@/lib/types";

const usage = (id: string, fabric: FabricTraffic[] | null): NodeUsage => ({
  id, available: true, reason: null, detail: null,
  series: [{ t: 100, memory_used: null, memory_total: null, gpus: [], fabric }],
});
const rate = (netdev: string, tx: number | null, rx: number | null): FabricTraffic => ({ hca: netdev, netdev, speed: 200, tx, rx });
const link = (over: Partial<FabricLink> = {}): FabricLink => ({
  key: "a|b", up: true, configured: true,
  a: { id: "a", name: "spark-a", netdevs: ["p1"] },
  b: { id: "b", name: "spark-b", netdevs: ["q1"] },
  ...over,
});

describe("FabricLinks", () => {
  it("says what each end sends the other, from whichever end answered", () => {
    render(<FabricLinks links={[link()]} usage={new Map([["b", usage("b", [rate("q1", 4, 5.3)])]])} now={101} />);
    expect(screen.getByLabelText("spark-a to spark-b: 5.3 Gbit/s")).toBeInTheDocument();
    expect(screen.getByLabelText("spark-b to spark-a: 4 Gbit/s")).toBeInTheDocument();
    expect(screen.getByText("Link up")).toBeInTheDocument();
  });

  it("names the switch, a link that is down and one not configured yet", () => {
    render(
      <FabricLinks
        links={[link({ key: "a|", b: null }), link({ key: "x", up: false }), link({ key: "y", configured: false })]}
        usage={new Map([["a", usage("a", [rate("p1", 7, 8)])]])}
        now={101}
      />,
    );
    expect(screen.getByLabelText("Switch to spark-a: 8 Gbit/s")).toBeInTheDocument();
    expect(screen.getByText("No link")).toBeInTheDocument();
    expect(screen.getByText("Proposed")).toBeInTheDocument();
  });

  it("draws nothing without a cable", () => {
    const { container } = render(<FabricLinks links={[]} usage={new Map()} now={0} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("NodeFabricPorts traffic", () => {
  const node = {
    node_id: "a", name: "a", reported: true,
    ports: [{ hca: "h", netdev: "p1", is_up: true, cidr: "10.0.0.1/24", mtu: 9000 }],
  } as unknown as FabricNode;

  it("shows each port's rates, and says when the agent is too old to", () => {
    const { rerender } = render(<NodeFabricPorts node={node} usage={usage("a", [rate("p1", 5.3, null)])} now={101} />);
    expect(screen.getByTestId("fabric-traffic-p1")).toHaveTextContent("↑ 5.3 ↓ — Gbit/s");
    rerender(<NodeFabricPorts node={node} usage={usage("a", null)} now={101} />);
    expect(screen.getByText(/does not report traffic/)).toBeInTheDocument();
    rerender(<NodeFabricPorts node={node} />);
    expect(screen.queryByText(/does not report traffic/)).toBeNull();
  });
});
