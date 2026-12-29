import { beforeEach, describe, expect, it, vi } from "vitest";
import { render as renderRTL, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import NodeRegistry from "@/components/NodeRegistry";
import type {
  ClusterNode,
  DiscoverNodesResult,
  InstallReport,
  NodeFinding,
} from "@/lib/types";

vi.mock("@/lib/api", () => ({
  fetchNodes: vi.fn(),
  addNode: vi.fn(),
  updateNode: vi.fn(),
  removeNode: vi.fn(),
  discoverNodes: vi.fn(),
  fetchNodeDiagnostics: vi.fn(),
  fetchNodeHostKey: vi.fn(),
  installNodeAgent: vi.fn(),
  updateNodeAgent: vi.fn(),
  treatNode: vi.fn(),
  admitNode: vi.fn(),
  denyNode: vi.fn(),
  createJoinToken: vi.fn(),
  revokeJoinToken: vi.fn(),
}));

import {
  addNode,
  admitNode,
  createJoinToken,
  denyNode,
  discoverNodes,
  fetchNodeDiagnostics,
  fetchNodeHostKey,
  fetchNodes,
  installNodeAgent,
  removeNode,
  updateNode,
  updateNodeAgent,
} from "@/lib/api";

/** The node names are links to each node's page, so the table needs a router. */
// What /api/config says about the control agent; auto unless a test says off.
let controlAgent: "auto" | "off" = "auto";
vi.mock("@/lib/config", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/config")>();
  return { ...real, getConfig: () => ({ ...real.getConfig(), control_agent: controlAgent }) };
});

function render(ui: React.ReactElement) {
  return renderRTL(<MemoryRouter>{ui}</MemoryRouter>);
}

function node(overrides: Partial<ClusterNode> = {}): ClusterNode {
  return {
    id: "n1",
    name: "spark-01",
    address: "10.0.0.10",
    is_control_plane: false,
    ssh_user: "",
    ssh_key_path: "",
    ethernet_interface: "enp1s0",
    infiniband_interfaces: [],
    state: "unknown",
    last_seen: null,
    machine_id: "",
    ...overrides,
  };
}

const CONTROL = node({
  id: "control",
  name: "spark-01",
  is_control_plane: true,
  state: "healthy",
});
const PEER = node({
  id: "peer",
  name: "spark-02",
  address: "10.0.0.11",
  infiniband_interfaces: ["ib0", "ib1"],
  state: "unknown",
});

function mockApi({
  nodes = [CONTROL, PEER],
  findings = [] as NodeFinding[],
} = {}) {
  vi.mocked(fetchNodes).mockResolvedValue(nodes);
  vi.mocked(fetchNodeDiagnostics).mockResolvedValue({ findings });
}

describe("NodeRegistry", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    controlAgent = "auto";
    mockApi();
  });

  it("renders one row per node with its address and interfaces", async () => {
    render(<NodeRegistry />);

    const peerRow = await screen.findByRole("row", { name: /spark-02/ });
    expect(peerRow).toHaveTextContent("10.0.0.11");
    // The interfaces are on the node's own page; the name is the way there.
    expect(within(peerRow).getByRole("link", { name: "spark-02" })).toHaveAttribute("href", "/cluster/peer");
  });

  it("marks the control plane and calls a peer a peer", async () => {
    render(<NodeRegistry />);

    expect(await screen.findByRole("row", { name: /spark-01/ })).toHaveTextContent(
      "Control plane + worker",
    );
    const peer = screen.getByRole("row", { name: /spark-02/ });
    expect(peer).not.toHaveTextContent(/control/i);
    expect(peer).toHaveTextContent("Worker");
  });

  it("shows the three states as three distinct labels", async () => {
    mockApi({
      nodes: [
        node({ id: "a", name: "alpha", address: "10.0.0.1", state: "healthy" }),
        node({ id: "b", name: "bravo", address: "10.0.0.2", state: "unknown" }),
        node({ id: "c", name: "charlie", address: "10.0.0.3", state: "dead" }),
      ],
    });
    render(<NodeRegistry />);

    expect(await screen.findByRole("row", { name: /alpha/ })).toHaveTextContent("Healthy");
    expect(screen.getByRole("row", { name: /bravo/ })).toHaveTextContent("Unknown");
    expect(screen.getByRole("row", { name: /charlie/ })).toHaveTextContent("Dead");
  });

  it("says unknown means unverified rather than failed", async () => {
    render(<NodeRegistry />);
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(within(row).getByTitle(/status unverified/i)).toBeInTheDocument();
  });

  it("offers no forget button for the control plane", async () => {
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-01/ });

    expect(screen.getByRole("button", { name: "Forget spark-02" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Forget spark-01" })).toBeNull();
  });

  it("lets a stale control row be forgotten when the control plane is control-only", async () => {
    controlAgent = "off";
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-01/ });
    expect(screen.getByRole("button", { name: "Forget spark-01" })).toBeInTheDocument();
  });

  it("adds a node by address without any discovery at all", async () => {
    const user = userEvent.setup();
    vi.mocked(addNode).mockResolvedValue(
      node({ id: "new", name: "10.0.0.12", address: "10.0.0.12", ssh_user: "spark" }),
    );
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Add node" }));
    const dialog = screen.getByRole("dialog", { name: "Add node" });
    await user.type(within(dialog).getByLabelText("Address *"), "10.0.0.12");
    await user.type(within(dialog).getByLabelText("SSH user"), "spark");
    await user.click(within(dialog).getByRole("button", { name: "Add node" }));

    await waitFor(() =>
      expect(addNode).toHaveBeenCalledWith({
        name: undefined,
        address: "10.0.0.12",
        ssh_user: "spark",
      }),
    );
    // The list is reloaded, so what is shown is what the server holds.
    await waitFor(() => expect(fetchNodes).toHaveBeenCalledTimes(2));
    // Registering is half of it: the install follows, for the node just added.
    const install = await screen.findByRole("dialog", { name: /Install the agent on/ });
    expect(install).toHaveTextContent("10.0.0.12");
    expect(within(install).getByLabelText("SSH user *")).toHaveValue("spark");
  });

  it("cannot submit without an address", async () => {
    const user = userEvent.setup();
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Add node" }));
    const dialog = screen.getByRole("dialog", { name: "Add node" });
    expect(within(dialog).getByRole("button", { name: "Add node" })).toBeDisabled();
  });

  it("reports a rejected add instead of closing silently", async () => {
    const user = userEvent.setup();
    vi.mocked(addNode).mockRejectedValue(
      new Error("API 400: a node with address 10.0.0.11 is already registered"),
    );
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Add node" }));
    const dialog = screen.getByRole("dialog", { name: "Add node" });
    await user.type(within(dialog).getByLabelText("Address *"), "10.0.0.11");
    await user.click(within(dialog).getByRole("button", { name: "Add node" }));

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "already registered",
    );
    expect(dialog).toBeInTheDocument();
  });

  it("fills the address from a discovered peer", async () => {
    const user = userEvent.setup();
    const result: DiscoverNodesResult = {
      mdns_available: true,
      peers: [
        {
          address: "10.0.0.20",
          port: 8100,
          service: "_spark-pulse._tcp.local.",
          hostname: "spark-09.local",
          instance: "spark-09",
          node_id: "abc",
          version: "1.2.3",
          is_spark_pulse: true,
          registered: false,
        },
      ],
    };
    vi.mocked(discoverNodes).mockResolvedValue(result);
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Add node" }));
    const dialog = screen.getByRole("dialog", { name: "Add node" });
    await user.click(within(dialog).getByRole("button", { name: "Scan" }));

    await user.click(await within(dialog).findByRole("button", { name: /10\.0\.0\.20/ }));
    expect(within(dialog).getByLabelText("Address *")).toHaveValue("10.0.0.20");
    expect(within(dialog).getByLabelText("Name")).toHaveValue("spark-09");
  });

  it("says so when mDNS is unavailable and keeps manual entry working", async () => {
    const user = userEvent.setup();
    vi.mocked(discoverNodes).mockResolvedValue({ mdns_available: false, peers: [] });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Add node" }));
    const dialog = screen.getByRole("dialog", { name: "Add node" });
    await user.click(within(dialog).getByRole("button", { name: "Scan" }));

    expect(await within(dialog).findByText(/mDNS is unavailable/i)).toBeInTheDocument();
    await user.type(within(dialog).getByLabelText("Address *"), "10.0.0.30");
    expect(within(dialog).getByRole("button", { name: "Add node" })).toBeEnabled();
  });

  it("treats a failed scan as no peers, not as an error", async () => {
    const user = userEvent.setup();
    vi.mocked(discoverNodes).mockRejectedValue(new Error("API 500: boom"));
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Add node" }));
    const dialog = screen.getByRole("dialog", { name: "Add node" });
    await user.click(within(dialog).getByRole("button", { name: "Scan" }));

    expect(await within(dialog).findByText(/mDNS is unavailable/i)).toBeInTheDocument();
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  it("forgets a peer after confirming, and says what forgetting does not do", async () => {
    const user = userEvent.setup();
    vi.mocked(removeNode).mockResolvedValue({ removed: true, node: PEER });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Forget spark-02" }));
    expect(screen.getByText(/ends its identity/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Forget" }));

    await waitFor(() => expect(removeNode).toHaveBeenCalledWith("peer"));
  });

  it("renders each diagnostic finding with its remedy", async () => {
    mockApi({
      findings: [
        {
          code: "duplicate_machine_id",
          severity: "warning",
          summary: "2 nodes report the same machine-id 0f5c9e1a…",
          remedy: "Regenerate it on all but one with systemd-machine-id-setup.",
          node_ids: ["control", "peer"],
        },
        {
          code: "mdns_unavailable",
          severity: "info",
          summary: "mDNS is not available, so peer discovery returns an empty list.",
          remedy: "Adding a node by address always works.",
          node_ids: [],
        },
      ],
    });
    render(<NodeRegistry />);

    // A finding that names several nodes is about the fleet: it is said once,
    // above the list, rather than the same paragraph under each machine.
    const panel = await screen.findByTestId("node-diagnostics");
    expect(panel).toHaveTextContent("2 nodes report the same machine-id");
    // The remedy is one click away, not a paragraph in the way.
    expect(panel).not.toHaveTextContent("systemd-machine-id-setup");
    await userEvent.setup().click(within(panel).getAllByRole("button", { name: "How to fix" })[0]);
    expect(screen.getByRole("tooltip")).toHaveTextContent("systemd-machine-id-setup");
    expect(screen.queryByTestId("node-finding-control")).toBeNull();
    expect(screen.queryByTestId("node-finding-peer")).toBeNull();

    // One that names none is about the fleet too.
    expect(panel).toHaveTextContent("mDNS is not available");

    // Findings are notes, not errors.
    expect(screen.getAllByRole("note")).toHaveLength(2);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("marks a node the health sweep found something on with the warn dot, never offline", async () => {
    mockApi({ nodes: [CONTROL, { ...PEER, state: "healthy", health: "broken" }] });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    expect(screen.getByTestId("node-health-dot-peer")).toHaveAttribute(
      "title",
      "The health sweep found something on this node.",
    );
    expect(screen.queryByTestId("node-health-dot-control")).toBeNull();
    // Its state is the hub's word, untouched by what the sweep found.
    expect(within(screen.getByRole("row", { name: /spark-02/ })).getByTestId("node-state-ok")).toBeInTheDocument();
  });

  it("leaves the dot alone for a node whose checks were all unknown", async () => {
    mockApi({ nodes: [CONTROL, { ...PEER, state: "healthy", health: "unknown" }] });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    expect(screen.queryByTestId("node-health-dot-peer")).toBeNull();
  });

  it("puts a finding about one machine on that machine's row", async () => {
    mockApi({
      findings: [
        {
          code: "agent_outdated",
          severity: "warning",
          summary: "The agent on spark-02 is behind.",
          remedy: "Update it.",
          node_ids: ["peer"],
        },
      ],
    });
    render(<NodeRegistry />);
    // The row carries a dot; the words are on the node's page.
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(within(row).getByTitle("The agent on spark-02 is behind.")).toBeInTheDocument();
    expect(screen.queryByTestId("node-diagnostics")).toBeNull();
  });

  it("shows nothing at all when there is nothing to report", async () => {
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    expect(screen.queryByTestId("node-diagnostics")).toBeNull();
  });

  it("surfaces a failure to list nodes rather than showing an empty cluster", async () => {
    vi.mocked(fetchNodes).mockRejectedValue(new Error("API 500: unreadable state file"));
    render(<NodeRegistry />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not read the nodes: API 500: unreadable state file");
    expect(screen.queryByText(/no nodes/i)).toBeNull();
  });

  it("asks for the nodes again on Retry", async () => {
    vi.mocked(fetchNodes).mockRejectedValueOnce(new Error("API 500: unreadable state file"));
    render(<NodeRegistry />);
    await screen.findByRole("alert");
    vi.mocked(fetchNodes).mockResolvedValue([CONTROL, PEER]);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("row", { name: /spark-02/ })).toBeInTheDocument();
  });

  it("says when the findings could not be read, instead of showing none", async () => {
    vi.mocked(fetchNodeDiagnostics).mockRejectedValue(new Error("diagnostics down"));
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    expect(await screen.findByText("Could not read the node findings: diagnostics down")).toBeInTheDocument();
  });

  /** A forget that failed silently is the worst outcome: the row disappears
   *  from nothing, the operator believes the node is gone, and the next
   *  deploy still tries to reach it. The row has to stay and say why. */
  it("keeps the node and says why when forgetting it fails", async () => {
    mockApi();
    vi.mocked(removeNode).mockRejectedValue(
      new Error("API 400: the control plane cannot be removed from the registry"),
    );
    render(<NodeRegistry />);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Forget spark-02" }));
    await user.click(screen.getByRole("button", { name: "Forget" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "cannot be removed from the registry",
    );
    expect(screen.getByRole("row", { name: /spark-02/ })).toBeInTheDocument();
  });
});

// ── The per-node expand ─────────────────────────────────────────────────────

/** What a machine's cables are doing and what the doctor makes of it are a
 *  question about *one* machine, so they live under that machine's row rather
 *  than in a dialog over the list it belongs to. */
// ── Editing a node ───────────────────────────────────────────────────────────

describe("EditNodeDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi();
  });

  it("pre-fills the dialog with the node's current name, address and SSH user", async () => {
    const user = userEvent.setup();
    mockApi({ nodes: [CONTROL, { ...PEER, ssh_user: "spark" }] });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-02" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-02" });
    expect(within(dialog).getByLabelText("Name")).toHaveValue("spark-02");
    expect(within(dialog).getByLabelText("Address *")).toHaveValue("10.0.0.11");
    expect(within(dialog).getByLabelText("SSH user")).toHaveValue("spark");
  });

  it("saves only the changed fields and refetches the list", async () => {
    const user = userEvent.setup();
    mockApi({ nodes: [CONTROL, { ...PEER, ssh_user: "spark" }] });
    vi.mocked(updateNode).mockResolvedValue({ ...PEER, name: "spark-02b", ssh_user: "spark" });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-02" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-02" });
    const nameField = within(dialog).getByLabelText("Name");
    await user.clear(nameField);
    await user.type(nameField, "spark-02b");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(updateNode).toHaveBeenCalledWith("peer", { name: "spark-02b" }),
    );
    await waitFor(() => expect(fetchNodes).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("sends address and ssh user changes together with the name unchanged", async () => {
    const user = userEvent.setup();
    mockApi({ nodes: [CONTROL, { ...PEER, ssh_user: "spark" }] });
    vi.mocked(updateNode).mockResolvedValue(PEER);
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-02" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-02" });
    const addressField = within(dialog).getByLabelText("Address *");
    await user.clear(addressField);
    await user.type(addressField, "10.0.0.99");
    const sshField = within(dialog).getByLabelText("SSH user");
    await user.clear(sshField);
    await user.type(sshField, "ubuntu");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(updateNode).toHaveBeenCalledWith("peer", {
        address: "10.0.0.99",
        ssh_user: "ubuntu",
      }),
    );
  });

  it("shows a backend error inline and keeps the dialog open", async () => {
    const user = userEvent.setup();
    vi.mocked(updateNode).mockRejectedValue(
      new Error("API 400: a node with address 10.0.0.99 is already registered"),
    );
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-02" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-02" });
    const addressField = within(dialog).getByLabelText("Address *");
    await user.clear(addressField);
    await user.type(addressField, "10.0.0.99");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "already registered",
    );
    expect(dialog).toBeInTheDocument();
    expect(fetchNodes).toHaveBeenCalledTimes(1);
  });

  it("closes without calling the API when nothing changed", async () => {
    const user = userEvent.setup();
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-02" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-02" });
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(updateNode).not.toHaveBeenCalled();
  });

  it("offers only the name field for the control plane, which is not reached at an address", async () => {
    const user = userEvent.setup();
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-01/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-01" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-01" });
    expect(within(dialog).getByLabelText("Name")).toHaveValue("spark-01");
    expect(within(dialog).queryByLabelText("Address *")).toBeNull();
    expect(within(dialog).queryByLabelText("SSH user")).toBeNull();
    expect(dialog).toHaveTextContent(/reached over its own agent/i);
  });

  it("cannot save an empty name", async () => {
    const user = userEvent.setup();
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-02" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-02" });
    await user.clear(within(dialog).getByLabelText("Name"));
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("closes on cancel without saving", async () => {
    const user = userEvent.setup();
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });

    await user.click(screen.getByRole("button", { name: "Edit spark-02" }));
    const dialog = screen.getByRole("dialog", { name: "Edit spark-02" });
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(updateNode).not.toHaveBeenCalled();
  });
});

// ── Installing the agent ────────────────────────────────────────────────────

const HOST_KEY = {
  host: "10.0.0.11",
  port: 22,
  algorithm: "ssh-ed25519",
  fingerprint: "SHA256:iQekJXsjX5A9WL86d1LHASi+Gzujg1PU2AGBUK14Hkw",
};

function report(overrides: Partial<InstallReport> = {}): InstallReport {
  return {
    host: "10.0.0.11",
    username: "spark",
    name: "spark-02",
    node_id: "peer",
    scope: "user",
    scope_reason: "docker socket, lingering user manager",
    converged: true,
    connected: true,
    host_key_fingerprint: HOST_KEY.fingerprint,
    public_key_fingerprint: "SHA256:cp",
    key_generated: true,
    used_password: true,
    capabilities: {},
    privileged_calls: [],
    concessions: [],
    steps: ["reached 10.0.0.11:22", "installed the control plane's public key", "peer is connected"],
    bundle: {},
    unit_path: "~/.config/systemd/user/spark-pulse-agent.service",
    identity_dir: "~/.config/spark-pulse/agent",
    ...overrides,
  };
}

async function openInstall(user: ReturnType<typeof userEvent.setup>) {
  render(<NodeRegistry />);
  await screen.findByRole("row", { name: /spark-02/ });
  await user.click(screen.getByRole("button", { name: "Install agent on spark-02" }));
  return screen.getByRole("dialog", { name: "Install the agent on spark-02" });
}

describe("InstallAgentDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi();
    vi.mocked(fetchNodeHostKey).mockResolvedValue(HOST_KEY);
    vi.mocked(installNodeAgent).mockResolvedValue(report());
  });

  it("offers the install on a peer and not on the control plane", async () => {
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    expect(screen.getByRole("button", { name: "Install agent on spark-02" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Install agent on spark-01" })).toBeNull();
  });

  it("says a node has no agent when the transport says so", async () => {
    mockApi({
      nodes: [CONTROL, { ...PEER, agent: { enrolled: false, connected: false } }],
    });
    render(<NodeRegistry />);
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(row).toHaveTextContent("No agent");
    expect(screen.getByRole("button", { name: "Install agent on spark-02" })).toHaveAttribute(
      "title",
      "Install agent",
    );
  });

  it("calls it a reinstall on a node that already has an agent", async () => {
    mockApi({
      nodes: [CONTROL, { ...PEER, agent: { enrolled: true, connected: true } }],
    });
    render(<NodeRegistry />);
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(row).not.toHaveTextContent("No agent");
    expect(screen.getByRole("button", { name: "Install agent on spark-02" })).toHaveAttribute(
      "title",
      "Reinstall agent",
    );
  });

  it("cannot install until the host key has been checked, and sends nothing to check it", async () => {
    const user = userEvent.setup();
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.type(within(dialog).getByLabelText("Password *"), "hunter2");
    const run = within(dialog).getByRole("button", { name: "Install agent" });
    expect(run).toBeDisabled();
    expect(run).toHaveAttribute("title", "Enabled once the host key has been checked.");

    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    expect(await within(dialog).findByTestId("host-key-fingerprint")).toHaveTextContent(
      "ssh-ed25519 SHA256:iQekJXsjX5A9WL86d1LHASi+Gzujg1PU2AGBUK14Hkw",
    );
    expect(fetchNodeHostKey).toHaveBeenCalledWith("peer", 22);
    expect(installNodeAgent).not.toHaveBeenCalled();
    expect(run).toBeEnabled();
  });

  it("installs with a password and shows the report", async () => {
    const user = userEvent.setup();
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.type(within(dialog).getByLabelText("Password *"), "hunter2");
    await user.type(within(dialog).getByLabelText("sudo password"), "sudo-secret");
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    await user.click(within(dialog).getByRole("button", { name: "Install agent" }));

    await waitFor(() =>
      expect(installNodeAgent).toHaveBeenCalledWith("peer", {
        username: "spark",
        auth: "password",
        host_key_fingerprint: HOST_KEY.fingerprint,
        port: 22,
        password: "hunter2",
        sudo_password: "sudo-secret",
      }),
    );
    const outcome = await within(dialog).findByTestId("install-report");
    expect(outcome).toHaveTextContent("Installed and connected.");
    expect(outcome).toHaveTextContent("Installed as a user unit: docker socket, lingering user manager");
    expect(outcome).toHaveTextContent("installed the control plane's public key");
    expect(outcome).toHaveTextContent("Privileged calls: 0");
    // The list is reloaded so the row reads what the hub now says.
    await waitFor(() => expect(fetchNodes).toHaveBeenCalledTimes(2));
    await user.click(within(dialog).getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("takes a private key from a file, with its passphrase", async () => {
    const user = userEvent.setup();
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.click(within(dialog).getByLabelText("Private key"));

    const file = new File(["-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n"], "id_ed25519", {
      type: "text/plain",
    });
    await user.upload(within(dialog).getByLabelText("Upload a key file"), file);
    await waitFor(() =>
      expect(within(dialog).getByLabelText("Private key *")).toHaveValue(
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
      ),
    );
    await user.type(within(dialog).getByLabelText("Passphrase"), "open sesame");

    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    await user.click(within(dialog).getByRole("button", { name: "Install agent" }));

    await waitFor(() =>
      expect(installNodeAgent).toHaveBeenCalledWith("peer", {
        username: "spark",
        auth: "key",
        host_key_fingerprint: HOST_KEY.fingerprint,
        port: 22,
        private_key: "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
        passphrase: "open sesame",
      }),
    );
  });

  it("takes a pasted key without a passphrase, and no stray password", async () => {
    const user = userEvent.setup();
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.type(within(dialog).getByLabelText("Password *"), "typed-then-switched");
    await user.click(within(dialog).getByLabelText("Private key"));
    await user.type(within(dialog).getByLabelText("Private key *"), "KEY");
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    await user.click(within(dialog).getByRole("button", { name: "Install agent" }));

    await waitFor(() =>
      expect(installNodeAgent).toHaveBeenCalledWith("peer", {
        username: "spark",
        auth: "key",
        host_key_fingerprint: HOST_KEY.fingerprint,
        port: 22,
        private_key: "KEY",
      }),
    );
  });

  it("uses the control plane's own key with no secret at all, on another port", async () => {
    const user = userEvent.setup();
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.click(within(dialog).getByLabelText("The control plane's own key"));
    expect(dialog).toHaveTextContent(/already holds this control plane's public key/);
    const port = within(dialog).getByLabelText("SSH port");
    await user.clear(port);
    await user.type(port, "2222");
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    expect(fetchNodeHostKey).toHaveBeenCalledWith("peer", 2222);
    await user.click(within(dialog).getByRole("button", { name: "Install agent" }));

    await waitFor(() =>
      expect(installNodeAgent).toHaveBeenCalledWith("peer", {
        username: "spark",
        auth: "control_plane_key",
        host_key_fingerprint: HOST_KEY.fingerprint,
        port: 2222,
      }),
    );
  });

  it("forgets a checked host key when the port changes", async () => {
    const user = userEvent.setup();
    const dialog = await openInstall(user);
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    await user.type(within(dialog).getByLabelText("SSH port"), "2");
    // The fingerprint was for port 22; on 222 it has to be fetched again.
    expect(within(dialog).queryByTestId("host-key-fingerprint")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Check host key" })).toBeEnabled();
    // And a port no sshd can listen on cannot even be asked.
    await user.clear(within(dialog).getByLabelText("SSH port"));
    await user.type(within(dialog).getByLabelText("SSH port"), "0");
    expect(within(dialog).getByRole("button", { name: "Check host key" })).toBeDisabled();
  });

  it("reports a host key it could not read", async () => {
    const user = userEvent.setup();
    vi.mocked(fetchNodeHostKey).mockRejectedValue(
      new Error("API 502: cannot reach 10.0.0.11:22: no route to host"),
    );
    const dialog = await openInstall(user);
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("no route to host");
    expect(within(dialog).queryByTestId("host-key-fingerprint")).toBeNull();
  });

  it("drops the fingerprint when the node offered a different host key", async () => {
    const user = userEvent.setup();
    vi.mocked(installNodeAgent).mockRejectedValue(
      new Error("API 409: 10.0.0.11:22 now offers host key SHA256:other, not the one confirmed"),
    );
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.type(within(dialog).getByLabelText("Password *"), "hunter2");
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    await user.click(within(dialog).getByRole("button", { name: "Install agent" }));

    expect(await within(dialog).findByRole("alert")).toHaveTextContent("now offers host key");
    expect(within(dialog).queryByTestId("host-key-fingerprint")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Install agent" })).toBeDisabled();
  });

  it("keeps the form and says why when the credentials are refused", async () => {
    const user = userEvent.setup();
    vi.mocked(installNodeAgent).mockRejectedValue(
      new Error("API 401: spark@10.0.0.11 refused the credentials offered"),
    );
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.type(within(dialog).getByLabelText("Password *"), "wrong");
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    await user.click(within(dialog).getByRole("button", { name: "Install agent" }));

    expect(await within(dialog).findByRole("alert")).toHaveTextContent("refused the credentials");
    // The host key is still the one shown: nothing about it changed.
    expect(within(dialog).getByTestId("host-key-fingerprint")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Install agent" })).toBeEnabled();
    expect(fetchNodes).toHaveBeenCalledTimes(1);
  });

  it("says so when the agent was installed but has not dialled home, with what it went without", async () => {
    const user = userEvent.setup();
    vi.mocked(installNodeAgent).mockResolvedValue(
      report({
        connected: false,
        scope: "system",
        scope_reason: "no user manager",
        privileged_calls: [{ why: "write the system unit", command: "sudo -n tee" }],
        concessions: [
          {
            capability: "dial-home",
            detail: "the agent was installed and started but peer has not appeared in the hub",
            cost: "check that the node can reach 10.0.0.10:8110",
          },
        ],
      }),
    );
    const dialog = await openInstall(user);
    await user.type(within(dialog).getByLabelText("SSH user *"), "spark");
    await user.type(within(dialog).getByLabelText("Password *"), "hunter2");
    await user.click(within(dialog).getByRole("button", { name: "Check host key" }));
    await within(dialog).findByTestId("host-key-fingerprint");
    await user.click(within(dialog).getByRole("button", { name: "Install agent" }));

    const outcome = await within(dialog).findByTestId("install-report");
    expect(outcome).toHaveTextContent("Installed, but the agent has not dialled home yet.");
    expect(outcome).toHaveTextContent("Installed as a system unit: no user manager");
    expect(within(outcome).getByRole("note")).toHaveTextContent("check that the node can reach");
    expect(outcome).toHaveTextContent("Privileged calls: 1");
  });

  it("can be put off for later", async () => {
    const user = userEvent.setup();
    const dialog = await openInstall(user);
    await user.click(within(dialog).getByRole("button", { name: "Later" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(installNodeAgent).not.toHaveBeenCalled();
  });

  it("shows the agent's version, and calls the action an update when it lags", async () => {
    mockApi({
      nodes: [
        CONTROL,
        {
          ...PEER,
          agent: { enrolled: true, connected: true, version: "1.2.3", current: false, control_plane_version: "1.23.0" },
        },
      ],
    });
    render(<NodeRegistry />);
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(within(row).getByTestId("agent-version-peer")).toHaveTextContent("1.2.3 · update available");
    const update = within(row).getByRole("button", { name: "Install agent on spark-02" });
    expect(update).toHaveAttribute("title", "Update agent");
  });

  it("says an agent is updating when the control plane is moving it", async () => {
    mockApi({
      nodes: [
        CONTROL,
        {
          ...PEER,
          agent: { enrolled: true, connected: true, version: "1.2.3", current: false, updating: true },
        },
      ],
    });
    render(<NodeRegistry />);
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(within(row).getByTestId("agent-version-peer")).toHaveTextContent("1.2.3 · updating");
    expect(row).not.toHaveTextContent("update available");
  });

  it("shows a current agent's version without a nag", async () => {
    mockApi({
      nodes: [CONTROL, { ...PEER, agent: { enrolled: true, connected: true, version: "1.23.0", current: true } }],
    });
    render(<NodeRegistry />);
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(within(row).getByTestId("agent-version-peer")).toHaveTextContent("1.23.0");
    expect(row).not.toHaveTextContent("update available");
    expect(within(row).getByRole("button", { name: "Install agent on spark-02" })).toHaveAttribute("title", "Reinstall agent");
  });

  it("says nothing about the runtime when the agent is too old to report one", async () => {
    mockApi({
      nodes: [
        CONTROL,
        {
          ...PEER,
          agent: {
            enrolled: true,
            connected: true,
            version: "1.23.0",
            current: true,
            runtime: { name: "", version: "", rootless: false, cdi_devices: [] },
          },
        },
      ],
    });
    render(<NodeRegistry />);
    const row = await screen.findByRole("row", { name: /spark-02/ });
    expect(within(row).queryByTestId("node-runtime-peer")).toBeNull();
  });

  it("updates an enrolled node over its agent in one click, no SSH dialog", async () => {
    const user = userEvent.setup();
    mockApi({
      nodes: [
        CONTROL,
        {
          ...PEER,
          ssh_user: "spark",
          agent: { enrolled: true, connected: true, version: "1.2.3", current: false, control_plane_version: "1.25.0" },
        },
      ],
    });
    vi.mocked(updateNodeAgent).mockResolvedValue({
      node_id: "peer",
      name: "spark-02",
      updated: true,
      version: "1.25.0",
      restarting: true,
      detail: "staged and restarting onto the new binary",
    });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    await user.click(screen.getByRole("button", { name: "Install agent on spark-02" }));
    await waitFor(() => expect(updateNodeAgent).toHaveBeenCalledWith("peer"));
    // No SSH dialog is opened for an update; it goes straight over the agent.
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("surfaces a failed agent update", async () => {
    const user = userEvent.setup();
    mockApi({
      nodes: [
        CONTROL,
        { ...PEER, agent: { enrolled: true, connected: true, version: "1.2.3", current: false } },
      ],
    });
    vi.mocked(updateNodeAgent).mockResolvedValue({
      node_id: "peer",
      name: "spark-02",
      updated: false,
      detail: "not a unit-managed install",
    });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    await user.click(screen.getByRole("button", { name: "Install agent on spark-02" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not a unit-managed install");
  });

  it("opens the reinstall dialog when the agent is too old to self-update", async () => {
    const user = userEvent.setup();
    mockApi({
      nodes: [
        CONTROL,
        { ...PEER, ssh_user: "spark", agent: { enrolled: true, connected: true, version: "1.2.3", current: false } },
      ],
    });
    vi.mocked(updateNodeAgent).mockResolvedValue({
      node_id: "peer",
      name: "spark-02",
      updated: false,
      needs_reinstall: true,
      detail: "this agent predates stream self-update",
    });
    render(<NodeRegistry />);
    await screen.findByRole("row", { name: /spark-02/ });
    await user.click(screen.getByRole("button", { name: "Install agent on spark-02" }));
    await waitFor(() => expect(updateNodeAgent).toHaveBeenCalledWith("peer"));
    // Instead of a cryptic error, the operator is handed the reinstall dialog.
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
  describe("awaiting approval", () => {
    const WAITING = node({
      id: "new",
      name: "sim-lab",
      address: "10.0.0.50",
      state: "awaiting_approval",
      schedulable: false,
      awaiting: {
        fingerprint: "ab12cd34ef56",
        facts: { hostname: "lab", platform: "linux/arm64", cpu_count: 20, memory_bytes: 137438953472 },
        enrolled_at: 1,
      },
    });

    it("lists a waiting node apart from the table, with its fingerprint", async () => {
      mockApi({ nodes: [CONTROL, WAITING] });
      render(<NodeRegistry />);
      const row = await screen.findByTestId("awaiting-row-new");
      expect(row).toHaveTextContent("ab12cd34ef56");
      expect(row).toHaveTextContent("linux/arm64");
      expect(screen.queryByRole("row", { name: /sim-lab/ })).toBeNull();
    });

    it("admits a node and reads the list again", async () => {
      const user = userEvent.setup();
      mockApi({ nodes: [CONTROL, WAITING] });
      vi.mocked(admitNode).mockResolvedValue({ ...WAITING, state: "unknown" });
      render(<NodeRegistry />);
      await user.click(await screen.findByRole("button", { name: "Admit sim-lab" }));
      await waitFor(() => expect(admitNode).toHaveBeenCalledWith("new"));
      await waitFor(() => expect(fetchNodes).toHaveBeenCalledTimes(2));
    });

    it("denies only after confirming", async () => {
      const user = userEvent.setup();
      mockApi({ nodes: [CONTROL, WAITING] });
      vi.mocked(denyNode).mockResolvedValue({ denied: true, node: WAITING });
      render(<NodeRegistry />);
      await user.click(await screen.findByRole("button", { name: "Deny sim-lab" }));
      expect(denyNode).not.toHaveBeenCalled();
      const dialog = await screen.findByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: "Deny" }));
      await waitFor(() => expect(denyNode).toHaveBeenCalledWith("new"));
    });

    it("says why a decision failed", async () => {
      const user = userEvent.setup();
      mockApi({ nodes: [CONTROL, WAITING] });
      vi.mocked(admitNode).mockRejectedValue(new Error("not awaiting"));
      render(<NodeRegistry />);
      await user.click(await screen.findByRole("button", { name: "Admit sim-lab" }));
      expect(await screen.findByText("not awaiting")).toBeInTheDocument();
    });

    it("says why a denial failed", async () => {
      const user = userEvent.setup();
      mockApi({ nodes: [CONTROL, WAITING] });
      vi.mocked(denyNode).mockRejectedValue(new Error("gone"));
      render(<NodeRegistry />);
      await user.click(await screen.findByRole("button", { name: "Deny sim-lab" }));
      const dialog = await screen.findByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: "Deny" }));
      expect(await screen.findByText("gone")).toBeInTheDocument();
    });

    it("opens the join dialog from the section header", async () => {
      const user = userEvent.setup();
      render(<NodeRegistry />);
      await user.click(await screen.findByRole("button", { name: "Join command" }));
      expect(await screen.findByRole("dialog")).toHaveTextContent("Join a node");
    });

    it("does not watch for a node when the dialog closed without a command", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        render(<NodeRegistry />);
        await user.click(await screen.findByRole("button", { name: "Join command" }));
        await user.keyboard("{Escape}");
        await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
        const before = vi.mocked(fetchNodes).mock.calls.length;
        await vi.advanceTimersByTimeAsync(8500);
        expect(vi.mocked(fetchNodes).mock.calls.length).toBe(before);
      } finally {
        vi.useRealTimers();
      }
    });

    async function mintAndClose(user: ReturnType<typeof userEvent.setup>, expiresInMs: number) {
      vi.mocked(createJoinToken).mockResolvedValue({
        id: "abcd1234abcd1234",
        token: "sp-join-v1.P.S",
        ca_pin: "P",
        expires_at: new Date(Date.now() + expiresInMs).toISOString(),
        preapproved: false,
        name: "spark-03",
        command: "cmd",
        bundles: {},
        warning: null,
      });
      await user.click(await screen.findByRole("button", { name: "Join command" }));
      await user.type(screen.getByLabelText("Name"), "spark-03");
      await user.click(screen.getByRole("button", { name: "Create command" }));
      await user.click(await screen.findByRole("button", { name: "Done" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    }

    it("looks for the arriving node again every few seconds once a command was made", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        render(<NodeRegistry />);
        await mintAndClose(user, 3_600_000);
        const before = vi.mocked(fetchNodes).mock.calls.length;
        await vi.advanceTimersByTimeAsync(8500);
        expect(vi.mocked(fetchNodes).mock.calls.length).toBeGreaterThanOrEqual(before + 2);
      } finally {
        vi.useRealTimers();
      }
    });

    it("stops looking once the token has expired", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        render(<NodeRegistry />);
        await mintAndClose(user, 5000);
        await vi.advanceTimersByTimeAsync(9000);
        const after = vi.mocked(fetchNodes).mock.calls.length;
        await vi.advanceTimersByTimeAsync(12000);
        expect(vi.mocked(fetchNodes).mock.calls.length).toBe(after);
      } finally {
        vi.useRealTimers();
      }
    });

    it("stops looking once a node has arrived", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        render(<NodeRegistry />);
        await mintAndClose(user, 3_600_000);
        vi.mocked(fetchNodes).mockResolvedValue([CONTROL, PEER, node({ id: "new", name: "sim-lab", address: "10.0.0.99", state: "healthy" })]);
        const seen: number[] = [];
        for (let i = 0; i < 8; i++) {
          await vi.advanceTimersByTimeAsync(3000);
          seen.push(vi.mocked(fetchNodes).mock.calls.length);
        }
        // Settled: the last readings are all the same.
        expect(new Set(seen.slice(-4)).size).toBe(1);
      } finally {
        vi.useRealTimers();
      }
    });
  });
});

