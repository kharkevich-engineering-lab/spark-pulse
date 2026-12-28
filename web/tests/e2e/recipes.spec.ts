/** Recipes page: the catalogue renders and a recipe opens. */

import { expect, test, type APIRequestContext } from "@playwright/test";
import { escapeRegExp, expectNoCrash, gotoPage, purgeDeployments } from "./helpers";

interface RecipeSummary {
  id: string;
  name: string;
  model: string;
  recipe_version?: string;
  engines?: string[];
  engine_support?: { engine: string; supported: boolean; enabled: boolean }[];
}

async function recipesFromApi(request: APIRequestContext): Promise<RecipeSummary[]> {
  const response = await request.get("/api/recipes");
  expect(response.ok(), "GET /api/recipes should succeed").toBeTruthy();
  return (await response.json()) as RecipeSummary[];
}

function usableEngines(recipe: RecipeSummary): string[] {
  return (recipe.engine_support ?? [])
    .filter((e) => e.supported && e.enabled)
    .map((e) => e.engine);
}

test("lists every recipe the API serves", async ({ page, request }) => {
  const recipes = await recipesFromApi(request);
  expect(recipes.length, "simulation mode should serve bundled recipes").toBeGreaterThan(0);

  await gotoPage(page, "/recipes");

  await expect(page.getByRole("tab", { name: /^All \(\d+\)/ })).toBeVisible();
  for (const recipe of recipes) {
    // The name opens the recipe: a table row's name button, or the card.
    await expect(
      page.getByRole("button", { name: new RegExp(escapeRegExp(recipe.name)) }).first(),
    ).toBeVisible();
  }
  await expectNoCrash(page);
});

test("shows both engines on the bundled v2 recipes", async ({ page, request }) => {
  const recipes = await recipesFromApi(request);
  const multiEngine = recipes.filter((r) => usableEngines(r).length > 1);
  expect(
    multiEngine.length,
    "the bundled v2 recipes should declare more than one usable engine",
  ).toBeGreaterThan(0);
  expect(multiEngine.every((r) => r.recipe_version === "2")).toBeTruthy();

  await gotoPage(page, "/recipes");

  for (const recipe of multiEngine) {
    // The table's Engines column, or the card's engine badge: every usable
    // engine, joined with a middle dot.
    const where = page.locator(
      `[data-testid="recipe-row-${recipe.id}"], [data-testid="recipe-line1-${recipe.id}"], [data-testid="recipe-line2-${recipe.id}"]`,
    );
    await expect(where.getByText(usableEngines(recipe).join(" · "), { exact: true })).toBeVisible();
  }
});

test("opens a recipe's page, customizes it, and goes back to the list", async ({ page, request }) => {
  const recipes = await recipesFromApi(request);
  const recipe = recipes.find((r) => r.id === "bundled/qwen2.5-0.5b-instruct") ?? recipes[0];

  await gotoPage(page, "/recipes");
  await page.getByRole("button", { name: new RegExp(escapeRegExp(recipe.name)) }).first().click();

  // A recipe has a page of its own, in the address.
  await expect(page).toHaveURL(new RegExp(`/recipes/${escapeRegExp(recipe.id)}$`));
  const heading = page.getByRole("heading", { name: recipe.name, exact: true });
  await expect(heading).toBeVisible();
  // Where it runs and Deploy are there from the start; the recipe's own form
  // opens with "Customize".
  await expect(page.getByTestId("deploy-node-selector")).toBeVisible();
  await expect(page.getByTestId("deploy-start")).toBeVisible();
  const form = page.getByRole("heading", { level: 2, name: "Customize", exact: true });
  await expect(form).toHaveCount(0);
  await page.getByRole("button", { name: "Customize", exact: true }).click();
  await expect(form).toBeVisible();
  await expect(page.getByRole("button", { name: "Edit as YAML" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByTestId("deploy-start")).toBeVisible();
  await expectNoCrash(page);

  await page.getByRole("main").getByRole("link", { name: "Recipes", exact: true }).click();
  await expect(page).toHaveURL(/\/recipes$/);
  await expect(heading).toHaveCount(0);
});

test("quick-deploys a recipe from the list with its defaults", async ({ page, request }) => {
  const id = "bundled/qwen2.5-0.5b-instruct";
  const recipe = (await recipesFromApi(request)).find((r) => r.id === id);
  expect(recipe, `${id} ships with the package`).toBeTruthy();
  await purgeDeployments(request, id);

  await gotoPage(page, "/recipes");
  await page.getByRole("button", { name: `Quick deploy ${recipe!.name}`, exact: true }).click();
  await expect(page).toHaveURL(/\/jobs\/[^/]+$/);
  await expect(page.getByRole("heading", { name: recipe!.name, exact: true })).toBeVisible();

  // A second copy is asked about first.
  await gotoPage(page, "/recipes");
  await expect(page.getByText("Running", { exact: true }).first()).toBeVisible();
  await page.getByRole("button", { name: `Quick deploy ${recipe!.name}`, exact: true }).click();
  const ask = page.getByRole("dialog");
  await expect(ask).toContainText("starts another copy");
  await ask.getByRole("button", { name: "Cancel", exact: true }).click();

  await purgeDeployments(request, id);
  await expectNoCrash(page);
});

test("lists the mods the API serves", async ({ page, request }) => {
  const response = await request.get("/api/mods");
  expect(response.ok(), "GET /api/mods should succeed").toBeTruthy();
  const mods = (await response.json()) as { id: string }[];

  // Mods have their own page now, not a tab on Recipes.
  await gotoPage(page, "/mods");
  await expect(page.getByRole("heading", { level: 1, name: "Mods", exact: true })).toBeVisible();

  if (mods.length === 0) {
    await expect(page.getByText("No mods found")).toBeVisible();
  }
  for (const mod of mods.slice(0, 3)) {
    await expect(page.getByRole("button", { name: new RegExp(escapeRegExp(mod.id)) }).first()).toBeVisible();
  }
  await expectNoCrash(page);
});

test("says where mods come from, with nothing to press", async ({ page }) => {
  await gotoPage(page, "/mods#sources");

  await expect(page.getByRole("tab", { name: /^Sources/, selected: true })).toBeVisible();
  await expect(page.getByTestId("mod-source-bundled")).toBeVisible();
  await expect(page.getByTestId("mod-source-custom")).toContainText("custom-mods");
  await expect(page.getByRole("button", { name: /Add source|New mod|Remove|Disable/ })).toHaveCount(0);

  await page.getByRole("tab", { name: /^Catalogue/ }).click();
  await expect(page.getByRole("button", { name: "New mod" })).toBeVisible();
  await expectNoCrash(page);
});

test("sorts the recipe table by its disk size, the unknown kept last", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name === "mobile", "the table is the wide-screen view; a narrow one shows cards");
  await gotoPage(page, "/recipes");
  const disk = page.getByRole("button", { name: /disk size/i });
  await expect(disk).toBeVisible();
  // The listing reads sizes in the background: the first answer may say "—" everywhere.
  await expect
    .poll(
      async () => {
        await page.reload();
        await expect(disk).toBeVisible();
        return page.getByTestId("recipe-disk").filter({ hasText: "GB" }).count();
      },
      { timeout: 20_000 },
    )
    .toBeGreaterThan(0);
  const header = page.locator("th").filter({ has: disk });
  await disk.click();
  await expect(header).toHaveAttribute("aria-sort", "ascending");
  await disk.click();
  await expect(header).toHaveAttribute("aria-sort", "descending");
  const cells = await page.getByTestId("recipe-disk").allTextContents();
  const sizes = cells.map((c) => (c.includes("GB") ? Number(c.replace(/[^\d.]/g, "")) : null));
  const known = sizes.filter((v): v is number => v !== null);
  expect(known).toEqual([...known].sort((a, b) => b - a));
  expect(sizes.slice(0, known.length).every((v) => v !== null)).toBeTruthy();
  await expectNoCrash(page);
});
