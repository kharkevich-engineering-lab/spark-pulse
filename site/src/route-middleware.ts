import { defineRouteMiddleware } from "@astrojs/starlight/route-data";
import { markdownPath } from "../lib/agents.mjs";
import { articleData, asScript } from "../lib/structured.mjs";

type Item = { children?: Item[] };
const count = (items: Item[] = []): number =>
  items.reduce((n, item) => n + 1 + count(item.children), 0);

// "On this page" is a column that costs width; a page with fewer than three
// headings does not need one. (The first item is the page's own "Overview".)
export const onRequest = defineRouteMiddleware((context) => {
  const route = context.locals.starlightRoute;
  if (route.toc && count(route.toc.items as Item[]) - 1 < 3) route.toc = undefined;

  // For programs: the page's Markdown, and what the page is. Not for the 404.
  if (!/^docs(\/|$)/.test(route.id)) return;
  const { title, description } = route.entry.data;
  route.head.push(
    { tag: "link", attrs: { rel: "alternate", type: "text/markdown", title: "Markdown", href: markdownPath(route.id) } },
    {
      tag: "script",
      attrs: { type: "application/ld+json" },
      content: asScript(articleData({ id: route.id, title, description, updated: route.lastUpdated })),
    },
  );
});
