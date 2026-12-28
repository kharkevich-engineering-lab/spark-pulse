/** A Mac beside a Spark (#522).
 *
 * Only meaningful against a backend started with
 * `SPARK_PULSE_SIM_FLEET=mixed-mac` (`./scripts/run-e2e-tests.sh --fleet
 * mixed-mac`); against any other every test here skips itself, unless
 * `E2E_SIM_FLEET` names this fleet, in which case a missing Mac fails.
 */

import { expect, test, type APIRequestContext } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

interface Node {
  id: string;
  name: string;
  address: string;
  platform?: string;
}

async function findMac(request: APIRequestContext): Promise<Node | undefined> {
  const nodes = (await (await request.get("/api/nodes")).json()) as Node[];
  return nodes.find((n) => n.platform?.startsWith("darwin/"));
}

let mac: Node;

test.beforeEach(async ({ request }) => {
  const found = await findMac(request);
  if (process.env.E2E_SIM_FLEET === "mixed-mac") {
    expect(found, "the mixed-mac backend has no Mac").toBeTruthy();
  }
  test.skip(!found, "needs the mixed-mac fleet");
  mac = found!;
});

test("a Mac's page shows its own readings and nothing of Linux", async ({ page }) => {
  await gotoPage(page, `/cluster/${mac.id}`);
  await expect(page.getByRole("heading", { level: 1, name: mac.name })).toBeVisible();
  await expect(page.getByTestId(`mac-pressure-${mac.id}`)).toContainText("Normal");
  await expect(page.getByText("Apple M6").first()).toBeVisible();
  await expect(page.getByTestId(`gpu-process-${mac.id}-412`)).toContainText("2.4%");
  await expect(page.getByTestId(`memory-shape-${mac.id}`)).toHaveCount(0);
  await page.getByRole("tab", { name: "Health" }).click();
  await expect(page.getByTestId("helper-unit-actions")).toBeVisible();
  await expect(page.getByTestId("helper-unit-serve")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Pressure" })).toHaveCount(0);
  await page.getByRole("tab", { name: "Hardware" }).click();
  await expect(page.getByText("Measured by macOS.").first()).toBeAttached();
  await expect(page.getByRole("heading", { name: "Fabric ports" })).toHaveCount(0);
  await expectNoCrash(page);
});

test("the doctor asks a Mac only what a Mac has", async ({ request }) => {
  const report = (await (await request.get(`/api/nodes/${mac.id}/doctor`)).json()) as {
    findings: { check: string }[];
  };
  const checks = report.findings.map((f) => f.check);
  expect(checks).toEqual(expect.arrayContaining(["unit", "memory-pressure", "sleep", "helper-actions"]));
  const linux = /^(linger|docker|gpu|fabric|helper-serve|helper-caches|swap|tuning|engine-cache|kernel)/;
  expect(checks.filter((c) => linux.test(c))).toEqual([]);
});

test("an engine with no build for a Mac is refused there with the reason", async ({ request }) => {
  const recipes = (await (await request.get("/api/recipes")).json()) as { id: string }[];
  // The bundled recipes are vLLM's, which has no Mac build.
  const recipe = recipes.find((r) => r.id === "bundled/qwen2.5-0.5b-instruct")!;
  const refused = await request.post("/api/deployments/plan", {
    data: { recipe_id: recipe.id, nodes: [mac.address] },
  });
  expect(refused.status()).toBe(400);
  expect((await refused.json()).detail).toContain("has no build for darwin/arm64");
});
