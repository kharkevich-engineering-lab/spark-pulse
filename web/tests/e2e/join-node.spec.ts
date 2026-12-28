/** Join a node without SSH: mint, copy, then admit or deny what arrives.
 *
 * Simulation only: a token whose name starts with `sim-` makes the simulated
 * node redeem it a moment later, so a node shows up under Awaiting approval
 * without anything running on a real machine. Run on its own port:
 * `./scripts/run-e2e-tests.sh --port 8191 --file join-node.spec.ts`.
 */

import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

test.describe.configure({ mode: "serial" });

// A test waits many seconds between its first call and its last purge, and the
// server closes a connection that idles for 5 s: reusing it is a "socket hang
// up". These calls ask for a connection of their own.
const ONCE = { headers: { connection: "close" } };

async function purge(request: APIRequestContext, name: string): Promise<void> {
  const nodes = (await (await request.get("/api/nodes", ONCE)).json()) as { id: string; name: string; is_control_plane: boolean }[];
  for (const node of nodes) {
    if (node.name === name && !node.is_control_plane) await request.delete(`/api/nodes/${node.id}`, ONCE);
  }
}

async function mint(page: Page, name: string): Promise<void> {
  await gotoPage(page, "/cluster");
  await page.getByRole("button", { name: "Join a node" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Name").fill(name);
  await dialog.getByRole("button", { name: "Create command" }).click();
  await expect(dialog.getByTestId("join-command")).toContainText("curl");
  await dialog.getByRole("button", { name: "Done" }).click();
}

test("a minted token brings a node that can be admitted", async ({ page, request }) => {
  await purge(request, "sim-admit");
  await mint(page, "sim-admit");

  const row = page.locator('[data-testid^="awaiting-row-"]', { hasText: "sim-admit" });
  await expect(row).toBeVisible({ timeout: 20_000 });
  await row.getByRole("button", { name: "Admit sim-admit" }).click();
  await expect(row).toBeHidden();
  await expect(page.getByRole("row", { name: /sim-admit/ })).toBeVisible();
  await expectNoCrash(page);
  await purge(request, "sim-admit");
});

test("a node can be denied after confirming", async ({ page, request }) => {
  await purge(request, "sim-deny");
  await mint(page, "sim-deny");

  const row = page.locator('[data-testid^="awaiting-row-"]', { hasText: "sim-deny" });
  await expect(row).toBeVisible({ timeout: 20_000 });
  await row.getByRole("button", { name: "Deny sim-deny" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Deny" }).click();
  await expect(row).toBeHidden();
  await expectNoCrash(page);
  await purge(request, "sim-deny");
});
