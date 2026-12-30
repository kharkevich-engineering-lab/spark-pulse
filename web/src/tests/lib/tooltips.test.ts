/** Every control says what it is for.
 *
 * A kit control carries a `tip`: what pressing it does, what the column holds,
 * what the value is for. A `Field` with a `hint` under it has said so already,
 * and a `Th srOnly` is not seen. A hand-written `<button>`, `<input>`,
 * `<select>` or `<textarea>` sits directly inside a `<Tip>`. `tip={null}` (or
 * `<Tip text={null}>`) says the element's own words are the whole of it.
 *
 * The places that still lack one are counted in `tooltips.baseline.json`, by
 * file. The count of a file may only go down: a new control without a tip
 * fails here, and so does a file that has fewer gaps than the list says, until
 * the list is lowered to match. `npm run tips:baseline` writes the list from
 * the source; a reviewer reads its diff.
 */

import { describe, expect, it } from "vitest";
import { readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import baseline from "./tooltips.baseline.json";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = join(HERE, "..", "..");
const SCANNED = ["pages", "components"];
/** Kit controls, and what in the tag says the control is explained. */
const KIT: Record<string, RegExp> = {
  Button: /\btip=/,
  Th: /\b(tip=|srOnly\b)/,
  Field: /\b(tip=|hint=)/,
  Toggle: /\btip=/,
  Segmented: /\btip=/,
  Stat: /\btip=/,
  SearchInput: /\btip=/,
};
/** Hand-written controls: explained by the `<Tip>` they sit directly inside. */
const RAW = ["button", "input", "select", "textarea"];

function sources(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const path = join(dir, entry);
    if (statSync(path).isDirectory()) out.push(...sources(path));
    else if (entry.endsWith(".tsx")) out.push(path);
  }
  return out;
}

export interface Tag {
  index: number;
  end: number;
  text: string;
}

/** Each `<name ...>` in the text, up to the `>` that closes the tag, which is
 *  not one inside `{...}` or a string. */
export function openingTags(text: string, name: string): Tag[] {
  const tags: Tag[] = [];
  const start = new RegExp(`<${name}(?=[\\s/>])`, "g");
  for (let m = start.exec(text); m; m = start.exec(text)) {
    let depth = 0;
    let quote = "";
    let i = m.index + m[0].length;
    for (; i < text.length; i++) {
      const c = text[i];
      if (quote) {
        if (c === quote) quote = "";
      } else if (c === "/" && text[i + 1] === "/") {
        // A line comment among the attributes: its apostrophe opens no string.
        while (i < text.length && text[i] !== "\n") i++;
      } else if (c === '"' || c === "'" || c === "`") quote = c;
      else if (c === "{") depth++;
      else if (c === "}") depth--;
      else if (c === ">" && depth === 0) break;
    }
    tags.push({ index: m.index, end: i, text: text.slice(m.index, i + 1) });
  }
  return tags;
}

/** The controls of a file that say nothing of what they are for. */
export function unexplained(source: string): { kind: string; index: number }[] {
  // A usage example in a comment is not a control.
  const text = source.replace(/\/\*[\s\S]*?\*\//g, (c) => " ".repeat(c.length));
  const out: { kind: string; index: number }[] = [];
  for (const [kind, explained] of Object.entries(KIT)) {
    for (const tag of openingTags(text, kind)) if (!explained.test(tag.text)) out.push({ kind, index: tag.index });
  }
  const tips = openingTags(text, "Tip");
  for (const kind of RAW) {
    for (const tag of openingTags(text, kind)) {
      const wrapped = tips.some((tip) => tip.end < tag.index && text.slice(tip.end + 1, tag.index).trim() === "");
      if (!wrapped) out.push({ kind, index: tag.index });
    }
  }
  return out;
}

export function gaps(): Record<string, number> {
  const found: Record<string, number> = {};
  for (const file of SCANNED.flatMap((dir) => sources(join(SRC, dir))).sort()) {
    const count = unexplained(readFileSync(file, "utf8")).length;
    if (count) found[file.slice(SRC.length + 1)] = count;
  }
  return found;
}

describe("the controls of a file", () => {
  it("are found by their own tags, which end at their own `>`", () => {
    const text = '<Button onClick={() => a > b} tip="x">a</Button><Th srOnly /><Field label=">" >';
    expect(openingTags(text, "Button").map((t) => t.text)).toEqual(['<Button onClick={() => a > b} tip="x">']);
    expect(openingTags(text, "Th").map((t) => t.text)).toEqual(["<Th srOnly />"]);
    expect(openingTags(text, "Field").map((t) => t.text)).toEqual(['<Field label=">" >']);
    // `<THead` is not a `<Th`.
    expect(openingTags("<THead><Th>a</Th>", "Th").map((t) => t.text)).toEqual(["<Th>"]);
    // A comment among the attributes, apostrophe and all, is not a string.
    expect(openingTags("<button\n  // it's off\n  disabled\n>a</button><Th>b</Th>", "button")).toHaveLength(1);
    expect(openingTags("<button\n  // it's off\n  disabled\n>a</button><Th>b</Th>", "Th")).toHaveLength(1);
  });

  it("count a kit control without a tip and a hand-written one outside a Tip, and nothing in a comment", () => {
    const kinds = (source: string) => unexplained(source).map((u) => u.kind);
    expect(kinds('<Button tip="x" /><Toggle label="a" /><Stat label="b" tip={t("k")} />')).toEqual(["Toggle"]);
    expect(kinds('<Field label="a" hint="b" /><Field label="a" />')).toEqual(["Field"]);
    expect(kinds('<Tip text={t("k")}>\n  <button onClick={go}>a</button>\n</Tip><button>b</button>')).toEqual(["button"]);
    expect(kinds("<Tip text={null}><input /></Tip><select /><textarea />")).toEqual(["select", "textarea"]);
    expect(kinds("/** <Button>example</Button> */ <Button tip={null}>a</Button>")).toEqual([]);
  });
});

describe("the pages and components", () => {
  it("leave no more controls unexplained than the list allows, and the list is not stale", () => {
    const found = gaps();
    if (process.env.UPDATE_TIPS_BASELINE) {
      writeFileSync(join(HERE, "tooltips.baseline.json"), JSON.stringify(found, null, 2) + "\n");
      return;
    }
    const known = baseline as Record<string, number>;
    const more = Object.entries(found)
      .filter(([file, count]) => count > (known[file] ?? 0))
      .map(([file, count]) => `${file}: ${count} without a tip, ${known[file] ?? 0} allowed`);
    // A tip was added: lower the list, so the gap cannot come back.
    const fewer = Object.entries(known)
      .filter(([file, count]) => (found[file] ?? 0) < count)
      .map(([file, count]) => `${file}: ${found[file] ?? 0} without a tip, the list says ${count}`);

    expect(more).toEqual([]);
    expect(fewer).toEqual([]);
  });
});
