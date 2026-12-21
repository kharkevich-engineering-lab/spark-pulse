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
  const matches = states.length > 0 && states.every((s) => s === "RUNNING");
  // Asked for by name (run-e2e-tests.sh --profile, or CI): a mismatch fails.
  if (process.env.E2E_SIM_PROFILE === "spark-with-helper") {
    expect(matches, `the spark-with-helper backend reports [${states.join(", ")}], not every unit RUNNING`).toBe(true);
  }
  test.skip(!matches, "needs the spark-with-helper profile");
});

test("every unit is running and nothing asks for an install", async ({ page, request }) => {
  const id = await peerId(request);
  await gotoPage(page, `/cluster/${id}`);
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
  await gotoPage(page, `/cluster/${id}`);
  const events = page.getByTestId("node-events");
  await expect(events).toContainText("OOM kill");
  await expect(events).toContainText("Reclaim stall");
  await expect(events).toContainText("RDMA registration failed");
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
  await gotoPage(page, `/cluster/${id}`);
  await page.getByRole("button", { name: "Reinstall", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: /^Install the helper on/ });
  await expect(dialog).toContainText("SHA256:shown-first");
  await dialog.getByLabel("sudo password").fill("secret");
  await dialog.getByRole("button", { name: "Reinstall" }).click();
  await expect(dialog.getByTestId("helper-install-result")).toContainText("Installed 9.9.9");
  await expectNoCrash(page);
});
