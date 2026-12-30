/** The node registry on the Fleet page.
 *
 * What this replaced: two free-text IP boxes whose contents vanished on
 * refresh. So the properties worth asserting are that the page renders the
 * nodes the backend actually holds, that adding one persists it across a
 * reload, and that forgetting one removes it again.
 *
 * The simulation backend seeds a control node plus one peer, and the specs
 * clean up after themselves over the REST API so they do not depend on each
 * other's ordering.
 */

import { expect, test, type APIRequestContext } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

// The simulated registry is one shared object in the backend process, so
// these run one at a time: a spec that adds a node must not see another
// spec's node appear or vanish mid-assertion.
//
// Serial mode only reaches inside this file. `multinode.spec.ts` enrols and
// then forgets three nodes of its own in another worker against the same
// backend, so the listing spec below cannot treat one API read as a snapshot
// that will still be true when the page renders — see the note there.
test.describe.configure({ mode: "serial" });

interface Node {
  id: string;
  name: string;
  address: string;
  is_control_plane: boolean;
  ethernet_interface: string;
  infiniband_interfaces: string[];
  state: string;
}

async function listNodes(request: APIRequestContext): Promise<Node[]> {
  const response = await request.get("/api/nodes");
  expect(response.ok(), "GET /api/nodes should succeed").toBeTruthy();
  return (await response.json()) as Node[];
}

/** A peer nobody has installed an agent on: the simulated nodes have agents,
 * so the specs of the no-agent state add one of their own and remove it after. */
async function addBareNode(
  request: APIRequestContext,
  address: string,
  name: string,
  machineId = "",
): Promise<void> {
  await purgeNode(request, address);
  const response = await request.post("/api/nodes", {
    data: { address, name, ssh_user: "spark", machine_id: machineId },
  });
  expect(response.ok(), "POST /api/nodes should succeed").toBeTruthy();
}

/** Forget every node at an address, so a spec starts from a known state. */
async function purgeNode(request: APIRequestContext, address: string): Promise<void> {
  for (const node of await listNodes(request)) {
    if (node.address === address && !node.is_control_plane) {
      await request.delete(`/api/nodes/${node.id}`);
    }
  }
}

test("lists the nodes the backend holds, with interfaces, role and state", async ({
  page,
  request,
}) => {
  const before = await listNodes(request);
  expect(before.length, "the control node registers itself at startup").toBeGreaterThan(0);

  await gotoPage(page, "/cluster");
  const registry = page.getByTestId("node-registry");
  // The page's own title heads the table; the registry has none of its own.
  await expect(page.getByRole("heading", { level: 1, name: "Nodes", exact: true })).toBeVisible();
  await expect(registry).toBeVisible();

  // Assert against the nodes the backend held both before and after the page
  // rendered. Another file's spec enrols three nodes and forgets them again
  // in a parallel worker, and a node that no longer exists is not one this
  // page is wrong to omit — the property under test is that the page shows
  // what the backend holds, not what it briefly held.
  const after = await listNodes(request);
  const stillThere = new Set(after.map((n) => n.id));
  const nodes = before.filter((n) => stillThere.has(n.id));
  expect(nodes.length, "the control node is never transient").toBeGreaterThan(0);

  for (const node of nodes) {
    const row = registry.getByRole("row", { name: node.name });
    await expect(row).toHaveCount(1);
    if (node.address) await expect(row).toContainText(node.address);
    // The interfaces are on the node's own page rather than crowding the row.
    await row.getByRole("link", { name: node.name, exact: true }).click();
    const detail = page.getByTestId(`node-detail-${node.id}`);
    await detail.getByRole("tab", { name: "Hardware" }).click();
    for (const iface of [node.ethernet_interface, ...node.infiniband_interfaces]) {
      if (iface) await expect(detail).toContainText(iface);
    }
    await page.goBack();
  }

  // Exactly one node is the control plane, and it is marked as such.
  const control = nodes.find((n) => n.is_control_plane);
  expect(control, "a control-plane node should exist").toBeTruthy();
  await expect(
    registry.getByRole("row", { name: control!.name }),
  ).toContainText("Control plane + worker");

  // Three states, shown as three states — never a bare spinner.
  const peer = nodes.find((n) => !n.is_control_plane);
  if (peer) {
    const expected = { healthy: "Healthy", unknown: "Unknown", dead: "Dead" }[peer.state];
    await expect(
      registry.getByRole("row", { name: peer.name }),
    ).toContainText(expected!);
  }

  await expectNoCrash(page);
});

test("adds a node by address and keeps it across a reload", async ({ page, request }) => {
  const address = "10.42.0.7";
  await purgeNode(request, address);

  await gotoPage(page, "/cluster");
  const registry = page.getByTestId("node-registry");
  await page.getByRole("button", { name: "Add node" }).click();

  const dialog = page.getByRole("dialog", { name: "Add node" });
  await expect(dialog).toBeVisible();
  // Manual entry always works: the address field is the primary control.
  await dialog.getByLabel("Address *").fill(address);
  await dialog.getByLabel("Name").fill("spark-e2e");
  await dialog.getByLabel("SSH user").fill("spark");
  await dialog.getByRole("button", { name: "Add node" }).click();
  await expect(dialog).toBeHidden();
  // Registering is half of it: the install is offered at once, for the node
  // just added. Not here — this journey has no machine to SSH into.
  const install = page.getByRole("dialog", { name: /^Install the agent on/ });
  await expect(install).toBeVisible();
  await install.getByRole("button", { name: "Later" }).click();
  await expect(install).toBeHidden();

  const row = registry.getByRole("row", { name: "spark-e2e" });
  await expect(row).toContainText(address);
  await row.getByRole("link", { name: "spark-e2e", exact: true }).click();
  await expect(page.locator('[data-testid^="node-detail-"]')).toContainText("Worker");
  await page.goBack();

  // It is persisted, not just in React state.
  expect((await listNodes(request)).some((n) => n.address === address)).toBeTruthy();
  await page.reload();
  await expect(
    page.getByTestId("node-registry").getByRole("row", { name: "spark-e2e" }),
  ).toBeVisible();

  await expectNoCrash(page);
  await purgeNode(request, address);
});

test("offers discovered peers without ever requiring them", async ({ page, request }) => {
  const address = "10.42.0.8";
  await purgeNode(request, address);

  await gotoPage(page, "/cluster");
  await page.getByRole("button", { name: "Add node" }).click();
  const dialog = page.getByRole("dialog", { name: "Add node" });

  await dialog.getByRole("button", { name: "Scan" }).click();

  const discovered = await request.get("/api/nodes/discover?timeout=1");
  const body = (await discovered.json()) as { peers: { address: string }[] };
  if (body.peers.length > 0) {
    await expect(dialog.getByRole("button", { name: new RegExp(body.peers[0].address) })).toBeVisible();
  }

  // Whatever discovery found, typing an address is still the way through.
  await dialog.getByLabel("Address *").fill(address);
  await dialog.getByRole("button", { name: "Add node" }).click();
  await expect(dialog).toBeHidden();
  // Registering is half of it: the install is offered at once, for the node
  // just added. Not here — this journey has no machine to SSH into.
  const install = page.getByRole("dialog", { name: /^Install the agent on/ });
  await expect(install).toBeVisible();
  await install.getByRole("button", { name: "Later" }).click();
  await expect(install).toBeHidden();
  await expect(
    page.getByTestId("node-registry").getByRole("row", { name: address }),
  ).toBeVisible();

  await expectNoCrash(page);
  await purgeNode(request, address);
});

test("forgets a peer but never the control plane", async ({ page, request }) => {
  const address = "10.42.0.9";
  await purgeNode(request, address);
  const created = await request.post("/api/nodes", {
    data: { name: "spark-doomed", address },
  });
  expect(created.ok()).toBeTruthy();

  await gotoPage(page, "/cluster");
  const registry = page.getByTestId("node-registry");
  await expect(registry.getByRole("row", { name: "spark-doomed" })).toBeVisible();

  await registry.getByRole("button", { name: "Forget spark-doomed" }).click();
  await page.getByRole("button", { name: "Forget", exact: true }).click();

  await expect(registry.getByRole("row", { name: "spark-doomed" })).toHaveCount(0);
  expect((await listNodes(request)).some((n) => n.address === address)).toBeFalsy();

  // The control plane carries no forget button at all.
  const control = (await listNodes(request)).find((n) => n.is_control_plane)!;
  await expect(
    registry.getByRole("button", { name: `Forget ${control.name}` }),
  ).toHaveCount(0);

  await expectNoCrash(page);
});

test("names each diagnostic finding with its remedy", async ({ page, request }) => {
  // The default fleet is healthy and has nothing to say, so a finding is made:
  // a node that reports the same machine-id as the control node.
  const address = "10.42.0.7";
  try {
    const machineId = ((await (await request.get("/api/nodes")).json()) as { machine_id: string }[])[0]
      .machine_id;
    expect(machineId, "the simulated node reports a machine-id").toBeTruthy();
    await addBareNode(request, address, "spark-twin", machineId);

    const response = await request.get("/api/nodes/diagnostics");
    expect(response.ok()).toBeTruthy();
    const { findings } = (await response.json()) as {
      findings: { summary: string; remedy: string; node_ids: string[] }[];
    };
    expect(findings.length, "the shared machine-id is a finding").toBeGreaterThan(0);
    const nodes = await listNodes(request);

    await gotoPage(page, "/cluster");
    // A finding about the fleet is a line above the table; one about a single
    // node is on that node's page. Either way the remedy is one click away.
    for (const finding of findings) {
      let scope = page.getByTestId("node-diagnostics");
      let panel = null;
      if (finding.node_ids.length === 1) {
        const node = nodes.find((n) => n.id === finding.node_ids[0]);
        if (!node) continue;
        await page.getByTestId("node-registry").getByRole("link", { name: node.name, exact: true }).click();
        panel = page.getByTestId(`node-detail-${node.id}`);
        scope = panel;
      }
      const line = scope.getByRole("note").filter({ hasText: finding.summary });
      await expect(line).toBeVisible();
      // A finding without a remedy is a mystery, which is what these exist to stop.
      await line.getByRole("button", { name: "How to fix" }).click();
      await expect(page.getByRole("tooltip")).toContainText(finding.remedy.split(".")[0]);
      await page.keyboard.press("Escape");
      if (panel) await page.goBack();
    }
    await expectNoCrash(page);
  } finally {
    await purgeNode(request, address);
  }
});

test("offers to install the agent on a peer without one, and checks the host key before any secret", async ({
  page,
  request,
}) => {
  const address = "10.42.0.9";
  await addBareNode(request, address, "spark-bare");
  try {
    await gotoPage(page, "/cluster");
    const registry = page.getByTestId("node-registry");
    // The control plane runs its own agent, and so does the simulated peer;
    // only a peer with none gets the action.
    await expect(registry.getByRole("button", { name: /^Install agent on spark-01/ })).toHaveCount(0);
    await expect(registry.getByRole("button", { name: "Install agent on spark-02" })).toHaveCount(0);
    await registry.getByRole("button", { name: "Install agent on spark-bare" }).click();

    const dialog = page.getByRole("dialog", { name: "Install the agent on spark-bare" });
    await expect(dialog).toBeVisible();
    // The seeded peer's SSH user is prefilled; the three ways in are offered.
    await expect(dialog.getByLabel("SSH user *")).toHaveValue("spark");
    await expect(dialog.getByLabel("Password", { exact: true })).toBeVisible();
    await expect(dialog.getByLabel("Private key", { exact: true })).toBeVisible();
    await expect(dialog.getByLabel("The control plane's own key")).toBeVisible();

    // Nothing can be installed until the host key has been seen.
    await dialog.getByLabel("Password *").fill("hunter2");
    await expect(dialog.getByRole("button", { name: "Install agent" })).toBeDisabled();

    // The seeded peer is an address nothing answers on, and the dialog says so
    // rather than pretending: the fingerprint is what the operator confirms,
    // so an unreachable node is an unreachable node.
    await dialog.getByRole("button", { name: "Check host key" }).click();
    // A route that drops packets rather than refusing them is only given up
    // on at the connector's own timeout, ten seconds; the runner is one of
    // those. Wait as long as the backend does.
    await expect(dialog.getByRole("alert")).toContainText(/cannot reach|did not answer/, {
      timeout: 30_000,
    });
    await expect(dialog.getByRole("button", { name: "Install agent" })).toBeDisabled();

    await dialog.getByRole("button", { name: "Later" }).click();
    await expect(dialog).toBeHidden();
    await expectNoCrash(page);
  } finally {
    await purgeNode(request, address);
  }
});

test("shows the fabric card with the ports the simulated agents report", async ({ page }) => {
  await gotoPage(page, "/cluster");
  const card = page.getByTestId("fabric-card");
  await expect(card).toBeVisible();
  await expect(card.getByRole("listitem", { name: "spark-02" })).not.toContainText(
    "No agent has reported this node",
  );
  await expect(card.getByText("enp1s0f0np0").first()).toBeVisible();
  await expectNoCrash(page);
});

test("the fabric card says which nodes no agent has reported, and offers nothing to configure", async ({
  page,
  request,
}) => {
  const address = "10.42.0.8";
  await addBareNode(request, address, "spark-bare");
  try {
    // Every node unreported: what a fleet with no agent connected answers.
    await page.route("**/api/fabric", async (route) => {
      const real = await route.fetch();
      const body = await real.json();
      body.nodes = body.nodes.map((n: object) => ({ ...n, reported: false, ports: [], ib_hca: "" }));
      body.plan = { ...body.plan, nodes: [], problems: [], advice: [], proposed: [] };
      await route.fulfill({ json: body });
    });
    await gotoPage(page, "/cluster");
    const card = page.getByTestId("fabric-card");
    await expect(card).toBeVisible();
    // Unknown ports and nothing to configure: said as such, never as an empty table.
    await expect(card.getByRole("listitem", { name: "spark-bare" })).toContainText(
      "No agent has reported this node",
    );
    await expect(card.getByRole("button", { name: "Configure fabric" })).toBeDisabled();
    await expectNoCrash(page);
  } finally {
    await purgeNode(request, address);
  }
});

test("diagnoses a node, and shows its ports, on its own page", async ({ page }) => {
  await gotoPage(page, "/cluster");
  await page.getByTestId("node-registry").getByRole("link", { name: "spark-02", exact: true }).click();
  const detail = page.locator('[data-testid^="node-detail-"]');
  await expect(detail.getByRole("heading", { level: 1, name: "spark-02" })).toBeVisible();

  await page.getByRole("tab", { name: "Hardware" }).click();
  await expect(detail.getByRole("heading", { name: "Fabric ports" })).toBeVisible();

  // The machine is diagnosed only when somebody
  // runs the checks, because the doctor logs into it.
  await page.getByRole("tab", { name: "Health" }).click();
  await expect(page.getByTestId("doctor-findings")).toHaveCount(0);

  await detail.getByRole("button", { name: "Run checks" }).click();
  // The simulated node's agent answers the checks: a report, not an error.
  await expect(detail.getByTestId("doctor-findings")).toBeVisible({ timeout: 30_000 });
  await expect(detail.getByRole("alert")).toHaveCount(0);

  await page.getByRole("main").getByRole("link", { name: "Nodes", exact: true }).click();
  await expect(page).toHaveURL(/\/cluster$/);
  await expectNoCrash(page);
});

test("a node's page opens from a pasted link, not only from the list", async ({ page, request }) => {
  // Loaded two segments deep, the page used to ask for /cluster/assets/*.js,
  // get index.html back, and render nothing.
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; name: string }[];
  const node = nodes.find((n) => n.name === "spark-02") ?? nodes[0];
  await gotoPage(page, `/cluster/${node.id}`);
  const detail = page.locator(`[data-testid="node-detail-${node.id}"]`);
  await expect(detail.getByRole("heading", { level: 1, name: node.name })).toBeVisible();
  await expectNoCrash(page);
});

test("a node's caches are cleaned from its own page, with its disks", async ({ page, request }) => {
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; name: string }[];
  const node = nodes.find((n) => n.name === "spark-02") ?? nodes[0];
  await gotoPage(page, `/cluster/${node.id}`);
  await page.getByRole("tab", { name: "Storage" }).click();
  await expect(page).toHaveURL(/tab=storage$/);
  await expect(page.getByTestId(`disk-${node.id}-/`)).toBeVisible();
  // This node's caches and no other's.
  await expect(page.getByRole("button", { name: "Clean all on this node" })).toHaveCount(1);
  await page.getByRole("button", { name: "Clean all on this node" }).click();
  await expect(page.getByRole("dialog")).toContainText(node.name);
  await page.keyboard.press("Escape");
  // Back leads to the list, not through the tabs that were opened.
  await page.getByRole("main").getByRole("link", { name: "Nodes", exact: true }).click();
  await expect(page).toHaveURL(/\/cluster$/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expectNoCrash(page);
});

test("a node's page charts its memory pressure, from the simulated node's PSI", async ({ page, request }) => {
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; name: string }[];
  const node = nodes[0];
  // The sampler runs every five seconds; wait for its first readings instead
  // of asserting on a window that has not begun.
  await expect
    .poll(
      async () => {
        const w = (await (await request.get(`/api/nodes/${node.id}/signals`)).json()) as {
          series: unknown[];
        };
        return w.series.length;
      },
      { timeout: 30_000 },
    )
    .toBeGreaterThan(0);
  await gotoPage(page, `/cluster/${node.id}?tab=health`);
  const detail = page.locator(`[data-testid="node-detail-${node.id}"]`);
  await expect(detail.getByRole("heading", { name: "Pressure" })).toBeVisible();
  await expect(detail.getByTestId("node-pressure")).toBeVisible();
  await expectNoCrash(page);
});

test("a node's page has the last minutes of its GPU and memory before anybody looked", async ({ page, request }) => {
  test.setTimeout(90_000);
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; name: string }[];
  const node = nodes[0];
  // Four readings, ten seconds apart, are the fewest a line is drawn from.
  await expect
    .poll(
      async () => {
        const w = (await (await request.get(`/api/memory/history?node_id=${node.id}`)).json()) as {
          nodes: { series: unknown[] }[];
        };
        return w.nodes[0].series.length;
      },
      { timeout: 60_000 },
    )
    .toBeGreaterThan(3);
  await gotoPage(page, `/cluster/${node.id}`);
  const history = page.getByTestId(`node-history-${node.id}`);
  for (const name of [/^GPU utilization/, /^Temperature/, /^Power/, /^Memory/]) {
    await expect(history.getByRole("img", { name })).toBeVisible();
  }
  await page.getByRole("tab", { name: "15 min" }).click();
  await expect(history.getByRole("img", { name: /^GPU utilization/ })).toBeVisible();
  await gotoPage(page, "/");
  await expect(page.getByTestId(`node-card-${node.id}`).getByRole("img", { name: /^GPU utilization/ })).toBeVisible();
  await expectNoCrash(page);
});

test("the fabric card draws the cable between two nodes with what it carries", async ({ page, request }) => {
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; name: string }[];
  const [a, b] = nodes;
  // The plan is given here (no apply has run); the traffic is the simulated
  // ports' own, so the lanes are the two ports a simulated Spark has: a cable
  // whose lane no port reports has no rate, which is the unknown, not zero.
  const lane = (netdev: string, hca: string, subnet: string, host: number, peer: number, name: string) => ({
    port: { hca, netdev, is_up: true, cidr: `${subnet}.${host}/24`, mtu: 9000 },
    assignment: {
      netdev, hca, cidr: `${subnet}.${host}/24`, mtu: 9000, current_cidr: "", current_mtu: 9000, changes: false,
      peers: [{ name, address: `${subnet}.${peer}` }],
    },
  });
  const side = (node: { id: string; name: string }, host: number, peer: number, name: string) => {
    const lanes = [
      lane("enp1s0f0np0", "rocep1s0f0", "192.168.177", host, peer, name),
      lane("enp1s0f1np1", "rocep1s0f1", "192.168.178", host, peer, name),
    ];
    const common = { node_id: node.id, name: node.name, is_control_plane: false };
    return {
      node: { ...common, reported: true, mode: "direct", ports: lanes.map((l) => l.port), ib_hca: "", errors: [], warnings: [] },
      plan: { ...common, status: "configured", assignments: lanes.map((l) => l.assignment), reasons: [], netplan: "", netplan_path: "" },
    };
  };
  const sides = [side(a, 11, 12, b.name), side(b, 12, 11, a.name)];
  await page.route("**/api/fabric", (route) =>
    route.fulfill({
      json: {
        transport: true,
        nodes: sides.map((s) => s.node),
        plan: { mode: "direct", nodes: sides.map((s) => s.plan), problems: [], advice: [], proposed: [] },
      },
    }),
  );
  await gotoPage(page, "/cluster");
  const link = page.getByTestId("fabric-links").getByRole("listitem");
  await expect(link).toHaveCount(1);
  await expect(link).toContainText("Link up");
  // Two readings ten seconds apart make the first rate.
  await expect(link.getByLabel(new RegExp(`^${a.name} to ${b.name}: [0-9.]+ Gbit/s$`))).toBeVisible({ timeout: 40_000 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expectNoCrash(page);
});

test("a node's page lists what its host reported, and says so when it reported nothing", async ({ page, request }) => {
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; name: string }[];
  const node = nodes[0];
  // The poller asks every five seconds: wait until it has read the node's ring
  // so the page can say "none" rather than "not asked yet".
  await expect
    .poll(
      async () => {
        const w = (await (await request.get(`/api/nodes/${node.id}/events`)).json()) as {
          reachable: boolean | null;
        };
        return w.reachable;
      },
      { timeout: 30_000 },
    )
    .toBe(true);
  await gotoPage(page, `/cluster/${node.id}?tab=events`);
  const detail = page.locator(`[data-testid="node-detail-${node.id}"]`);
  await expect(detail.getByRole("heading", { name: "Events" })).toBeVisible();
  await expect(detail.getByTestId("node-events")).toBeVisible();
  await expect(detail.getByText("No events reported.")).toBeVisible();
  await expectNoCrash(page);
});

test("a node's events are paged and searched", async ({ page, request }) => {
  const [node] = (await (await request.get("/api/nodes")).json()) as { id: string }[];
  // The default node reports nothing, so its stored events are given here.
  const all = Array.from({ length: 60 }, (_, i) => ({
    id: 60 - i, node_id: node.id, boot_epoch: 1, seq: 60 - i, kind: "gpu.throttle", source: "sensor", severity: 1,
    pid: 0, comm: "", container_id: "", run_id: "", detail: { reasons: i === 40 ? "sw_thermal_slowdown" : "sw_power_cap" },
    time_unix_ms: 1_798_000_000_000 - i * 60_000, timestamp: "", gap: false,
  }));
  await page.route("**/api/nodes/*/events?*", (route) => {
    const params = new URL(route.request().url()).searchParams;
    const found = all.filter((e) => e.detail.reasons.includes(params.get("q") ?? ""));
    const older = found.filter((e) => e.id < Number(params.get("before_id") ?? Infinity));
    const events = older.slice(0, Number(params.get("limit")));
    return route.fulfill({
      json: {
        node_id: node.id, events, total: found.length, offset: found.length - older.length, limit: 25, oldest_id: 1,
        next_before_id: older.length > events.length ? events[events.length - 1].id : null,
        reachable: true, reason: null, detail: null,
      },
    });
  });
  await gotoPage(page, `/cluster/${node.id}?tab=events`);
  const list = page.getByTestId("node-events");
  await expect(list.getByText("1–25 of 60")).toBeVisible();
  await list.getByRole("button", { name: "Older" }).click();
  await expect(list.getByText("26–50 of 60")).toBeVisible();
  await list.getByRole("searchbox", { name: "Search events" }).fill("thermal");
  await expect(list.getByTestId("node-event")).toHaveCount(1);
  await list.getByRole("button", { name: "Clear" }).click();
  await expect(list.getByText("1–25 of 60")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await expectNoCrash(page);
});
