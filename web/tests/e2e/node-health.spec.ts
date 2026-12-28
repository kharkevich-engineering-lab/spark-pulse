/** What the background health sweep found, on the node's own page (#271).
 *
 * The sweep reads the doctor's light checks through each node's agent. The
 * simulated backend's nodes answer no read through the plain mock service, so
 * the sweep's result is stood in for here, at the one route the page reads:
 * what is pinned is that the page shows a finding with its way to the doctor,
 * and that a node that could not be asked says so rather than reading healthy.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

async function firstNodeId(request: import("@playwright/test").APIRequestContext): Promise<string> {
  const response = await request.get("/api/nodes");
  expect(response.ok()).toBeTruthy();
  const nodes = (await response.json()) as { id: string }[];
  expect(nodes.length).toBeGreaterThan(0);
  return nodes[0].id;
}

test("the node page shows a sweep finding and offers the doctor", async ({ page, request }) => {
  const id = await firstNodeId(request);
  await page.route(`**/api/nodes/${id}/health`, (route) =>
    route.fulfill({
      json: {
        node_id: id,
        checked_at: 1_700_000_000,
        stale: false,
        reason: "",
        swept: true,
        findings: [
          {
            check: "time-sync",
            status: "broken",
            detail: "the clock is not synchronised",
            channel: "agent",
            verdict: "fixable-here",
            remedy: "sudo timedatectl set-ntp true",
          },
        ],
      },
    }),
  );
  await gotoPage(page, `/cluster/${id}`);
  const sweep = page.getByTestId(`node-sweep-${id}`);
  await expect(sweep).toContainText("the clock is not synchronised");
  // It opens the tab the doctor is on.
  await sweep.getByRole("button", { name: "Open the doctor" }).click();
  await expect(page).toHaveURL(/tab=health$/);
  await expect(page.getByRole("heading", { name: "Doctor" })).toBeVisible();
  await expectNoCrash(page);
});

test("a node the sweep could not ask is stale, not healthy", async ({ page, request }) => {
  const id = await firstNodeId(request);
  await page.route(`**/api/nodes/${id}/health`, (route) =>
    route.fulfill({
      json: {
        node_id: id,
        checked_at: null,
        stale: true,
        reason: "no answer within 20s",
        swept: true,
        findings: [],
      },
    }),
  );
  await gotoPage(page, `/cluster/${id}`);
  await expect(page.getByTestId(`node-sweep-stale-${id}`)).toContainText("no answer within 20s");
  await expect(page.getByText("No findings.")).toHaveCount(0);
  await expectNoCrash(page);
});
