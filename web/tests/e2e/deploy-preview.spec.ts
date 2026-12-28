/** Deploy preview: `POST /api/deployments/plan` rendered in the drawer.
 *
 * The preview exists so an operator sees the resolved engine, the exact image
 * and whether it is on the host *before* a deploy silently downloads tens of
 * gigabytes, so those three are what the spec asserts.
 */

import { expect, test } from "@playwright/test";
import { escapeRegExp, expectNoCrash, gotoPage } from "./helpers";

const RECIPE_ID = "bundled/qwen2.5-0.5b-instruct";
const RECIPE_NAME = "Qwen2.5-0.5B-Instruct";

interface DeployPlan {
  engine: string;
  variant: string;
  image_ref: string;
  image_present: boolean;
  image_size_bytes: number;
  model: string;
  port: number;
  launch_command: string;
}

async function openDeployOptions(page: import("@playwright/test").Page) {
  await gotoPage(page, "/recipes");
  await page.getByRole("button", { name: new RegExp(escapeRegExp(RECIPE_NAME)) }).first().click();
  await expect(page.getByRole("heading", { name: RECIPE_NAME, exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Deploy options" }).click();
}

test("offers every engine that can run the recipe, and says why about the rest", async ({
  page,
  request,
}) => {
  // The picker's list is the API's verdict, not "every engine that exists":
  // a recipe declares the engines it was written for, and an engine with no
  // published image cannot run anything at all. Both belong under the picker
  // with their reason rather than missing from it, so both are asserted here.
  const response = await request.get("/api/engines");
  expect(response.ok()).toBeTruthy();
  const { engines } = (await response.json()) as {
    engines: { engine: string; version: string; enabled: boolean; available: boolean }[];
  };
  const detail = await request.get(`/api/recipes/${RECIPE_ID}`);
  expect(detail.ok()).toBeTruthy();
  const { engine_support: support } = (await detail.json()) as {
    engine_support: { engine: string; supported: boolean }[];
  };
  const runs = new Set(support.filter((e) => e.supported).map((e) => e.engine));

  const offered = engines.filter((e) => e.enabled && e.available && runs.has(e.engine));
  const refused = engines.filter((e) => e.enabled && !(e.available && runs.has(e.engine)));
  expect(offered.length, "simulation should offer at least one engine").toBeGreaterThan(0);

  await openDeployOptions(page);

  const picker = page.getByLabel("Engine", { exact: true });
  await expect(picker).toBeVisible();
  const options = await picker.locator("option").allInnerTexts();
  // With the recipe's own fields now, naming its engine when it has one.
  expect(options[0]).toMatch(/recipe default/i);
  for (const engine of offered) {
    expect(options).toContain(`${engine.engine} · ${engine.version}`);
  }
  for (const engine of refused) {
    expect(options).not.toContain(`${engine.engine} · ${engine.version}`);
  }

  if (refused.length > 0) {
    const listed = await page.getByTestId("engines-unavailable").innerText();
    for (const engine of refused) {
      expect(listed).toContain(engine.engine);
    }
  }
});

test("previews a plan with the command, the image and its presence", async ({ page, request }) => {
  const planned = await request.post("/api/deployments/plan", {
    data: { recipe_id: RECIPE_ID, extra_args: [] },
  });
  expect(planned.ok(), "POST /api/deployments/plan should succeed").toBeTruthy();
  const plan = (await planned.json()) as DeployPlan;

  await openDeployOptions(page);
  await page.getByRole("button", { name: "Preview" }).click();

  const rendered = page.getByTestId("deploy-plan");
  await expect(rendered).toBeVisible();

  // Engine and image, exactly as the API resolved them.
  await expect(rendered.getByText(`${plan.engine}/${plan.variant}`, { exact: true })).toBeVisible();
  await expect(rendered.getByText(plan.image_ref, { exact: true })).toBeVisible();
  await expect(rendered.getByText(String(plan.port), { exact: true })).toBeVisible();

  // Whether a deploy would have to download the image first.
  await expect(
    rendered.getByText(plan.image_present ? /^pulled/ : /image not pulled/),
  ).toBeVisible();

  // The command that would actually run.
  const command = rendered.locator("pre");
  await expect(command).toBeVisible();
  await expect(command).toContainText(plan.launch_command);
  await expect(command).toContainText(plan.model);
  await expectNoCrash(page);
});

test("passes extra args through to the previewed command", async ({ page }) => {
  await openDeployOptions(page);

  await page.getByLabel("Extra args").fill("--max-num-seqs 4");
  await page.getByRole("button", { name: "Preview" }).click();

  const rendered = page.getByTestId("deploy-plan");
  await expect(rendered).toBeVisible();
  await expect(rendered.locator("pre")).toContainText("--max-num-seqs 4");
});

/** The deploy form was 673 lines with not one responsive class: two fixed
 *  columns of parallelism inputs, a node selector whose rows could not wrap,
 *  and a plan whose image references and launch command are longer than a
 *  phone is wide. Previewed as well as opened, because the plan block is the
 *  part that widens the page if nothing contains it. Runs in both projects —
 *  at 1280 it is the assertion that the fix cost the desktop nothing. */
test("the deploy form and its preview fit the viewport", async ({ page }) => {
  await openDeployOptions(page);
  await page.getByRole("button", { name: "Preview" }).click();
  await expect(page.getByTestId("deploy-plan")).toBeVisible();

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow, "the page body must not scroll horizontally").toBeLessThanOrEqual(1);
});

/** A typed port is a pin: the plan keeps it as given, and the command carries
 *  it. Empty is the recipe's preference, which the planner may move. */
test("a typed port is the port the preview plans", async ({ page }) => {
  await openDeployOptions(page);

  await page.getByLabel("API port").fill("8123");
  await page.getByRole("button", { name: "Preview" }).click();

  await expect(page.getByTestId("deploy-plan-port")).toHaveText("8123");
  await expect(page.getByTestId("deploy-plan").locator("pre")).toContainText("--port 8123");
});

/** The same run, rendered by the second backend (#164): the manifests and
 *  what the intent could not tell them, on demand and never applied. The YAML
 *  is the widest thing on the page, so it must scroll inside its own box. */
test("renders the previewed run as Kubernetes manifests without applying them", async ({
  page,
}) => {
  await openDeployOptions(page);
  await page.getByRole("button", { name: "Preview" }).click();
  await expect(page.getByTestId("deploy-plan")).toBeVisible();

  await page.getByTestId("kubernetes-render").click();

  const manifests = page.getByTestId("kubernetes-yaml");
  await expect(manifests).toContainText("kind: Deployment");
  await expect(manifests).toContainText("kind: Service");
  await expect(page.getByTestId("kubernetes-findings")).toContainText("gpus-per-rank");
  await expect(page.getByText("Nothing is applied to a cluster.")).toBeVisible();

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow, "the page body must not scroll horizontally").toBeLessThanOrEqual(1);
});

test("a memory refusal offers Deploy anyway, which re-sends the same deploy with skip_memory_fit", async ({
  page,
}) => {
  // The refusal itself is the API's (covered by its own tests); this follows
  // what a person sees and can do about it, at both sizes.
  const bodies: Record<string, unknown>[] = [];
  await page.route("**/api/deployments", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    const body = route.request().postDataJSON() as Record<string, unknown>;
    bodies.push(body);
    if (body.skip_memory_fit) {
      return route.fulfill({ status: 200, json: { id: "sim-forced", status: "starting" } });
    }
    return route.fulfill({
      status: 400,
      json: {
        detail: {
          message: "will not fit here by memory: needs ~62 GB, 18 GB on spark-01. To start it anyway, set skip_memory_fit",
          memory_fit: { reason: "needs ~62 GB, 18 GB on spark-01" },
        },
      },
    });
  });

  await gotoPage(page, "/recipes");
  await page.getByRole("button", { name: new RegExp(escapeRegExp(RECIPE_NAME)) }).first().click();
  await expect(page.getByRole("heading", { name: RECIPE_NAME, exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Deploy", exact: true }).click();

  const modal = page.getByTestId("memory-fit-modal");
  await expect(modal).toContainText("needs ~62 GB, 18 GB on spark-01");
  await expect(modal).toContainText("choose Deploy anyway");
  await expect(modal).toContainText("may fail while loading");
  await expect(modal).not.toContainText("skip_memory_fit");
  const anyway = modal.getByRole("button", { name: "Deploy anyway" });
  await expect(anyway).toBeInViewport();

  await anyway.click();

  await expect(modal).toBeHidden();
  // The dialog closes when the button is pressed; the request reaches the
  // route a moment later, so this is waited for, not read once.
  await expect.poll(() => bodies.length).toBe(2);
  expect(bodies[1]).toEqual({ ...bodies[0], skip_memory_fit: true });
  await expectNoCrash(page);
});
