/** The assistant: ask a running model from any page, and let it do the work.
 *
 * The simulated model picks tools by keywords; the loop, the tools, the
 * approvals and the kept conversations are the real ones.
 */

import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

test.describe.configure({ mode: "default" });

/** Its engine arguments turn tool calling on. */
const RECIPE = "bundled/qwen3.5-35b-a3b-fp8";

async function clean(request: APIRequestContext): Promise<void> {
  const runs = (await (await request.get("/api/deployments")).json()) as { id: string }[];
  for (const run of runs) await request.delete(`/api/deployments/${run.id}?remove=true`);
  await request.delete("/api/assistant/conversations");
  await request.delete("/api/assistant/memory");
}

async function serve(request: APIRequestContext): Promise<string> {
  const created = await request.post("/api/deployments", { data: { recipe_id: RECIPE, allow_missing_model: true } });
  expect(created.ok(), "POST /api/deployments should succeed").toBeTruthy();
  await expect
    .poll(async () => ((await (await request.get("/api/assistant")).json()) as { chosen: string | null }).chosen, { timeout: 30_000 })
    .not.toBeNull();
  return ((await created.json()) as { id: string }).id;
}

async function open(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(page.getByTestId("assistant-panel")).toBeVisible();
}

async function say(page: Page, text: string): Promise<void> {
  const box = page.getByRole("textbox", { name: "Message to the assistant" });
  await expect(box).toBeEnabled();
  await box.fill(text);
  await box.press("Enter");
}

test.beforeEach(({ request }) => clean(request));
test.afterEach(({ request }) => clean(request));

test("with no model running, says what to do", async ({ page }) => {
  await gotoPage(page, "/");
  await open(page);
  const panel = page.getByTestId("assistant-panel");
  await expect(panel).toContainText("To continue, run a chat model.");
  await expect(page.getByRole("textbox", { name: "Message to the assistant" })).toBeDisabled();
  await panel.getByRole("button", { name: "Open Recipes" }).click();
  await expect(page).toHaveURL(/\/recipes$/);
  await expectNoCrash(page);
});

test("answers from any page, and keeps the conversation across pages and reloads", async ({ page, request }) => {
  const id = await serve(request);
  await gotoPage(page, "/");
  await open(page);
  await say(page, "What is running?");
  const log = page.getByTestId("assistant-log");
  await expect(log).toContainText("One running");
  await expect(log.getByRole("button", { name: /List runs/ })).toBeVisible();
  // A run it names leads to its page.
  await log.getByRole("table").getByRole("link").click();
  await expect(page).toHaveURL(new RegExp(`/jobs/${id}$`));

  await page.reload();
  await open(page);
  await page.getByRole("button", { name: "History and memory" }).click();
  await page.getByRole("button", { name: /^What is running\?/ }).click();
  await expect(page.getByTestId("assistant-log")).toContainText("One running");
  await expectNoCrash(page);
});

test("asks before it stops a run: no leaves it up, yes stops it", async ({ page, request }) => {
  const id = await serve(request);
  const phase = async () => ((await (await request.get(`/api/deployments/${id}`)).json()) as { phase: string }).phase;
  await gotoPage(page, `/jobs/${id}`);
  await open(page);

  await say(page, "Stop this run");
  const card = page.getByTestId("assistant-approval");
  await expect(card).toContainText("Stopping it ends this conversation.");
  expect(await phase()).toBe("running");
  await card.getByRole("button", { name: "Don't" }).click();
  await expect(page.getByTestId("assistant-log")).toContainText("stays up");
  expect(await phase()).toBe("running");

  await say(page, "Stop this run");
  await page.getByTestId("assistant-approval").getByRole("button", { name: "Approve" }).click();
  await expect.poll(phase, { timeout: 20_000 }).toBe("stopped");
  // The run that answered is gone: what was said stays, and what to do is said.
  await expect(page.getByTestId("assistant-nobody")).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId("assistant-log")).toContainText("stays up");
  await expectNoCrash(page);
});

test("remembers what it is told, and forgets it", async ({ page, request }) => {
  await serve(request);
  await gotoPage(page, "/");
  await open(page);
  await say(page, "Remember that I prefer small models");
  await expect(page.getByTestId("assistant-log")).toContainText("Noted.");

  await page.getByRole("button", { name: "New conversation" }).click();
  await say(page, "What do you remember?");
  await expect(page.getByTestId("assistant-log")).toContainText("I prefer small models");

  await page.getByRole("button", { name: "History and memory" }).click();
  await page.getByRole("tab", { name: "Memory" }).click();
  await page.getByRole("button", { name: "Forget: I prefer small models" }).click();
  await expect(page.getByRole("button", { name: /^Forget:/ })).toHaveCount(0);
  await expectNoCrash(page);
});
