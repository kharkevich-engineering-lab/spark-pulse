/** Where engine images are kept: one line of the Engines page's sources. */

import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import RegistryHost from "@/components/library/RegistryHost";
import type { ClusterNode } from "@/lib/types";

const node = (over: Partial<ClusterNode>): ClusterNode =>
  ({ id: "n1", name: "spark-02", address: "10.0.0.2", is_control_plane: false, state: "healthy", platform: "linux/arm64", ...over }) as ClusterNode;

const NODES = [
  node({ id: "ctl", name: "spark-01", is_control_plane: true }),
  node({}),
  node({ id: "n2", name: "spark-03", state: "awaiting_approval" }),
  node({ id: "mac", name: "mini", platform: "darwin/arm64" }),
];

const optionsOf = (select: HTMLElement) => within(select).getAllByRole("option").map((o) => o.textContent);

function show(over: Partial<React.ComponentProps<typeof RegistryHost>> = {}) {
  const onChange = vi.fn();
  render(<RegistryHost host="" onChange={onChange} nodes={NODES} report={undefined} {...over} />);
  return { onChange, select: screen.getByLabelText("Where it runs") };
}

describe("RegistryHost", () => {
  it("offers the default, this control plane, off, and each admitted Linux peer, and no other node", () => {
    const { select } = show();
    expect(optionsOf(select)).toEqual([
      "This control plane (default)",
      "This control plane",
      "Off, pull from upstream",
      "spark-02",
    ]);
  });

  it("says the default is off when the server's default is off", () => {
    const { select } = show({ report: { host_default: "off" } });
    expect(optionsOf(select)[0]).toBe("Off, pull from upstream (default)");
  });

  it("reports the choice made", async () => {
    const { onChange, select } = show();
    await userEvent.setup().selectOptions(select, "n1");
    expect(onChange).toHaveBeenCalledWith("n1");
  });

  it("keeps a saved node that is no longer registered selectable, as what it is", () => {
    const { select } = show({ host: "gone" });
    expect(optionsOf(select)).toContain("gone (not a registered node)");
    expect(select).toHaveValue("gone");
  });

  it("does not call a saved node unregistered before the nodes have loaded", () => {
    const { select } = show({ host: "n1", nodes: undefined });
    expect(optionsOf(select)).toEqual(["This control plane (default)", "This control plane", "Off, pull from upstream"]);
  });

  it("does not call a named choice unregistered", () => {
    show({ host: "control" });
    expect(screen.queryByText(/not a registered node/)).toBeNull();
  });

  it("says where the registry runs now, once, with what it caches", () => {
    show({ report: { mode: "proxy", address: "10.0.0.1", port: 5000, upstream: "https://ghcr.io", host_default: "control" } });
    expect(screen.getByText(/Now: proxy · 10\.0\.0\.1:5000/)).toBeInTheDocument();
    expect(screen.getByText(/Pull-through cache of https:\/\/ghcr\.io/)).toBeInTheDocument();
    expect(screen.getAllByText("Image registry")).toHaveLength(1);
  });

  it("says why there is no registry on a control-only deployment", () => {
    show({ report: { available: false, reason: "control_only" } });
    expect(screen.getByText(/this control plane runs no Docker of its own/)).toBeInTheDocument();
    expect(screen.getByText(/Now: no registry is running/)).toBeInTheDocument();
  });

  it("says why it is off, and says the reason when it is anything else", () => {
    const { unmount } = render(<RegistryHost host="off" onChange={() => {}} nodes={[]} report={{ available: false, reason: "off" }} />);
    expect(screen.getByText(/Off: no image registry is kept/)).toBeInTheDocument();
    unmount();
    render(<RegistryHost host="" onChange={() => {}} nodes={[]} report={{ available: false, reason: "port_in_use" }} />);
    expect(screen.getByText("The registry host is unavailable: port_in_use")).toBeInTheDocument();
  });

  it("warns that with replicas the host is whichever one leads", () => {
    show({ report: { host_warning: "ha" } });
    expect(screen.getByText(/With replicas, this machine is whichever one leads/)).toBeInTheDocument();
  });

  it("cannot be changed while the environment fixes it, and names the variable", () => {
    const { select } = show({ fixedBy: "SPARK_PULSE_IMAGE_REGISTRY_HOST" });
    expect(select).toBeDisabled();
    expect(screen.getByText(/Fixed by SPARK_PULSE_IMAGE_REGISTRY_HOST/)).toBeInTheDocument();
  });
});
