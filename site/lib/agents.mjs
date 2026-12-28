// The site for a reader that is a program: each page as Markdown beside its
// HTML, an index of them (llms.txt, https://llmstxt.org), all of them in one
// file, and robots.txt. Everything is made from docs/ at build time.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { SITE, BASE_PREFIX, REPO_URL, PYPI_URL } from "../site.config.mjs";
import { publishedPages } from "./published.mjs";
import { rewriteHref } from "./links.mjs";
import { titleFromBody } from "./loader.mjs";
import { GROUPS } from "../sidebar.mjs";

export const DESCRIPTION =
  "Run AI models on NVIDIA DGX Spark, NVIDIA GPU PCs and Apple silicon Macs, from your browser.";

const HOME = `${SITE}${BASE_PREFIX}/`;
const FENCE = /^\s*(```|~~~)/;

/** Where a page's Markdown is served: `docs/guide/tour` -> `/docs/guide/tour.md`. */
export const markdownPath = (id) => `${BASE_PREFIX}/${id}.md`;

function frontmatter(source) {
  const block = source.match(/^---\n([\s\S]*?)\n---\n?/);
  const read = (key) => block?.[1].match(new RegExp(`^${key}:\\s*(.+)$`, "m"))?.[1].trim().replace(/^(["'])(.*)\1$/, "$2");
  return { title: read("title"), description: read("description"), body: block ? source.slice(block[0].length) : source };
}

/** A link for a program: absolute, and to the Markdown of a page of this site. */
function link(file, href) {
  const next = rewriteHref(file, href);
  if (!next) return href;
  if (!next.startsWith("/")) return next;
  const [page, hash] = next.split("#");
  return `${SITE}${page.replace(/\/$/, "")}.md${hash ? `#${hash}` : ""}`;
}

/** One page as Markdown: its title, what it is about, its words. */
export function toMarkdown(page, source = fs.readFileSync(page.file, "utf8")) {
  const { title, description, body } = frontmatter(source);
  let fenced = false;
  const lines = body.split("\n").flatMap((line) => {
    if (FENCE.test(line)) fenced = !fenced;
    if (fenced || FENCE.test(line)) return [line];
    if (/^:::\s*$/.test(line)) return [];
    const aside = line.match(/^:::(\w+)/);
    if (aside) return [`**${aside[1][0].toUpperCase()}${aside[1].slice(1)}:**`];
    return [
      line
        // A picture is no use without eyes; its words are.
        .replace(/!\[([^\]]*)\]\([^)]*\)/g, (_, alt) => (alt ? `(Picture: ${alt})` : ""))
        .replace(/(\]\()([^)\s]+)(\))/g, (_, open, href, close) => `${open}${link(page.file, href)}${close}`),
    ];
  });
  const text = lines.join("\n").trim();
  const heading = title ?? titleFromBody(source) ?? page.id;
  const words = title ? text : text.replace(/^# .*\n+/, "");
  return {
    title: heading,
    description: description ?? "",
    text: `# ${heading}\n\n${description ? `> ${description}\n\n` : ""}Source: ${HOME}${page.id}/\n\n${words}\n`,
  };
}

/** Every page in the sidebar's order, grouped as there. */
export function grouped() {
  const byId = new Map(publishedPages().map((page) => [page.id, page]));
  return GROUPS.map((group) => ({
    label: group.label,
    pages: group.pages
      .map(([name]) => byId.get(name === "README" ? "docs" : `docs/${name}`))
      .filter(Boolean)
      .map((page) => ({ ...page, ...toMarkdown(page) })),
  }));
}

export function llmsTxt(groups) {
  const sections = groups.map(
    ({ label, pages }) =>
      `## ${label}\n\n${pages
        .map((p) => `- [${p.title}](${SITE}${markdownPath(p.id)})${p.description ? `: ${p.description}` : ""}`)
        .join("\n")}`,
  );
  return `# Spark Pulse

> ${DESCRIPTION} An open source control plane with a web UI, a command line, a REST API and an MCP server. It downloads models, runs them on engines such as vLLM, SGLang and llama.cpp, and serves each at its own address. Chat models answer the OpenAI API.

- Install on Linux: \`uv tool install spark-pulse && spark-pulse install --user\`, then open http://127.0.0.1:8100
- Try it with no GPU: \`SIMULATION_MODE=1 uvx spark-pulse start\`
- To drive a running Spark Pulse from an AI client, connect it to the MCP server at \`/mcp\` of that installation: ${SITE}${markdownPath("docs/reference/mcp")}
- Every page below is Markdown. The same address with a slash in place of \`.md\` is the page for people.
- Everything in one file: ${HOME}llms-full.txt

${sections.join("\n\n")}

## Optional

- [Source code](${REPO_URL}): MIT licence
- [Package](${PYPI_URL}): \`spark-pulse\` on PyPI
- [Recipe schema](${HOME}schemas/recipe.schema.json): JSON Schema of a recipe, either version
`;
}

export const robotsTxt = () => `# Search engines and AI agents are welcome. For agents: ${HOME}llms.txt
User-agent: *
Allow: /

Sitemap: ${HOME}sitemap-index.xml
`;

export function agents() {
  return {
    name: "spark-pulse-agents",
    hooks: {
      "astro:build:done": ({ dir, logger }) => {
        const out = fileURLToPath(dir);
        const groups = grouped();
        const pages = groups.flatMap((group) => group.pages);
        for (const page of pages) {
          const file = path.join(out, `${page.id}.md`);
          fs.mkdirSync(path.dirname(file), { recursive: true });
          fs.writeFileSync(file, page.text);
        }
        fs.writeFileSync(path.join(out, "llms.txt"), llmsTxt(groups));
        fs.writeFileSync(path.join(out, "llms-full.txt"), pages.map((page) => page.text).join("\n---\n\n"));
        fs.writeFileSync(path.join(out, "robots.txt"), robotsTxt());
        logger.info(`wrote ${pages.length} pages as Markdown, llms.txt, llms-full.txt and robots.txt`);
      },
    },
  };
}
