/** A control plane with no agent of its own (#279).
 *
 * Only meaningful against `./scripts/run-e2e-tests.sh --control-only`; against
 * the default backend every test here skips itself.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

interface Node {
  id: string;
  name: string;
  is_control_plane: boolean;
}

test.beforeEach(async ({ request }) => {
  const settings = await (await request.get("/api/settings")).json();
  test.skip(settings.environment?.control_agent !== "off", "needs the control-only backend");
});

test("the node list has peers and no control node", async ({ page, request }) => {
  const nodes = (await (await request.get("/api/nodes")).json()) as Node[];
  expect(nodes.length).toBeGreaterThan(0);
  expect(nodes.some((n) => n.is_control_plane)).toBe(false);

  await gotoPage(page, "/cluster");
  await expect(page.getByRole("heading", { level: 1, name: "Nodes", exact: true })).toBeVisible();
  await expect(page.getByText(nodes[0].name).first()).toBeVisible();
  await expectNoCrash(page);
});

test("the overview shows a card per peer", async ({ page, request }) => {
  const memory = (await (await request.get("/api/memory")).json()) as { nodes: Node[] };
  expect(memory.nodes.length).toBeGreaterThan(0);
  await gotoPage(page, "/");
  for (const node of memory.nodes) {
    await expect(page.getByTestId(`node-card-${node.id}`)).toContainText(node.name);
  }
  await expectNoCrash(page);
});
