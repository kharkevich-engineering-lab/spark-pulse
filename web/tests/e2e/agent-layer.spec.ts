/** The shell says so when the control plane started without its agent layer. */

import { expect, test } from "@playwright/test";
import { gotoPage } from "./helpers";

test("a down agent layer shows one line with the reason and a repair link", async ({ page }) => {
  await page.route("**/api/config", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({
      response,
      json: { ...body, agent_layer: { available: false, error: "control.term is damaged" } },
    });
  });
  await gotoPage(page, "/");
  const banner = page.getByTestId("agent-layer-banner");
  await expect(banner).toContainText("The agent layer is down: control.term is damaged");
  await expect(banner.getByRole("link", { name: "Repair steps" })).toBeVisible();
});

test("no banner when the agent layer is available", async ({ page }) => {
  await gotoPage(page, "/");
  await expect(page.getByTestId("agent-layer-banner")).toHaveCount(0);
});
