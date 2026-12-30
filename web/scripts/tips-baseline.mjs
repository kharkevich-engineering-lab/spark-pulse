// Writes src/tests/lib/tooltips.baseline.json from the source: the controls
// that still have no tip, by file. Run it after adding tips, never to let a
// new gap in: the test reads the same count and a reviewer reads the diff.
import { readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "..", "src");
const EXPLAINED_BY = { Button: /\btip=/, Th: /\b(tip=|srOnly\b)/, Field: /\b(tip=|hint=)/ };

function sources(dir) {
  return readdirSync(dir).flatMap((entry) => {
    const path = join(dir, entry);
    return statSync(path).isDirectory() ? sources(path) : entry.endsWith(".tsx") ? [path] : [];
  });
}

function openingTags(text, name) {
  const tags = [];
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

const found = {};
for (const file of ["pages", "components"].flatMap((dir) => sources(join(SRC, dir))).sort()) {
  const text = readFileSync(file, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
  const count = Object.entries(EXPLAINED_BY).reduce(
    (sum, [name, explained]) => sum + openingTags(text, name).filter((tag) => !explained.test(tag)).length,
    0,
  );
  if (count) found[file.slice(SRC.length + 1)] = count;
}
writeFileSync(join(SRC, "tests", "lib", "tooltips.baseline.json"), JSON.stringify(found, null, 2) + "\n");
console.log(`${Object.values(found).reduce((a, b) => a + b, 0)} controls without a tip in ${Object.keys(found).length} files`);
