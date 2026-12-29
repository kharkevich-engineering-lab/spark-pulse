/** A newer release: the mark in the corner, and the upgrade from its dialog.
 *
 * The backend is stubbed at the three calls, because what is held here is the
 * console's half: the mark is drawn, a busy cluster is said before anything
 * starts, going on is the yes, and the page reloads once the attempt is
 * settled. Runs under both projects: the brand is in the sidebar at 1280 and
 * in the top bar at 390.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, gotoPage } from "./helpers";

const LATEST = "9.9.9";

test("a release that is out is marked, and upgrading ends in a reload", async ({ page }) => {
  const posted: unknown[] = [];
  await page.route("**/api/update", (route) =>
    route.fulfill({
      json: {
        version: "1.2.3",
        enabled: true,
        latest: LATEST,
        update_available: true,
        release_url: `https://github.com/kharkevich-engineering-lab/spark-pulse/releases/tag/v${LATEST}`,
        checked_at: null,
        detail: "",
      },
    }),
  );
  await page.route("**/api/update/upgrade", (route) => {
    if (route.request().method() === "POST") {
      posted.push(route.request().postDataJSON());
      return route.fulfill({ status: 202, json: { state: "backing_up", to: LATEST } });
    }
    return route.fulfill({
      json: {
        from: "1.2.3",
        to: LATEST,
        can_upgrade: true,
        reasons: [],
        commands: ["uv tool upgrade spark-pulse"],
        busy: { downloads: 1, benchmarks: 0, runs_settling: 0 },
        state: posted.length ? { state: "done", to: LATEST } : {},
      },
    });
  });

  await gotoPage(page, "/");
  const mark = page.getByTestId("update-mark").filter({ visible: true });
  await expect(mark).toHaveAccessibleName(`Spark Pulse ${LATEST} is out`);
  await mark.click();

  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("link", { name: "Release notes" })).toBeVisible();
  // Above the page and whole, though the mark sits in the bar or the sidebar.
  expect(await dialog.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const hit = (x: number, y: number) => el.contains(document.elementFromPoint(x, y));
    return box.top >= 0 && hit(box.right - 8, box.top + 40) && hit(box.right - 8, box.bottom - 40);
  })).toBe(true);
  await expect(dialog.getByTestId("update-busy")).toContainText("1 download job(s)");
  await expect(dialog.getByTestId("update-commands")).toContainText("uv tool upgrade spark-pulse");

  const reloaded = page.waitForEvent("load");
  await dialog.getByRole("button", { name: "Upgrade anyway" }).click();
  await expect(dialog.getByTestId("update-step")).toBeVisible();
  await reloaded;

  expect(posted).toEqual([{ confirm_busy: true }]);
  await expectNoCrash(page);
});

test("where it cannot upgrade itself, the dialog gives the reasons and the commands", async ({ page }) => {
  await page.route("**/api/update", (route) =>
    route.fulfill({
      json: { version: "1.2.3", enabled: true, latest: LATEST, update_available: true, release_url: null, checked_at: null, detail: "" },
    }),
  );
  await page.route("**/api/update/upgrade", (route) =>
    route.fulfill({
      json: { from: "1.2.3", to: LATEST, can_upgrade: false, reasons: ["this install was not made with pip"], commands: ["uv tool upgrade spark-pulse"], busy: {}, state: {} },
    }),
  );

  await gotoPage(page, "/");
  await page.getByTestId("update-mark").filter({ visible: true }).click();

  const dialog = page.getByRole("dialog");
  await expect(dialog.getByTestId("update-reasons")).toContainText("not made with pip");
  await expect(dialog.getByRole("button", { name: /Upgrade/ })).toHaveCount(0);
  await expect(dialog.getByTestId("update-commands")).toBeVisible();
});

test("with no newer release the corner has no mark", async ({ page }) => {
  await gotoPage(page, "/");
  await expect(page.getByRole("link", { name: /Spark Pulse home/ }).first()).toBeAttached();
  await expect(page.getByTestId("update-mark")).toHaveCount(0);
});
