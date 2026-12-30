/** Every control says what it is for.
 *
 * A `Button`, a table's `Th` and a `Field` carry a `tip`: what pressing it
 * does, what the column holds, what the value is for. A `Field` with a `hint`
 * under it has said so already, a `Th srOnly` is not seen, and `tip={null}`
 * says the element's own words are the whole of it (Cancel, Close).
 *
 * The console was written before the rule, so the places that still lack one
 * are counted in `tooltips.baseline.json`, by file. The count of a file may
 * only go down: a new control without a tip fails here, and so does a file
 * that has fewer gaps than the list says, until the list is lowered to match.
 * `npm run tips:baseline` writes the list from the source.
 */

import { describe, expect, it } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import baseline from "./tooltips.baseline.json";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const SCANNED = ["pages", "components"];
const EXPLAINED_BY: Record<string, RegExp> = {
  Button: /\btip=/,
  Th: /\b(tip=|srOnly\b)/,
  Field: /\b(tip=|hint=)/,
};

function sources(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const path = join(dir, entry);
    if (statSync(path).isDirectory()) out.push(...sources(path));
    else if (entry.endsWith(".tsx")) out.push(path);
  }
  return out;
}

/** The attributes of each `<Name ...>` in the text: up to the `>` that closes
 *  the tag, which is not one inside `{...}` or a string. */
export function openingTags(text: string, name: string): string[] {
  const tags: string[] = [];
  const start = new RegExp(`<${name}(?=[\\s/>])`, "g");
  for (let m = start.exec(text); m; m = start.exec(text)) {
    let depth = 0;
    let quote = "";
    let i = m.index + m[0].length;
    for (; i < text.length; i++) {
      const c = text[i];
      if (quote) {
        if (c === quote) quote = "";
      } else if (c === '"' || c === "'" || c === "`") quote = c;
      else if (c === "{") depth++;
      else if (c === "}") depth--;
      else if (c === ">" && depth === 0) break;
    }
    tags.push(text.slice(m.index, i + 1));
  }
  return tags;
}

export function gaps(): Record<string, number> {
  const found: Record<string, number> = {};
  for (const file of SCANNED.flatMap((dir) => sources(join(SRC, dir)))) {
    // A usage example in a comment is not a control.
    const text = readFileSync(file, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    let count = 0;
    for (const [name, explained] of Object.entries(EXPLAINED_BY)) {
      count += openingTags(text, name).filter((tag) => !explained.test(tag)).length;
    }
    if (count) found[file.slice(SRC.length + 1)] = count;
  }
  return found;
}

describe("the tags of a file", () => {
  it("end at their own `>`, not at one inside a handler or a string", () => {
    const text = '<Button onClick={() => a > b} tip="x">a</Button><Th srOnly /><Field label=">" >';
    expect(openingTags(text, "Button")).toEqual(['<Button onClick={() => a > b} tip="x">']);
    expect(openingTags(text, "Th")).toEqual(["<Th srOnly />"]);
    expect(openingTags(text, "Field")).toEqual(['<Field label=">" >']);
    // `<Thead` is not a `<Th`.
    expect(openingTags("<THead><Th>a</Th>", "Th")).toEqual(["<Th>"]);
  });
});

describe("the pages and components", () => {
  it("leave no more controls unexplained than the list allows, and the list is not stale", () => {
    const found = gaps();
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
