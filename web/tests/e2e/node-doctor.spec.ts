/** The doctor on a node's own page, for a node in a mixed state (#273).
 *
 * The simulated nodes have no agent to answer the doctor's reads, so the two
 * routes the dialog uses are stood in for: what is pinned is how the page
 * lays a report out. Findings sit under their category with the worst status
 * in the header, a repair says how it was carried out, a setting waiting on a
 * reboot is a banner, the sudo password is asked for only when the plan has an
 * SSH step that needs it, and the history is a disclosure.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

const finding = (check: string, status: string, category: string, extra: Record<string, unknown> = {}) => ({
  check,
  status,
  detail: `${check} reads ${status}`,
  channel: "agent",
  verdict: status === "ok" ? "nothing-to-do" : "fixable-here",
  remedy: "",
  category,
  tier: "light",
  ...extra,
});

const plan = (check: string, over: Record<string, unknown> = {}) => ({
  check,
  repair: check,
  transport: "helper",
  needs_ssh: false,
  needs_password: false,
  disruptive: false,
  reversible: true,
  needs_reboot: false,
  line: "",
  ...over,
});

async function firstNodeId(request: import("@playwright/test").APIRequestContext): Promise<string> {
  const response = await request.get("/api/nodes");
  expect(response.ok()).toBeTruthy();
  const nodes = (await response.json()) as { id: string; is_control_plane: boolean }[];
  // A peer: the control node is repaired by a line, with no button to press.
  const peer = nodes.find((n) => !n.is_control_plane) ?? nodes[0];
  return peer.id;
}

test("the doctor groups findings, shows how a repair ran and offers the password only where it may be used", async ({
  page,
  request,
}) => {
  const id = await firstNodeId(request);
  const report = (over: Record<string, unknown>) => ({
    node_id: id,
    host: "10.0.0.11",
    channels: ["agent"],
    healthy: false,
    findings: [
      finding("docker-socket", "broken", "runtime"),
      finding("clock", "warn", "host"),
      finding("disk", "warn", "host"),
      finding("cma-signature", "warn", "kernel", { reading: "kernel_fix_pending:kho-off" }),
      finding("unit", "ok", "agent"),
    ],
    repairs: [],
    repairs_plan: [plan("docker-socket"), plan("clock")],
    ...over,
  });
  await page.route(`**/api/nodes/${id}/doctor`, (route) => {
    if (route.request().method() === "POST") {
      return route.fulfill({
        json: report({
          findings: [finding("unit", "ok", "agent")],
          healthy: true,
          repairs: [{ check: "docker-socket", action: "restart docker", applied: true, detail: "restarted", via: "helper" }],
          repairs_plan: [],
        }),
      });
    }
    return route.fulfill({ json: report({}) });
  });
  await page.route(`**/api/nodes/${id}/doctor/history**`, (route) =>
    route.fulfill({
      json: { node_id: id, events: [], total: 0, limit: 25, next_before_seq: null, max_per_node: 1000, retention_days: 30 },
    }),
  );

  await gotoPage(page, `/cluster/${id}?tab=health`);
  await page.getByRole("button", { name: "Run checks" }).click();

  const findings = page.getByTestId("doctor-findings");
  await expect(findings).toBeVisible();
  // Worst first, named in words.
  await expect(page.getByTestId("doctor-problems").getByRole("listitem").first()).toContainText("Docker access");
  // What passed stays folded, under no header of its own.
  await expect(page.getByTestId("doctor-group-agent")).toHaveCount(0);
  await expect(page.getByTestId("doctor-reboot-banner")).toContainText("Kernel memory pool");
  // The kernel setting can be taken away by a click, which may need SSH.
  await expect(page.getByLabel("sudo password")).toHaveCount(1);

  await page.getByRole("button", { name: "Repair what is fixable" }).click();
  await expect(page.getByTestId("doctor-via-docker-socket")).toContainText("by the helper");

  // The history is a disclosure, read only when opened.
  await expect(page.getByTestId("doctor-history")).toHaveCount(0);
  await page.getByRole("button", { name: "Show history" }).click();
  await expect(page.getByTestId("doctor-history")).toBeVisible();
  await expectNoCrash(page);
});

test("the sudo password is asked for when the plan has an SSH step that needs one", async ({ page, request }) => {
  const id = await firstNodeId(request);
  await page.route(`**/api/nodes/${id}/doctor`, (route) =>
    route.fulfill({
      json: {
        node_id: id,
        host: "10.0.0.11",
        channels: ["agent", "ssh"],
        healthy: false,
        findings: [finding("docker-socket", "broken", "runtime")],
        repairs: [],
        repairs_plan: [plan("docker-socket", { transport: "ssh", needs_ssh: true, needs_password: true })],
      },
    }),
  );
  await gotoPage(page, `/cluster/${id}?tab=health`);
  await page.getByRole("button", { name: "Run checks" }).click();
  await expect(page.getByLabel("sudo password")).toBeVisible();
  await expectNoCrash(page);
});

test("a node whose repairs all ride the helper is asked for no password", async ({ page, request }) => {
  const id = await firstNodeId(request);
  await page.route(`**/api/nodes/${id}/doctor`, (route) =>
    route.fulfill({
      json: {
        node_id: id,
        host: "10.0.0.11",
        channels: ["agent"],
        healthy: false,
        findings: [finding("docker-socket", "broken", "runtime")],
        repairs: [],
        repairs_plan: [plan("docker-socket")],
      },
    }),
  );
  await gotoPage(page, `/cluster/${id}?tab=health`);
  await page.getByRole("button", { name: "Run checks" }).click();
  await expect(page.getByRole("button", { name: "Repair what is fixable" })).toBeVisible();
  await expect(page.getByLabel("sudo password")).toHaveCount(0);
  await expectNoCrash(page);
});
