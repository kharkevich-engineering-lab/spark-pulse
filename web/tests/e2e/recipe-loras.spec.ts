/** A recipe that names LoRAs lists them on its page (#691).
 *
 * The simulated recipes name none, so the recipe the page reads is given two
 * on its way to the browser. What is held: the list is there, with the path a
 * request names and the trigger its prompt needs, at 1280 and at 390; and a
 * recipe without any has no such section.
 */

import { expect, test } from "@playwright/test";
import { expectNoCrash, openRecipe } from "./helpers";

const LORAS = [
  {
    name: "retroanime",
    repo: "krea/Krea-2-LoRA-retroanime",
    file: "retroanime.safetensors",
    trigger: "Purple retro anime style",
    scale: 1,
    path: "/loras/retroanime",
  },
  { name: "plain", repo: "org/plain", file: "plain.safetensors", trigger: "", scale: 0.8, path: "/loras/plain" },
];

test("a recipe's LoRAs are listed with their path and trigger", async ({ page, request }) => {
  const recipes = await (await request.get("/api/recipes")).json();
  const recipe = (Array.isArray(recipes) ? recipes : recipes.recipes)[0];

  await openRecipe(page, recipe.id, recipe.name);
  await expect(page.getByTestId("recipe-loras")).toHaveCount(0);

  await page.route(`**/api/recipes/${recipe.id}`, async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), loras: LORAS } });
  });
  await openRecipe(page, recipe.id, recipe.name);

  const list = page.getByTestId("recipe-loras");
  await expect(list.getByText("/loras/retroanime")).toBeVisible();
  await expect(list.getByText("Purple retro anime style")).toBeVisible();
  await expect(list.getByRole("row")).toHaveCount(LORAS.length + 1);
  await expect(list.getByText("none", { exact: true })).toBeVisible();
  await expectNoCrash(page);
});
