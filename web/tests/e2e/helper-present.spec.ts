/** The node page with the privileged helper installed and answering (#260).
 *
 * Only meaningful against a backend started with
 * `SPARK_PULSE_SIM_PROFILE=spark-with-helper`
 * (`./scripts/run-e2e-tests.sh --profile spark-with-helper`); against any other
 * every test here skips itself, unless `E2E_SIM_PROFILE` names this profile,
 * in which case a backend that does not match fails. Nothing is stubbed: the
 * units, the eBPF events and the stall summaries are the profile's, through
 * the simulated agent.
 */

import { expect, test, type APIRequestContext } from "@playwright/test";
import { expectNoCrash, gotoPage, purgeDeployments } from "./helpers";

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
  const matches = states.length > 0 && states.every((s) => s === "RUNNING");
  // Asked for by name (run-e2e-tests.sh --profile, or CI): a mismatch fails.
  if (process.env.E2E_SIM_PROFILE === "spark-with-helper") {
    expect(matches, `the spark-with-helper backend reports [${states.join(", ")}], not every unit RUNNING`).toBe(true);
  }
  test.skip(!matches, "needs the spark-with-helper profile");
});

test("every unit is running and nothing asks for an install", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}?tab=health`);
  const helper = page.getByTestId(`node-helper-${id}`);
  await expect(helper).toBeVisible();
  for (const unit of ["serve", "actions", "caches"]) {
    await expect(helper.getByTestId(`helper-unit-${unit}`)).toHaveAttribute("data-state", "RUNNING");
  }
  await expect(helper).toContainText("Running");
  await expect(helper).not.toContainText("Not installed");
  await expect(helper).not.toContainText("Without it");
  await expectNoCrash(page);
});

test("the probes' events and the stall times are on the page", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}?tab=events`);
  const events = page.getByTestId("node-events");
  await expect(events).toContainText("OOM kill");
  await expect(events).toContainText("Reclaim stall");
  await expect(events).toContainText("RDMA registration failed");
  await page.getByRole("tab", { name: "Health" }).click();
  await expect(page.getByTestId("node-pressure")).toBeVisible();
  await expect(page.getByTestId("node-stalls-unavailable")).toHaveCount(0);
  await expectNoCrash(page);
});

test("the helper can be reinstalled from the page, and the host key is shown first", async ({ page, request }) => {
  const id = await peerId(request);
  await page.route(`**/api/nodes/${id}/host-key*`, (route) =>
    route.fulfill({ json: { host: "10.0.0.2", port: 22, algorithm: "ssh-ed25519", fingerprint: "SHA256:shown-first" } }),
  );
  await page.route(`**/api/nodes/${id}/helper/install`, (route) =>
    route.fulfill({ json: { status: "installed", reason: "", refused: "", version: "9.9.9", notes: [], concessions: [] } }),
  );
  await gotoPage(page, `/cluster/${id}?tab=health`);
  await page.getByRole("button", { name: "Reinstall", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: /^Install the helper on/ });
  await expect(dialog).toContainText("SHA256:shown-first");
  await dialog.getByLabel("sudo password").fill("secret");
  await dialog.getByRole("button", { name: "Reinstall" }).click();
  await expect(dialog.getByTestId("helper-install-result")).toContainText("Installed 9.9.9");
  await expectNoCrash(page);
});

test("limits a GB10's GPU clock only on a click, reads it back and removes it", async ({ page, request }) => {
  const id = await peerId(request);
  const limit = (mhz: number) => request.post(`/api/nodes/${id}/gpu-clock-limit`, { data: { max_mhz: mhz } });
  try {
    await gotoPage(page, `/cluster/${id}?tab=hardware`);
    const card = page.getByTestId(`gpu-clock-${id}`);
    await expect(card).toBeVisible();
    // Nothing is applied by looking at it.
    await expect(card.getByTestId("gpu-clock-state")).toHaveText("No limit set by Spark Pulse");
    expect((await (await request.get(`/api/nodes/${id}/gpu-clock-limit`)).json()).limit_mhz).toBe(0);

    await card.getByRole("button", { name: "Limit to 2,200 MHz (suggested)" }).click();
    await expect(card.getByTestId("gpu-clock-state")).toContainText("Limited to 2,200 MHz");
    await expect(card.getByTestId("gpu-clock-state")).toContainText("Kept across restarts");
    expect((await (await request.get(`/api/nodes/${id}/gpu-clock-limit`)).json()).limit_mhz).toBe(2200);

    await card.getByRole("button", { name: "Remove limit" }).click();
    await expect(card.getByTestId("gpu-clock-state")).toHaveText("No limit set by Spark Pulse");
    await expectNoCrash(page);
  } finally {
    await limit(0);
  }
});

test("offers a before-and-after measurement only on a run that already serves", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}?tab=hardware`);
  const trial = page.getByTestId(`gpu-clock-${id}`).getByTestId("setting-trial");
  // The simulation starts no run for it: nothing is offered to measure.
  await expect(trial).toContainText("needs a chat run already serving on this node");
  await expect(trial.getByRole("button")).toHaveCount(0);
  expect((await request.post("/api/trials", { data: { node_id: id, deployment_id: "none", value: 2200 } })).status()).toBe(400);
  await expectNoCrash(page);
});

test("measures a run on two nodes, says what it found, and Undo puts the limit back on both", async ({ page, request }) => {
  // The backend's clock runs fast (SPARK_PULSE_SIM_TIME_SCALE): nine legs and
  // six settles are seconds, not twenty minutes.
  test.setTimeout(180_000);
  const nodes = (await (await request.get("/api/nodes")).json()) as { id: string; address: string; is_control_plane: boolean }[];
  const peer = nodes.find((n) => !n.is_control_plane);
  test.skip(!peer || nodes.length < 2, "needs two nodes");
  const recipe = "bundled/qwen2.5-0.5b-instruct";
  const limitOf = async (id: string) => (await (await request.get(`/api/nodes/${id}/gpu-clock-limit`)).json()).limit_mhz as number;
  await purgeDeployments(request, recipe);
  try {
    const created = await request.post("/api/deployments", {
      data: { recipe_id: recipe, name: "e2e measured", nodes: nodes.map((n) => n.address), params: { tensor_parallel: nodes.length }, skip_preflight: true },
    });
    expect(created.ok(), await created.text()).toBeTruthy();
    await expect
      .poll(async () => ((await (await request.get(`/api/trials/runs?node_id=${peer!.id}`)).json()).runs as unknown[]).length, { timeout: 60_000 })
      .toBe(1);

    await gotoPage(page, `/cluster/${peer!.id}?tab=hardware`);
    const card = page.getByTestId(`gpu-clock-${peer!.id}`);
    // The run's own estimate is on the button, and its nodes are named.
    await card.getByRole("button", { name: /^Measure 2,200 MHz against now \(about \d+ min\)$/ }).click();
    // An earlier measurement's answer may still be on the page: wait for this one.
    await expect(card.getByText(/^Measuring e2e measured/)).toBeVisible();
    const answer = card.getByTestId("setting-trial-answer");
    await expect(answer).toBeVisible({ timeout: 150_000 });
    // The profile's clock limit cools the GPU and cuts its power, and moves decode
    // speed by less than the trial can see.
    await expect(answer).toContainText(/No measurable difference in speed at 2,200 MHz on .*spark/);
    await expect(answer).toContainText(/\u221212\.0 °C \(indicative/);
    await expect(answer).toContainText(/\u2212\d\d\.\d% power/);
    // The setting is on both nodes until it is undone.
    for (const n of nodes) expect(await limitOf(n.id)).toBe(2200);

    await answer.getByRole("button", { name: "Undo" }).click();
    await expect(answer).toContainText("Put back to");
    for (const n of nodes) expect(await limitOf(n.id)).toBe(0);
    await expectNoCrash(page);
  } finally {
    await purgeDeployments(request, recipe);
    for (const n of nodes) await request.post(`/api/nodes/${n.id}/gpu-clock-limit`, { data: { max_mhz: 0 } });
    // The next spec starts from no serving run.
    await expect
      .poll(async () => ((await (await request.get(`/api/trials/runs?node_id=${peer!.id}`)).json()).runs as unknown[]).length, { timeout: 30_000 })
      .toBe(0);
  }
});

test("refuses a limit outside the bounds, with the bounds", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}?tab=hardware`);
  const card = page.getByTestId(`gpu-clock-${id}`);
  await card.getByRole("button", { name: "Other value" }).click();
  await card.getByLabel("Limit in MHz").fill("1000");
  await expect(card.getByRole("button", { name: "Apply" })).toBeDisabled();
  await expect(card).toContainText("From 1,400 to 3,003 MHz.");
  const refused = await request.post(`/api/nodes/${id}/gpu-clock-limit`, { data: { max_mhz: 1000 } });
  expect(refused.status()).toBe(400);
  await expectNoCrash(page);
});
