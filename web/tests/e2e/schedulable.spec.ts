/** Which nodes take runs: the switch on a node's page, the role in the list,
 * and the deploy dialog's picker.
 *
 * The simulated registry is one shared object, so this runs serially and
 * puts the peer back the way it found it.
 */

import { expect, test, type APIRequestContext } from "@playwright/test";
import { gotoPage } from "./helpers";

test.describe.configure({ mode: "serial" });

interface Node {
  id: string;
  name: string;
  is_control_plane: boolean;
  schedulable?: boolean;
}

async function peerOf(request: APIRequestContext): Promise<Node> {
  const response = await request.get("/api/nodes");
  expect(response.ok()).toBeTruthy();
  const nodes = (await response.json()) as Node[];
  const peer = nodes.find((n) => !n.is_control_plane);
  expect(peer, "simulation seeds a peer beside the control node").toBeTruthy();
  return peer!;
}

test("the switch on a node's page changes its role in the list", async ({ page, request }) => {
  const peer = await peerOf(request);
  try {
    await gotoPage(page, `/cluster/${peer.id}`);
    const toggle = page.getByRole("switch", { name: "Schedulable" });
    await expect(toggle).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId(`node-role-${peer.id}`)).toHaveText("gpu");

    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-checked", "false");
    await expect(page.getByTestId(`node-role-${peer.id}`)).toHaveText("not schedulable");

    await gotoPage(page, "/cluster");
    await expect(page.getByTestId(`node-role-${peer.id}`)).toHaveText("not schedulable");
  } finally {
    await request.patch(`/api/nodes/${peer.id}`, { data: { schedulable: true } });
  }
});

test("a node switched off is not offered when deploying", async ({ page, request }) => {
  const peer = await peerOf(request);
  try {
    const patched = await request.patch(`/api/nodes/${peer.id}`, { data: { schedulable: false } });
    expect(patched.ok()).toBeTruthy();

    await gotoPage(page, "/recipes");
    await page.getByRole("button", { name: /Qwen2\.5-0\.5B-Instruct/ }).first().click();
    await page.getByRole("button", { name: "Deploy options" }).click();
    // Only the control node is left, so there is nothing to choose between.
    await expect(page.getByTestId("deploy-nodes")).toHaveCount(0);
    await expect(page.getByLabel(new RegExp(peer.name))).toHaveCount(0);
    // The reason is said rather than the peer silently missing.
    await expect(page.getByTestId("deploy-hidden-nodes")).toContainText(peer.name);
  } finally {
    await request.patch(`/api/nodes/${peer.id}`, { data: { schedulable: true } });
  }
});

test("the last schedulable node cannot be switched off", async ({ request }) => {
  const peer = await peerOf(request);
  try {
    await request.patch(`/api/nodes/${peer.id}`, { data: { schedulable: false } });
    const nodes = (await (await request.get("/api/nodes")).json()) as Node[];
    const control = nodes.find((n) => n.is_control_plane)!;
    const refused = await request.patch(`/api/nodes/${control.id}`, { data: { schedulable: false } });
    expect(refused.status()).toBe(409);
  } finally {
    await request.patch(`/api/nodes/${peer.id}`, { data: { schedulable: true } });
  }
});
