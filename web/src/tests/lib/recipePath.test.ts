/** The address of a recipe's page: the palette, the list and the page itself
 *  all build it, so they must agree on how an id is written. */

import { describe, expect, it } from "vitest";
import { recipePath } from "@/lib/recipePath";

describe("recipePath", () => {
  it("puts the id after /recipes/", () => {
    expect(recipePath("oci-bonsai")).toBe("/recipes/oci-bonsai");
  });

  it("keeps the slash of a bundled id one, so the route's rest matches the whole id", () => {
    expect(recipePath("bundled/qwen3-8b")).toBe("/recipes/bundled/qwen3-8b");
  });

  it("escapes every other part of the id", () => {
    expect(recipePath("custom/my recipe#1?x=%41")).toBe("/recipes/custom/my%20recipe%231%3Fx%3D%2541");
  });

  it("reads back as the id it was made from", () => {
    const id = "custom/héllo wörld/v1.2";
    const decoded = recipePath(id)
      .slice("/recipes/".length)
      .split("/")
      .map(decodeURIComponent)
      .join("/");
    expect(decoded).toBe(id);
  });
});
