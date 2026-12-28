/** Three nodes cannot share a model's attention heads: the refusal and its way out.
 *
 * Only meaningful against `./scripts/run-e2e-tests.sh --fleet four-sparks`, a
 * control node and three peers; against any other backend it skips, and with
 * `E2E_SIM_FLEET=four-sparks` a missing fleet fails instead.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, listDeployments, openMoreOptions, openRecipe, purgeDeployments } from "./helpers";

test.describe.configure({ mode: "serial" });

const RECIPE_ID = "bundled/qwen2.5-0.5b-instruct";
const RECIPE_NAME = "Qwen2.5-0.5B-Instruct";

test.beforeEach(async ({ request }) => {
  const nodes = (await (await request.get("/api/nodes")).json()) as unknown[];
  if (process.env.E2E_SIM_FLEET === "four-sparks") {
    expect(nodes.length, "the four-sparks backend has four nodes").toBe(4);
  }
  test.skip(nodes.length < 4, "needs the four-sparks fleet");
  await purgeDeployments(request, RECIPE_ID);
});
test.afterEach(async ({ request }) => purgeDeployments(request, RECIPE_ID));

test("three nodes are refused as a model split, and the offered shape clears it", async ({
  page,
  request,
}) => {
  await openRecipe(page, RECIPE_ID, RECIPE_NAME);
  await openMoreOptions(page);

  const rows = page.getByTestId("deploy-node-row");
  await expect(rows).toHaveCount(4);
  for (let i = 0; i < 3; i++) await rows.nth(i).getByRole("checkbox").check();
  await expect(page.getByTestId("deploy-world-size")).toContainText("3 nodes");
  // Ticking the third node proposes the shape that fills it.
  await expect(page.getByLabel("Tensor parallel")).toHaveValue("3");

  // The preview asks by itself, and the split is one of the pre-flight's findings.
  const split = page.getByTestId("preflight-check-fail").filter({ hasText: "Model split" });
  await expect(split).toBeVisible();
  await expect(page.getByTestId("preflight-verdict")).toHaveText("Blocked");

  await page.getByTestId("preflight-use-shape").click();
  await expect(page.getByLabel("Tensor parallel")).toHaveValue("1");
  await expect(page.getByLabel("Pipeline parallel")).toHaveValue("3");
  await expect(page.getByTestId("deploy-occupancy")).toContainText("tp=1 pp=3 uses 3 nodes");
  await expect(page.getByTestId("preflight-check-fail").filter({ hasText: "Model split" })).toHaveCount(0);

  // Nothing was deployed by looking.
  expect(await listDeployments(request)).toHaveLength(0);
  await expectNoCrash(page);
});
