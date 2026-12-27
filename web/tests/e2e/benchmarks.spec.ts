/** Benchmarks: a page of their own, a page for each result, and a way to compare.
 *
 * `/benchmarking` answers "how fast is each model here?": a row per
 * benchmark with the result in words, which opens that benchmark's page. The
 * Runs page keeps only Live and Finished, and the launcher still opens from a
 * run with its target settled.
 *
 * Every assertion is gated on `benchmarking_enabled` in `/api/config`: with
 * the feature off the route goes home, and a spec that assumes it is on would
 * be red on an install that turned it off.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, gotoPage, openRun, purgeDeployments, readConfig } from "./helpers";

const RECIPE_ID = "bundled/qwen3.8-27b";
const RECIPE_NAME = "Qwen3.8-27B";

test.describe.configure({ mode: "default" });

test.afterEach(async ({ request }) => {
  await purgeDeployments(request, RECIPE_ID);
});

async function serve(request: import("@playwright/test").APIRequestContext): Promise<string> {
  const created = await request.post("/api/deployments", {
    data: { recipe_id: RECIPE_ID, name: RECIPE_NAME, params: {} },
  });
  expect(created.ok(), "POST /api/deployments should succeed").toBeTruthy();
  return ((await created.json()) as { id: string }).id;
}

test("is a page of its own, and Runs keeps only Live and Finished", async ({ page, request }) => {
  const config = await readConfig(request);

  await gotoPage(page, "/jobs");
  await expect(page.getByRole("heading", { level: 1, name: "Runs" })).toBeVisible();
  await expect(page.getByRole("tab", { name: /^Benchmarks/ })).toHaveCount(0);

  await gotoPage(page, "/benchmarking");
  if (!config.benchmarking_enabled) {
    // The feature is off, so the route goes home rather than to a blank page.
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    return;
  }
  await expect(page.getByRole("heading", { level: 1, name: "Benchmarks" })).toBeVisible();
  await expect(page.getByRole("button", { name: "New benchmark" })).toBeVisible();
  await expect(page.getByRole("tab", { name: /^Summary/ })).toHaveCount(0);
  await expectNoCrash(page);
});

test("starts a benchmark from the page, reads it, and opens it", async ({ page, request }) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  const id = await serve(request);

  await gotoPage(page, "/benchmarking");
  await page.getByRole("button", { name: "New benchmark" }).click();
  const pick = page.getByRole("dialog");
  await expect(pick).toContainText("Pick the run to measure");
  await pick.getByRole("button", { name: "Continue" }).click();

  // The launcher says what each preset answers, and warns about sharing.
  const launcher = page.getByRole("dialog");
  await expect(launcher.getByTestId("preset-quick")).toBeVisible();
  await expect(launcher.getByTestId("benchmark-shared-warning")).toBeVisible();
  await launcher.getByRole("button", { name: "Run" }).click();

  // It opens the benchmark it started, and the page ends on a sentence.
  await expect(page).toHaveURL(/\/benchmarking\/[^/]+$/);
  const sentence = page.getByTestId("benchmark-sentence");
  await expect(sentence).toContainText(/tok\/s for one user/, { timeout: 60_000 });
  await expect(page.getByTestId("benchmark-figures")).toContainText("Higher is better");
  await expect(page.getByTestId("benchmark-figures")).toContainText("Lower is better");
  await expect(page.getByTestId("benchmark-tests")).toBeVisible();
  await expect(page.getByRole("link", { name: "Open the run" })).toHaveAttribute("href", `/jobs/${id}`);
  await expectNoCrash(page);

  // And it is on the list, said in words.
  await page.getByRole("link", { name: "Benchmarks" }).first().click();
  await expect(page.getByTestId("benchmark-list")).toContainText(RECIPE_NAME);
  await expect(page.getByTestId("benchmark-list")).toContainText(/tok\/s for one user/);
});

test("starts a benchmark from the run, with the target settled", async ({ page, request }) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  const id = await serve(request);

  await gotoPage(page, "/jobs");
  await (await openRun(page, id)).getByRole("button", { name: "Benchmark" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("heading", { name: "Benchmark this run" })).toBeVisible();
  await expect(dialog).toContainText(RECIPE_NAME);
  await expect(dialog.getByPlaceholder("deployment-id")).toHaveCount(0);
  await dialog.getByTestId("preset-users").click();
  const posted = page.waitForRequest(
    (r) => r.method() === "POST" && new URL(r.url()).pathname === "/api/benchmarks",
  );
  await dialog.getByRole("button", { name: "Run" }).click();
  const body = (await posted).postDataJSON() as { params: { concurrency: number[] } };
  expect(body.params.concurrency).toEqual([1, 2, 4, 8]);
  await expect(dialog).toHaveCount(0);
});

test("compares two benchmarks, and says which is better in colour and in words", async ({
  page,
  request,
}) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  const id = await serve(request);

  const ids: string[] = [];
  for (const params of [{}, { concurrency: [1, 2] }]) {
    const started = await request.post("/api/benchmarks", {
      data: { deployment_id: id, recipe_id: RECIPE_ID, recipe_name: RECIPE_NAME, params },
    });
    expect(started.ok(), await started.text()).toBeTruthy();
    const { benchmark_id } = (await started.json()) as { benchmark_id: string };
    ids.push(benchmark_id);
    await expect
      .poll(async () => ((await (await request.get(`/api/benchmarks/${benchmark_id}`)).json()) as { status: string }).status)
      .toBe("completed");
  }

  await gotoPage(page, `/benchmarking/compare?ids=${ids.join(",")}`);
  const table = page.getByTestId("compare-table");
  await expect(table).toBeVisible();
  await expect(table).toContainText("Higher is better");
  await expect(table).toContainText("(base)");
  // The settings differed, and the page says so rather than hide it.
  await expect(page.getByTestId("compare-differs")).toBeVisible();
  await expectNoCrash(page);

  for (const benchmark of ids) await request.delete(`/api/benchmarks/${benchmark}`);
});
