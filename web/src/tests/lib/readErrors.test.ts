import { describe, expect, it } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";

/** A read that fails must not look like nothing: every `useQuery` either uses
 *  the query's `error` or says on its line why silence is right
 *  (`// silent-read: <why>`). */

const SRC = join(__dirname, "..", "..");

function files(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "tests" ? [] : files(path);
    return /\.tsx?$/.test(name) ? [path] : [];
  });
}

describe("failed reads", () => {
  it("are shown, or say why they are not", () => {
    const missing: string[] = [];
    for (const path of files(SRC)) {
      if (path.endsWith(join("hooks", "useQuery.ts"))) continue;
      const text = readFileSync(path, "utf8");
      const call = /(?:const\s+(\{[^}]*\}|\w+)\s*=\s*)?useQuery(?:<[^(]*>)?\(([^)]*)\)([^\n]*)/g;
      for (const m of text.matchAll(call)) {
        const before = text.slice(Math.max(0, (m.index ?? 0) - 10), m.index);
        if (before.includes("import")) continue;
        const bound = m[1] ?? "";
        const used = !bound
          ? true // returned to a caller that holds the result
          : bound.startsWith("{")
            ? /\berror\b/.test(bound)
            : new RegExp(`\\b${bound}\\.error\\b`).test(text);
        if (!used && !m[3].includes("silent-read:")) {
          const line = text.slice(0, m.index).split("\n").length;
          missing.push(`${path.slice(SRC.length + 1)}:${line}`);
        }
      }
    }
    expect(missing).toEqual([]);
  });
});
