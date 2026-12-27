// The pieces that turn docs/ into pages. They do not need a build.
import { test } from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { titleFromBody } from "../lib/loader.mjs";
import { rewriteHref } from "../lib/links.mjs";
import { DOCS_ROOT, publishedPages } from "../lib/published.mjs";
import { BASE_PREFIX } from "../site.config.mjs";

const tour = path.join(DOCS_ROOT, "guide/tour.md");

test("a title comes from the first heading, after any frontmatter", () => {
  assert.equal(titleFromBody("# The `doctor`\n\ntext"), "The doctor");
  assert.equal(titleFromBody("---\ntitle: x\n---\n# Heading\n"), "Heading");
  assert.equal(titleFromBody("no heading"), undefined);
});

test("a link to a page becomes the page's URL under the base", () => {
  assert.equal(rewriteHref(tour, "../reference/cli.md#install"), `${BASE_PREFIX}/docs/reference/cli/#install`);
  assert.equal(rewriteHref(tour, "../README.md"), `${BASE_PREFIX}/docs/`);
});

test("a link to an unpublished file goes to GitHub, an external link is left alone", () => {
  assert.match(rewriteHref(tour, "../reference/internals.md#x"), /^https:\/\/github\.com\/.*\/blob\/main\/docs\/reference\/internals\.md#x$/);
  assert.equal(rewriteHref(tour, "https://example.org/a.md"), null);
  assert.equal(rewriteHref(tour, "#section"), null);
});

test("a link to a file that is not there fails", () => {
  assert.throws(() => rewriteHref(tour, "../guide/nothing.md"), /does not resolve/);
});

test("design records, research and internals are not published", () => {
  const ids = publishedPages().map((p) => p.rel);
  assert.ok(ids.length > 20);
  assert.ok(!ids.some((rel) => /^(design|research)\//.test(rel) || rel === "reference/internals.md"));
});
