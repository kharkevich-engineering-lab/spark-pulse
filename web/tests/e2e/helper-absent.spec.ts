/** The node page on a node whose agent says no helper is installed (#260).
 *
 * Only meaningful against a backend started with
 * `SPARK_PULSE_SIM_PROFILE=spark-without-helper`
 * (`./scripts/run-e2e-tests.sh --profile spark-without-helper`); against any
 * other every test here skips itself. An absent helper is a node going
 * without, never an error: the page says what is lost, and what the helper
 * would have measured reads as unavailable rather than as zero.
 */

import { expect, test, type APIRequestContext } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

async function peerId(request: APIRequestContext): Promise<string> {
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; is_control_plane: boolean }[];
  const peer = nodes.find((n) => !n.is_control_plane) ?? nodes[0];
  return peer.id;
}

test.beforeEach(async ({ request }) => {
  const id = await peerId(request);
  const helper = await (await request.get(`/api/nodes/${id}/helper`)).json();
  const states = (helper.units as { state: string }[]).map((u) => u.state);
  test.skip(!states.length || states.some((s) => s !== "ABSENT"), "needs the spark-without-helper profile");
});

test("every unit reads not installed, with what the node goes without", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}`);
  const helper = page.getByTestId(`node-helper-${id}`);
  await expect(helper).toBeVisible();
  for (const unit of ["serve", "actions", "caches"]) {
    const row = helper.getByTestId(`helper-unit-${unit}`);
    await expect(row).toHaveAttribute("data-state", "ABSENT");
    await expect(row).toContainText("Not installed");
    await expect(row).toContainText("Without it");
  }
  await expect(helper).not.toContainText("Could not read the helper");
  await expectNoCrash(page);
});

test("stall times are unavailable, not zero, and no probe event appears", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}`);
  await expect(page.getByTestId("node-stalls-unavailable")).toContainText("serve unit is absent");
  const events = page.getByTestId("node-events");
  await expect(events).toBeVisible();
  await expect(events).not.toContainText("OOM kill");
  await expect(events).not.toContainText("Reclaim stall");
  await expectNoCrash(page);
});
