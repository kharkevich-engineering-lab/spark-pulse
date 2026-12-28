/** The node page's GPU section (#252), on the simulated GB10.
 *
 * The first test reads the real simulation backend: the SPARK profile is the
 * recorded GB10 subset, so the clocks, P0 and the driver are there, and the
 * memory clock, ECC and PCIe link are not — no row, and never "0 MHz". The
 * throttled GPU is a shape the profile does not produce, so the second test
 * stands it in at `/api/memory` and checks a fault becomes a chip and a
 * finding, and that `idle` is neither.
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

test("the GB10 shows its clocks and hides what it does not report", async ({ page, request }) => {
  const id = await firstNodeId(request);
  await gotoPage(page, `/cluster/${id}?tab=hardware`);
  const section = page.getByTestId(`node-gpu-${id}`);
  await expect(section).toBeVisible();
  await expect(section).toContainText("Graphics clock");
  await expect(section).toContainText("2405 / 3003 MHz");
  await expect(section).toContainText("P0");
  await expect(section).toContainText("Measured by NVML.");
  await expect(section).not.toContainText("Memory clock");
  await expect(section).not.toContainText("ECC errors");
  await expect(section).not.toContainText("PCIe link");
  await expect(section).not.toContainText(/\b0 MHz/);
  await expect(section.getByTestId("gpu-throttle-chip")).toHaveCount(0);
  await expectNoCrash(page);
});

test("a throttled GPU is a chip and a finding; idle is neither", async ({ page, request }) => {
  const id = await firstNodeId(request);
  const real = await (await request.get("/api/memory")).json();
  const withReasons = (reasons: string[], faults: string[]) => ({
    nodes: real.nodes.map((n: { id: string; gpu: object[] }) =>
      n.id === id ? { ...n, gpu: n.gpu.map((g) => ({ ...g, throttle_reasons: reasons, throttle_faults: faults })) } : n,
    ),
  });
  let payload = withReasons(["sw_power_cap", "hw_thermal_slowdown"], ["power_cap", "thermal"]);
  await page.route("**/api/memory", (route) => route.fulfill({ json: payload }));
  await page.route("**/sse/metrics", (route) => route.abort());

  await gotoPage(page, `/cluster/${id}?tab=hardware`);
  const section = page.getByTestId(`node-gpu-${id}`);
  await expect(section.getByTestId("gpu-throttle-chip")).toHaveText(["Held at the power limit", "Slowed down by heat"]);
  await page.getByRole("tab", { name: "Overview" }).click();
  await expect(page.getByTestId(`node-finding-${id}`)).toContainText("Held at the power limit, slowed down by heat.");
  await page.getByRole("tab", { name: "Hardware" }).click();

  payload = withReasons(["idle"], []);
  await page.reload();
  await expect(page.getByTestId(`node-gpu-${id}`)).toBeVisible();
  await expect(page.getByTestId("gpu-throttle-chip")).toHaveCount(0);
  await expect(page.getByText(/held at the power limit|slowed down by heat/i)).toHaveCount(0);
  await expectNoCrash(page);
});
