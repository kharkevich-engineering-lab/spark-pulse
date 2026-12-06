/** Recipes page: the catalogue renders and a recipe opens. */

import { expect, test, type APIRequestContext } from "@playwright/test";
import { escapeRegExp, expectNoCrash, gotoPage } from "./helpers";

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

test("opens a recipe drawer and closes it again", async ({ page, request }) => {
  const recipes = await recipesFromApi(request);
  const recipe = recipes.find((r) => r.id === "bundled/qwen2.5-0.5b-instruct") ?? recipes[0];

  await gotoPage(page, "/recipes");
  await page.getByRole("button", { name: new RegExp(escapeRegExp(recipe.name)) }).first().click();

  const heading = page.getByRole("heading", { name: recipe.name, exact: true });
  await expect(heading).toBeVisible();
  // Drawer body: the recipe form, read-only until "Customize" is pressed.
  await expect(page.getByText("Recipe name", { exact: true })).toBeVisible();
  await expect(page.getByText("Container", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Deploy", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Customize", exact: true })).toBeVisible();
  await expectNoCrash(page);

  await page.keyboard.press("Escape");
  await expect(heading).toHaveCount(0);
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
