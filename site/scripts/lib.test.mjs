// The pieces that turn docs/ into pages. They do not need a build.
import { test } from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { titleFromBody } from "../lib/loader.mjs";
import { llmsTxt, toMarkdown } from "../lib/agents.mjs";
import { asScript, landingData } from "../lib/structured.mjs";
import { rewriteHref } from "../lib/links.mjs";
import { DOCS_ROOT, publishedPages } from "../lib/published.mjs";
import { BASE_PREFIX, SITE } from "../site.config.mjs";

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

test("a page as Markdown keeps its words and code, and its links lead to Markdown", () => {
  const source = [
    "---", "title: A page", "description: About it", "---",
    "See [the CLI](../reference/cli.md#install) and ![a chart](../x.png).", "",
    ":::note", "Careful.", ":::", "", "```md", "[kept](../as/it.is)", ":::note", "```",
  ].join("\n");
  const { title, text } = toMarkdown({ id: "docs/guide/tour", file: tour }, source);
  assert.equal(title, "A page");
  assert.ok(text.startsWith("# A page\n\n> About it\n"));
  assert.ok(text.includes(`[the CLI](${SITE}${BASE_PREFIX}/docs/reference/cli.md#install)`));
  assert.ok(text.includes("(Picture: a chart)"));
  assert.ok(text.includes("**Note:**\nCareful."));
  assert.ok(text.includes("[kept](../as/it.is)\n:::note\n```"));
});

test("llms.txt is a title, a summary and a list of links by section", () => {
  const text = llmsTxt([{ label: "Start", pages: [{ id: "docs", title: "What it is", description: "The start" }] }]);
  assert.match(text, /^# Spark Pulse\n\n> /);
  assert.ok(text.includes(`## Start\n\n- [What it is](${SITE}${BASE_PREFIX}/docs.md): The start`));
});

test("structured data cannot close the script it is in", () => {
  const text = asScript(landingData(["</script><b>"]));
  assert.ok(!text.includes("<"));
  assert.equal(JSON.parse(text)["@graph"].at(-1).featureList[0], "</script><b>");
});
