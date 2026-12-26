/** Status is written in its colour, so the colour has to be readable as text:
 * 4.5 to 1 (WCAG AA) on every ground of both themes. */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

const CSS = readFileSync(resolve(__dirname, "../../index.css"), "utf8");

function tokens(selector: string): Record<string, string> {
  const start = CSS.indexOf(`\n${selector} {`);
  const block = CSS.slice(start, CSS.indexOf("\n}", start));
  return Object.fromEntries(
    [...block.matchAll(/--([\w-]+):\s*(#[0-9a-f]{3,6});/g)].map((m) => [m[1], m[2]]),
  );
}

function luminance(hex: string): number {
  const full = hex.length === 4 ? hex.replace(/[0-9a-f]/g, "$&$&") : hex;
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(full.slice(i, i + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const dark = tokens(":root");
const themes = { dark, light: { ...dark, ...tokens("html.light") } };

describe.each(Object.entries(themes))("status text in the %s theme", (_name, theme) => {
  it.each(["good", "warn", "bad"])("reads --%s on every ground", (status) => {
    for (const ground of ["bg", "bg2", "surface"]) {
      expect(contrast(theme[status], theme[ground]), `--${status} on --${ground}`).toBeGreaterThanOrEqual(4.5);
    }
  });
});
