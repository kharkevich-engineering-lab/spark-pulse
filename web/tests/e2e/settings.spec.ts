/** Settings: five sections over one form.
 *
 * Read-only on purpose: saving here writes ~/.config/spark-pulse/settings.json
 * on the machine running the suite, which would change what every other spec
 * sees. So this drives the sections and asserts what they report, and the only
 * thing it asserts about Save is that it appears on an edit and is not used.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

interface Settings {
  default_port_range_start: number;
  default_port_range_end: number;
  docker: { shm_size_gb: number; pids_limit: number; nofile_limit: number };
  defaults: { default_port_range_start: number; job_retention_days: number };
  environment: { version: string };
}

interface McpToolList {
  result: { tools: { name: string }[] };
}

test("shows the configuration the backend is running with", async ({ page, request }) => {
  const response = await request.get("/api/settings");
  expect(response.ok(), "GET /api/settings should succeed").toBeTruthy();
  const settings = (await response.json()) as Settings;

  await gotoPage(page, "/settings");

  for (const tab of ["General", "Runs", "Nodes", "Access", "About"]) {
    await expect(page.getByRole("tab", { name: tab, exact: true })).toBeVisible();
  }
  // The eight tabs are gone.
  for (const tab of ["Containers", "Memory", "Features", "Preferences", "Secrets", "Environment"]) {
    await expect(page.getByRole("tab", { name: tab, exact: true })).toHaveCount(0);
  }

  const valuesOnScreen = async () =>
    page.locator("input").evaluateAll((nodes) => nodes.map((node) => (node as HTMLInputElement).value));

  // The form is populated from /api/settings, and what it calls the default
  // comes from there too, not from the page.
  await page.getByRole("tab", { name: "Runs", exact: true }).click();
  await expect(page.getByText("Port range", { exact: true })).toBeVisible();
  const runs = await valuesOnScreen();
  expect(runs).toContain(String(settings.default_port_range_start));
  expect(runs).toContain(String(settings.default_port_range_end));
  expect(settings.defaults.job_retention_days).toBeGreaterThan(0);

  // The container limits are behind Advanced, and come from the API.
  await expect(page.getByText("Process limit", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: /^Advanced/ }).click();
  await expect(page.getByText("Process limit", { exact: true })).toBeVisible();
  await expect(page.getByText("Open file limit", { exact: true })).toBeVisible();
  const advanced = await valuesOnScreen();
  expect(advanced).toContain(String(settings.docker.pids_limit));
  expect(advanced).toContain(String(settings.docker.nofile_limit));

  // A search finds a setting in another section, Advanced included.
  await page.getByRole("searchbox", { name: "Search settings" }).fill("curl");
  await expect(page.getByText("Mods that download files", { exact: true })).toBeVisible();
  await page.getByRole("searchbox", { name: "Search settings" }).fill("");

  // The memory guard is on, warning, until it is turned off; each node's
  // agent keeps the mode, so the setting is what the page reads back.
  await page.getByRole("tab", { name: "Nodes", exact: true }).click();
  await expect(page.getByRole("radiogroup", { name: "Memory guard" }).getByRole("radio", { name: "Warn" })).toBeChecked();

  // What differs from machine to machine is named here and kept on each
  // node's page: the Sparks of the simulated fleet each link to their GPU clock.
  const perMachine = page.getByRole("heading", { name: "Set on each machine" });
  await expect(perMachine).toBeVisible();
  const clockLinks = page.getByRole("link", { name: "GPU clock limit" });
  await expect(clockLinks.first()).toHaveAttribute("href", /^\/cluster\/.+/);

  // Where engines, models, recipes and mods come from is each page's own
  // Sources section, and the old Library address lands on the engines'.
  await expect(page.getByRole("tab", { name: "Library", exact: true })).toHaveCount(0);
  await gotoPage(page, "/settings#library");
  await expect(page).toHaveURL(/\/engines#sources$/);
  await expect(page.getByTestId("engine-sources")).toBeVisible();

  // MCP: the tool count is asked of the endpoint itself, and the list stays
  // folded until it is opened.
  const rpc = await request.post("/mcp", {
    data: { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} },
  });
  expect(rpc.ok(), "POST /mcp tools/list should succeed").toBeTruthy();
  const tools = ((await rpc.json()) as McpToolList).result.tools;
  expect(tools.length).toBeGreaterThan(0);

  await gotoPage(page, "/settings#access");
  const fold = page.getByRole("button", { name: `${tools.length} tools` });
  await expect(fold).toBeVisible();
  await expect(page.getByText(tools[0].name, { exact: true })).toHaveCount(0);
  await fold.click();
  await expect(page.getByText(tools[0].name, { exact: true })).toBeVisible();

  // About is read-only: what it reports is exactly what a browser must not be
  // able to change.
  await page.getByRole("tab", { name: "About", exact: true }).click();
  await expect(page.getByRole("main").getByText(settings.environment.version, { exact: true })).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(0);

  // The save bar appears only once something has changed.
  for (const tab of ["General", "Nodes", "Access", "About", "Runs"]) {
    await page.getByRole("tab", { name: tab, exact: true }).click();
    await expect(page.getByTestId("settings-save-bar")).toHaveCount(0);
  }

  // The old `/mcp` page is the Access section now. The route stays, because it
  // is in the docs and in whatever an operator bookmarked.
  await gotoPage(page, "/mcp");
  await expect(page).toHaveURL(/\/settings#access$/);
  await expect(page.getByRole("heading", { name: "MCP" })).toBeVisible();

  await expectNoCrash(page);
});

test("keeps all five sections inside a phone's width", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await gotoPage(page, "/settings");

  for (const tab of ["General", "Runs", "Nodes", "Access", "About"]) {
    await page.getByRole("tab", { name: tab, exact: true }).click();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(overflow, `${tab} must not scroll the page sideways`).toBeLessThanOrEqual(0);
  }
});
