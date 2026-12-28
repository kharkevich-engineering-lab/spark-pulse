/** Choosing the machine a run goes to: by hand, or the one with room.
 *
 * The simulated fleet is a control node and one peer. A run that names a node
 * goes there, the peer alone as well as the control node; a run that names
 * none goes where the pre-flight finds room, and says so.
 */

import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { escapeRegExp, expectNoCrash, gotoPage, listDeployments, purgeDeployments } from "./helpers";

test.describe.configure({ mode: "serial" });

const RECIPE_ID = "bundled/qwen2.5-0.5b-instruct";
const RECIPE_NAME = "Qwen2.5-0.5B-Instruct";
/** Another recipe, so the one under test is not already running. */
const OCCUPANT_ID = "bundled/qwen3.8-27b";
const CONTROL = "192.168.1.100";
const PEER = "10.0.0.11";

async function openDeployOptions(page: Page): Promise<void> {
  await gotoPage(page, "/recipes");
  await page.getByRole("button", { name: new RegExp(escapeRegExp(RECIPE_NAME)) }).first().click();
  await expect(page.getByRole("heading", { name: RECIPE_NAME, exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Deploy options" }).click();
  await expect(page.getByTestId("deploy-node-selector")).toBeVisible();
}

async function deployedOn(request: APIRequestContext): Promise<string[] | null | undefined> {
  const created = (await listDeployments(request)).filter((d) => d.recipe_id === RECIPE_ID);
  expect(created, "the deploy should have created exactly one run").toHaveLength(1);
  return (created[0] as { nodes?: string[] | null }).nodes;
}

test.beforeEach(async ({ request }) => {
  await purgeDeployments(request, RECIPE_ID);
  await purgeDeployments(request, OCCUPANT_ID);
});
test.afterEach(async ({ request }) => {
  await purgeDeployments(request, RECIPE_ID);
  await purgeDeployments(request, OCCUPANT_ID);
});

test("the second node can be picked alone", async ({ page, request }) => {
  await openDeployOptions(page);
  const auto = page.getByTestId("deploy-node-auto").getByRole("radio");
  await expect(auto).toBeChecked();

  await page
    .getByTestId("deploy-node-row")
    .filter({ hasText: PEER })
    .getByRole("checkbox")
    .check();
  await expect(auto).not.toBeChecked();
  await expect(page.getByTestId("deploy-world-size")).toHaveText("1 node, ranks 0-0");

  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect(page.getByRole("heading", { name: RECIPE_NAME, exact: true })).toHaveCount(0);
  expect(await deployedOn(request)).toEqual([PEER]);
  await expectNoCrash(page);
});

test("automatic shows where it goes and why, and goes to the node with room", async ({
  page,
  request,
}) => {
  // Something already on the control node: it has less room than the peer.
  const first = await request.post("/api/deployments", {
    data: { recipe_id: OCCUPANT_ID, name: "occupant", skip_preflight: true },
  });
  expect(first.ok(), await first.text()).toBeTruthy();

  await openDeployOptions(page);
  const line = page.getByTestId("deploy-node-auto-line");
  await expect(line).toContainText("spark-02");
  await expect(line).toContainText("left after the run");

  // Each node says what is free and what runs there.
  const figures = page.getByTestId("deploy-node-figures");
  await expect(figures).toHaveCount(2);
  await expect(figures.first()).toContainText("free");

  // What was shown is what is sent.
  await page.getByRole("button", { name: "Preview" }).click();
  await expect(page.getByTestId("deploy-plan")).toBeVisible();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();
  await expect(page.getByRole("heading", { name: RECIPE_NAME, exact: true })).toHaveCount(0);

  const runs = (await listDeployments(request)).filter((d) => d.recipe_id === RECIPE_ID);
  expect(runs).toHaveLength(1);
  expect((runs[0] as { nodes?: string[] }).nodes).toEqual([PEER]);
  await expectNoCrash(page);
});

test("a call that names no node is placed, and the answer says where", async ({ request }) => {
  const first = await request.post("/api/deployments", {
    data: { recipe_id: OCCUPANT_ID, name: "occupant", skip_preflight: true },
  });
  expect(first.ok()).toBeTruthy();
  const second = await request.post("/api/deployments", {
    data: { recipe_id: RECIPE_ID, name: "placed" },
  });
  expect(second.ok(), await second.text()).toBeTruthy();
  const body = await second.json();
  expect(body.nodes).toEqual([PEER]);
  expect(body.placement.reason).toContain("spark-02");
  // Naming the control node alone is the unnamed solo run it always was.
  const plan = await request.post("/api/deployments/plan", {
    data: { recipe_id: RECIPE_ID, nodes: [CONTROL] },
  });
  expect((await plan.json()).nodes).toEqual([]);
});
