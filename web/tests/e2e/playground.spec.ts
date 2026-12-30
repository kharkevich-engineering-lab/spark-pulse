/** Playground: try a running model from the app, and check that it works.
 *
 * The simulated engine answers every kind, so this runs the real page against
 * the real routes end to end. Gated on `playground_enabled` in `/api/config`:
 * with the feature off the route goes home.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, gotoPage, purgeDeployments, readConfig } from "./helpers";

const RECIPE_ID = "bundled/qwen3.8-27b";

test.describe.configure({ mode: "default" });

test.afterEach(async ({ request }) => {
  await purgeDeployments(request, RECIPE_ID);
});

async function serve(request: import("@playwright/test").APIRequestContext): Promise<string> {
  const created = await request.post("/api/deployments", {
    data: { recipe_id: RECIPE_ID, name: "Qwen3.8-27B", params: {} },
  });
  expect(created.ok(), "POST /api/deployments should succeed").toBeTruthy();
  const id = ((await created.json()) as { id: string }).id;
  await expect
    .poll(async () => ((await (await request.get(`/api/deployments/${id}`)).json()) as { phase: string }).phase, { timeout: 30000 })
    .toBe("running");
  return id;
}

test("with nothing running, says so and points to Recipes", async ({ page, request }) => {
  const config = await readConfig(request);
  await gotoPage(page, "/playground");
  if (!config.playground_enabled) {
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    return;
  }
  await expect(page.getByRole("heading", { level: 1, name: "Playground" })).toBeVisible();
  await expect(page.getByText("No run is ready to try.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Open Recipes" })).toBeVisible();
  await expectNoCrash(page);
});

test("checks a model and talks to it, and Try it on the run opens this page", async ({ page, request }) => {
  const config = await readConfig(request);
  test.skip(!config.playground_enabled, "the playground is off on this backend");
  const id = await serve(request);

  await gotoPage(page, `/jobs/${id}`);
  await page.getByRole("button", { name: "Try it" }).click();
  await expect(page).toHaveURL(new RegExp(`/playground\\?run=${id}`));
  await expect(page.getByTestId("chat-panel")).toBeVisible();

  await page.getByRole("button", { name: "Check this model" }).click();
  await expect(page.getByTestId("check-verdict")).toHaveAttribute("data-verdict", "works");

  const box = page.getByLabel("Message");
  await box.fill("Hello there");
  await box.press("Shift+Enter");
  await box.press("Enter");
  await expect(page.getByTestId("chat-figures")).toBeVisible();
  await expect(page.getByTestId("chat-log")).toContainText("Hello there");
  await expect(page.getByTestId("chat-log")).toContainText("simulated engine");

  // An answer is drawn from its Markdown, and the log scrolls on its own.
  await box.fill("Show me markdown");
  await box.press("Enter");
  const log = page.getByTestId("chat-log");
  await expect(log.getByRole("table")).toBeVisible();
  await expect(log.getByTestId("answer-code").first()).toBeVisible();
  await expect(page.getByTestId("chat-figures")).toHaveCount(2);
  expect(await log.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(40);
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);

  // The conversation is kept in this browser: it is there after another page
  // and after a reload, and the page says how much it holds.
  await page.goBack();
  await expect(page.getByRole("button", { name: "Try it" })).toBeVisible();
  await page.goForward();
  await expect(page.getByTestId("chat-log")).toContainText("Hello there");
  await expect(page.getByTestId("playground-kept")).toContainText(/kept in this browser.*now/);
  await page.reload();
  await expect(page.getByTestId("chat-log")).toContainText("Hello there");

  // One button forgets it, after asking, and a reload does not bring it back.
  await page.getByRole("button", { name: "Clear this history" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Clear this history" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByTestId("chat-log")).toBeEmpty();
  await page.reload();
  await expect(page.getByTestId("chat-log")).toBeEmpty();
  await expectNoCrash(page);
});
