// @ts-check
import { defineConfig } from "astro/config";
import starlight from "@astrojs/starlight";
import mdx from "@astrojs/mdx";
import { unified } from "@astrojs/markdown-remark";
import { SITE, BASE, REPO_URL, REPO_BRANCH } from "./site.config.mjs";
import { sidebar } from "./sidebar.mjs";
import { schemas } from "./lib/schemas-integration.mjs";
import { remarkDropTitle, remarkDocLinks, remarkMermaid } from "./lib/remark-docs.mjs";

export default defineConfig({
  site: SITE,
  base: BASE,
  trailingSlash: "always",
  build: { format: "directory" },
  // Unified rather than the default processor: the three plugins below are
  // remark plugins. Starlight registers its own transforms for either.
  markdown: {
    processor: unified({
      remarkPlugins: [remarkDropTitle, remarkDocLinks, remarkMermaid],
    }),
  },
  vite: {
    // The collection, the font and the screenshots live outside site/.
    server: { fs: { allow: [".."] } },
  },
  integrations: [
    starlight({
      title: "Spark Pulse",
      description:
        "Run AI models on NVIDIA DGX Spark, NVIDIA GPU PCs and Apple silicon Macs, from your browser.",
      logo: {
        dark: "./src/assets/logo-dark.svg",
        light: "./src/assets/logo-light.svg",
        alt: "",
      },
      favicon: "/favicon.svg",
      social: [{ icon: "github", label: "GitHub", href: REPO_URL }],
      // docs/ is read in place: tell Starlight's Markdown transforms (asides,
      // heading links) to run on it.
      markdown: { processedDirs: ["../docs"] },
      sidebar: sidebar(),
      routeMiddleware: "./src/route-middleware.ts",
      lastUpdated: true,
      // Starlight appends the entry's path from this project's root
      // ("../docs/guide/tour.md"), so the base ends in site/ and the ".." takes
      // it back out. Dates come from git: CI must check out the full history.
      editLink: { baseUrl: `${REPO_URL}/edit/${REPO_BRANCH}/site/` },
      customCss: ["./src/styles/starlight.css"],
      components: { Footer: "./src/components/Footer.astro" },
      head: [
        { tag: "meta", attrs: { property: "og:image", content: `${SITE}${BASE === "/" ? "" : BASE}/og.png` } },
        { tag: "meta", attrs: { property: "og:image:width", content: "1200" } },
        { tag: "meta", attrs: { property: "og:image:height", content: "630" } },
        { tag: "meta", attrs: { name: "twitter:card", content: "summary_large_image" } },
        { tag: "meta", attrs: { name: "twitter:image", content: `${SITE}${BASE === "/" ? "" : BASE}/og.png` } },
      ],
      expressiveCode: {
        themes: ["github-dark-dimmed", "github-light"],
        // No window dots or title bar: a code block is a box, as in the app.
        defaultProps: { frame: "none" },
        styleOverrides: { borderRadius: "8px" },
      },
    }),
    mdx(),
    schemas(),
  ],
});
