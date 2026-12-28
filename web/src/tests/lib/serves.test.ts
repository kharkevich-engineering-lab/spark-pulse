/** The kinds a model, a recipe or a run serves: their names and their order. */

import { describe, expect, it } from "vitest";
import { SERVES_LABEL, countKinds, kindLabel } from "@/lib/serves";
import { translate } from "@/lib/i18n";

const t = (key: string) => translate("en", key);

describe("kindLabel", () => {
  it("names every kind the build knows, in words", () => {
    expect(kindLabel("chat", t)).toBe("Chat");
    expect(kindLabel("embedding", t)).toBe("Embeddings");
    expect(kindLabel("unknown", t)).toBe("Unknown");
    for (const kind of Object.keys(SERVES_LABEL)) expect(kindLabel(kind, t)).not.toBe(SERVES_LABEL[kind]);
  });

  it("shows a kind this build does not know as it was stored", () => {
    expect(kindLabel("hologram", t)).toBe("hologram");
  });
});

describe("countKinds", () => {
  it("counts each kind and lists them in the filter's order, not the order they came in", () => {
    const counted = countKinds(["music", "chat", "image", "chat", "embedding", "decision"], "all");
    expect(counted).toEqual([
      ["chat", 2],
      ["embedding", 1],
      ["decision", 1],
      ["image", 1],
      ["music", 1],
    ]);
  });

  it("puts a kind it does not know after the known ones, by name, and the unknown last", () => {
    const counted = countKinds(["unknown", "zeta", "alpha", "chat", "music"], "all");
    expect(counted.map(([k]) => k)).toEqual(["chat", "music", "alpha", "zeta", "unknown"]);
  });

  it("keeps the chosen kind listed at zero when a refresh has emptied it", () => {
    expect(countKinds(["chat"], "video")).toEqual([
      ["chat", 1],
      ["video", 0],
    ]);
    // "all" is not a kind, and a chosen kind that is still there is not doubled.
    expect(countKinds(["chat"], "all")).toEqual([["chat", 1]]);
    expect(countKinds(["chat"], "chat")).toEqual([["chat", 1]]);
  });

  it("says nothing for nothing", () => {
    expect(countKinds([], "all")).toEqual([]);
  });
});
