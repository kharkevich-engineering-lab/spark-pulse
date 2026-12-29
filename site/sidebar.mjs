// The sidebar, in one file, grouped for someone looking for a task.
//
// A page is a path under docs/ without its extension (`guide/tour`); the home
// of the docs is `README`. A page that does not exist yet is left out, so the
// build passes whichever order branches land in. `npm run check` fails for a
// published page this file does not list.
import { publishedPages } from "./lib/published.mjs";

export const GROUPS = [
  {
    label: "Start",
    pages: [
      ["README", "What it is"],
      ["guide/getting-started"],
      ["guide/tour"],
    ],
  },
  {
    label: "Use it",
    pages: [
      ["guide/deploying"],
      ["guide/playground"],
      ["guide/assistant"],
      ["guide/models"],
      ["guide/engines"],
      ["guide/recipes"],
      ["guide/benchmarks"],
      ["guide/monitoring"],
      ["guide/settings"],
    ],
  },
  {
    label: "Run it",
    pages: [
      ["guide/nodes"],
      ["guide/fabric"],
      ["guide/joining"],
      ["guide/topologies"],
      ["guide/macs"],
      ["guide/nvidia-pcs"],
      ["guide/doctor"],
      ["guide/troubleshooting"],
      ["guide/ha-runbook"],
      ["guide/backups"],
      ["guide/upgrades"],
      ["authentication"],
      ["guide/security"],
    ],
  },
  {
    label: "How it works",
    pages: [
      ["architecture/overview"],
      ["architecture/agent"],
      ["architecture/communication"],
      ["architecture/reconciliation"],
      ["architecture/engines"],
      ["architecture/persistence"],
      ["architecture/control-plane-ha"],
      ["architecture/model-transfer"],
    ],
  },
  {
    label: "Reference",
    pages: [
      ["reference/configuration"],
      ["reference/cli"],
      ["reference/api"],
      ["reference/mcp"],
      ["reference/recipe-format"],
      ["reference/engine-spec"],
      ["reference/helper"],
      ["reference/host-telemetry"],
      ["engine-metrics"],
      ["reference/releases"],
      ["upstream-cluster-parity"],
    ],
  },
  {
    label: "Contribute",
    pages: [["development"], ["reference/design-notes"]],
  },
];

const idOf = (page) => (page === "README" ? "docs" : `docs/${page}`);

/** Every page the sidebar lists, as ids. */
export function listedIds() {
  return GROUPS.flatMap((group) => group.pages.map(([page]) => idOf(page)));
}

/** Starlight's `sidebar` option: only the pages that exist. */
export function sidebar() {
  const existing = new Set(publishedPages().map((page) => page.id));
  return GROUPS.map((group) => ({
    label: group.label,
    items: group.pages
      .filter(([page]) => existing.has(idOf(page)))
      .map(([page, label]) => (label ? { slug: idOf(page), label } : { slug: idOf(page) })),
  })).filter((group) => group.items.length > 0);
}
