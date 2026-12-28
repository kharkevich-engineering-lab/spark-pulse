/** The node page on a node whose agent says no helper is installed (#260).
 *
 * Only meaningful against a backend started with
 * `SPARK_PULSE_SIM_PROFILE=spark-without-helper`
 * (`./scripts/run-e2e-tests.sh --profile spark-without-helper`); against any
 * other every test here skips itself, unless `E2E_SIM_PROFILE` names this
 * profile, in which case a backend that does not match fails. An absent
 * helper is a node going without, never an error: the page says what is lost,
 * and what the helper would have measured reads as unavailable rather than as
 * zero.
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
  const response = await request.get(`/api/nodes/${id}/helper`);
  expect(response.ok(), `GET /api/nodes/${id}/helper answered ${response.status()}`).toBeTruthy();
  const helper = (await response.json()) as { units?: { state: string }[] };
  const states = (helper.units ?? []).map((u) => u.state);
  const matches = states.length > 0 && states.every((s) => s === "ABSENT");
  // Asked for by name (run-e2e-tests.sh --profile, or CI): a mismatch fails.
  if (process.env.E2E_SIM_PROFILE === "spark-without-helper") {
    expect(matches, `the spark-without-helper backend reports [${states.join(", ")}], not every unit ABSENT`).toBe(true);
  }
  test.skip(!matches, "needs the spark-without-helper profile");
});

test("every unit reads not installed, with what the node goes without", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}?tab=health`);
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
  await gotoPage(page, `/cluster/${id}?tab=health`);
  await expect(page.getByTestId("node-stalls-unavailable")).toContainText("serve unit is absent");
  await page.getByRole("tab", { name: "Events" }).click();
  const events = page.getByTestId("node-events");
  await expect(events).toBeVisible();
  await expect(events).not.toContainText("OOM kill");
  await expect(events).not.toContainText("Reclaim stall");
  await expectNoCrash(page);
});

test("the GPU clock card says there is no helper to set a limit", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}?tab=hardware`);
  const card = page.getByTestId(`gpu-clock-${id}`);
  await expect(card).toContainText("This node has no helper, which sets the limit.");
  await expect(card.getByRole("button")).toHaveCount(0);
  await expectNoCrash(page);
});
