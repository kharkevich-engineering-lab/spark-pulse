/**
 * Capture the documentation screenshots from a running Spark Pulse.
 *
 * The images in `docs/assets/screenshots` are the ones the docs site shows, so
 * they have to be *regenerable* rather than dragged out of somebody's browser
 * once: a page that changes and a screenshot that does not is documentation
 * that lies, and nobody notices until an operator follows it.
 *
 *   npm --prefix web run build                   # the SPA the backend serves
 *   ./scripts/run-backend.sh --port 8123         # simulation, auth forced off
 *   node web/scripts/capture-screenshots.mjs --base http://127.0.0.1:8123
 *
 * `run-backend.sh` sets `SPARK_PULSE_AUTH_ENABLED=false` itself, which is what
 * this needs: with auth on — and a `~/.config/spark-pulse/settings.json` from
 * `run-dev-oidc-full.sh` is enough to turn it on — every page here waits on a
 * selector behind a login it cannot pass, and the capture hangs rather than
 * failing.
 *
 * It lives under `web/` so it resolves Playwright from the frontend's own
 * node_modules — the same one the e2e suite uses, at the same version.
 *
 * Simulation mode is the point: the numbers are a DGX Spark's, no real cluster
 * is touched, and the same images come out on any machine. A local run shows
 * the name of the machine it is on, and these images are public, so a page that
 * shows this computer's own name is refused: start the backend with
 * `socket.gethostname` answering `spark-01`.
 *
 * `--only jobs,fleet` captures just those.
 *
 * Every picture is taken twice, from the same state one after the other: the
 * dark one as `<name>.png` and the light one as `<name>-light.png`. The docs
 * site shows the twin that matches its own theme. `--theme dark` or
 * `--theme light` takes just that one.
 *
 * A shot with `scale: "css"` is written at one pixel per CSS pixel instead of
 * two, which keeps a very tall page under about 500 KB.
 */

import { chromium } from "playwright";
import { mkdir } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const OUT = path.join(ROOT, "docs", "assets", "screenshots");

const args = process.argv.slice(2);
const base = args.includes("--base") ? args[args.indexOf("--base") + 1] : "http://127.0.0.1:8123";
const themes = args.includes("--theme") ? [args[args.indexOf("--theme") + 1]] : ["dark", "light"];

const only = args.includes("--only") ? args[args.indexOf("--only") + 1].split(",") : null;
const ownName = os.hostname().split(".", 1)[0].toLowerCase();

/** One shot per page: the route, the file, and what has to be on screen first.
 *
 * `settle` is a selector rather than a timeout because these pages fill in
 * from several requests — a fixed wait either flakes or is always too long. */
const SHOTS = [
  { name: "recipes", path: "/recipes", settle: "[data-testid=recipes-table]" },
  // A run is a page of its own: the list links to it, and what the page is
  // *for* — the ranks, the engine's own metrics, the latest events — is on
  // that page. Needs a run to exist: POST one to /api/deployments against the
  // simulation backend first.
  {
    name: "jobs",
    path: "/jobs",
    settle: "[data-testid=runs-table]",
    expand: '[data-testid=runs-table] a[href^="/jobs/"]',
  },
  // The Benchmarks page: one row per benchmark, said in words. Needs
  // `benchmarking_enabled` on (`SPARK_PULSE_BENCHMARKING_ENABLED=true` on the
  // backend) and a few benchmarks, or the route goes home and this shot fails
  // loudly rather than capturing the Overview.
  { name: "benchmarking", path: "/benchmarking", settle: "[data-testid=benchmark-list]" },
  // One benchmark's own page, opened from the first measured chat row: the
  // sentence, the figures with what they mean, the charts and every test.
  {
    name: "benchmark-detail",
    path: "/benchmarking",
    settle: "[data-testid=benchmark-list]",
    expand: '[data-testid=benchmark-list] li:has-text("tok/s") a',
    ready: "[data-testid=benchmark-sentence]",
    fullPage: true,
  },
  // The Playground, on a ready chat run (`SPARK_PULSE_PLAYGROUND_ENABLED=true`):
  // the page checks the model, so the shot carries a verdict. Needs a run to
  // exist, as the jobs shot does.
  {
    name: "playground",
    path: "/playground",
    settle: "[data-testid=chat-panel]",
    fullPage: true,
    // One question asked and the model checked, so the picture shows an
    // answer and a verdict rather than an empty form.
    act: async (page) => {
      const box = page.getByRole("textbox").last();
      await box.fill("Show me what markdown looks like.");
      await box.press("Enter");
      await page.waitForTimeout(4_500);
      await page.getByRole("button", { name: "Check this model" }).click();
      await page.waitForTimeout(3_500);
    },
  },
  // The assistant beside the Overview, with an answer and a question it waits
  // on. Needs exactly one run that can use tools (`bundled/qwen3.5-35b-a3b-fp8`)
  // and another to stop.
  {
    name: "assistant",
    path: "/",
    settle: "[data-testid^=node-card-]",
    act: async (page) => {
      await page.getByRole("button", { name: "Ask", exact: true }).click();
      const box = page.getByRole("textbox", { name: "Message to the assistant" });
      await box.fill("How much memory is free?");
      await box.press("Enter");
      await page.getByText("has the most room").waitFor({ timeout: 20_000 });
      await box.fill("Stop Qwen2.5");
      await box.press("Enter");
      await page.waitForSelector("[data-testid=assistant-approval]", { timeout: 20_000 });
    },
  },
  // Where a run goes: the automatic choice with its one-line reason, and each
  // node with its free memory and what runs there. The figures are simulated.
  {
    name: "deploy-nodes",
    path: "/recipes/bundled/qwen2.5-0.5b-instruct",
    settle: "[data-testid=deploy-node-figures]",
    locator: (page) => page.getByTestId("deploy-node-selector"),
  },
  // A recipe's page: the choices, Deploy and its preview.
  {
    name: "recipe",
    path: "/recipes/bundled/qwen3.8-27b",
    settle: "[data-testid=preflight-verdict]",
  },
  // Three nodes for a model whose heads they cannot share evenly. Capture it
  // from a backend started with `SPARK_PULSE_SIM_FLEET=four-sparks`.
  {
    name: "model-split",
    path: "/recipes/bundled/qwen3.8-27b",
    settle: "[data-testid=preflight-verdict]",
    act: async (page) => {
      for (const name of ["spark-01", "spark-02", "spark-03"]) {
        await page.getByTestId("deploy-node-row").filter({ hasText: name }).locator("input").click();
      }
      await page.waitForSelector("[data-testid=preflight-use-shape]", { timeout: 20_000 });
    },
  },
  // Tidy memory on a node's page: the button beside Contiguous free, and what
  // one press answers (through which path, the unbroken memory before and
  // after). Capture it from a backend started with
  // `SPARK_PULSE_SIM_PROFILE=spark-with-helper`. The figures are simulated.
  {
    name: "tidy-memory",
    path: "/cluster",
    settle: "[data-testid=node-registry]",
    expand: '[data-testid=node-registry] a[href^="/cluster/"]',
    ready: "[data-testid^=tidy-memory-]",
    act: async (page) => {
      await page.getByTestId("tidy-memory-button").first().click();
      await page.waitForSelector("[data-testid=tidy-memory-done]", { timeout: 20_000 });
    },
    locator: (page) => page.locator("[data-testid^=memory-shape-]").first(),
  },
  // The Overview: one card per node, with the CPU figure beside the GPU's.
  { name: "overview", path: "/", settle: "[data-testid^=node-card-]" },
  { name: "fleet", path: "/cluster", settle: "[data-testid=node-registry]" },
  // What one node is doing: its own page, opened from the registry. Full
  // page, because the stat strip, the charts, the processes and the storage
  // are one answer. Capture it from a backend started with
  // `SPARK_PULSE_SIM_PROFILE=spark-with-helper`, so the helper's units, its
  // events and the stall series are on it rather than "not read".
  {
    name: "fleet-monitoring",
    path: "/cluster",
    settle: "[data-testid=node-registry]",
    expand: '[data-testid=node-registry] a[href^="/cluster/"]',
    // The GPU charts start with the page and need four samples.
    ready: '[role=img][aria-label^="GPU utilization"]',
    fullPage: true,
    scale: "css",
  },
  // The GPU clock limit card after a finished before/after measurement: the
  // sentence, the figures and Keep and Undo. Needs a serving run on the control
  // node and one finished measurement (Measure ... against now, about ten
  // minutes in simulation) on it before the capture. The figures are simulated.
  {
    name: "clock-trial",
    path: "/cluster",
    settle: "[data-testid=node-registry]",
    expand: '[data-testid=node-registry] a[href^="/cluster/"]',
    tab: "Hardware",
    ready: '[data-testid=setting-trial-answer]',
    locator: (page) => page.locator("section", { has: page.getByRole("heading", { name: "GPU clock limit" }) }).last(),
  },
  // One node's disks and engine caches.
  {
    name: "node-storage",
    path: "/cluster",
    settle: "[data-testid=node-registry]",
    expand: '[data-testid=node-registry] a[href^="/cluster/"]',
    tab: "Storage",
    ready: "[data-testid^=cache-node-]",
  },
  // The Library pages, each its own shot: a reader looking for "where are my
  // images" is looking for the page, not for the section that links to it.
  { name: "library", path: "/models", settle: "[data-testid=models-table]" },
  { name: "library-caches", path: "/models#caches", settle: "[data-testid=caches-table]" },
  { name: "library-engines", path: "/engines", settle: "[data-testid=engines-table]" },
  // There is no MCP shot: MCP is a section of Settings, and a page that is
  // one section of another page is documented by that page's screenshot.
  { name: "settings", path: "/settings#general", settle: "role=heading[level=1][name=\"Settings\"]" },
  // One phone-width shot, because the shell is the change a reader most needs
  // to see at 390: the sidebar folds into a menu button and nothing overlaps.
  {
    name: "mobile-runs",
    path: "/jobs",
    // Not the table: at 390 the rows are laid out as cards.
    settle: "role=heading[level=1][name=\"Runs\"]",
    viewport: { width: 390, height: 844 },
  },
];

const browser = await chromium.launch();
await mkdir(OUT, { recursive: true });

const failures = [];

const DESKTOP_VIEWPORT = { width: 1440, height: 900 };

const wanted = SHOTS.filter((shot) => !only || only.includes(shot.name));

for (const theme of themes) {
const context = await browser.newContext({
  viewport: { width: 1440, height: 900 },
  deviceScaleFactor: 2,
  colorScheme: theme === "light" ? "light" : "dark",
});

// The theme is browser-local, so it is set the way an operator would rather
// than by a query parameter the app does not have.
await context.addInitScript((mode) => {
  window.localStorage.setItem("spark-pulse-theme", mode);
}, theme);

const page = await context.newPage();
for (const shot of wanted) {
  const url = `${base}${shot.path}`;
  try {
    // A shot that asks for its own width gets it; everything else is reset to
    // the desktop one, so the order of this list cannot change an image.
    await page.setViewportSize(shot.viewport ?? DESKTOP_VIEWPORT);
    // Not `networkidle`: Monitoring, Models and Engines hold an SSE stream
    // open for as long as the page is up, so the network is never idle and a
    // wait for it is a wait for the timeout.
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30_000 });
    await page.waitForSelector(shot.settle, { timeout: 15_000 });
    if (shot.expand) {
      await page.click(shot.expand);
      await page.waitForTimeout(1_200);
      if (shot.tab) await page.getByRole("tab", { name: shot.tab }).click();
      if (shot.ready) await page.waitForSelector(shot.ready, { timeout: 40_000 });
    }
    if (shot.act) await shot.act(page);
    // Long enough for the fade-ins every card runs on mount, and for the
    // second render when a page's slower query lands.
    await page.waitForTimeout(1_500);
    const text = (await page.locator("body").innerText()).toLowerCase();
    if (ownName !== "localhost" && text.includes(ownName)) {
      throw new Error("the page shows this computer's own name; nothing was saved");
    }
    const file = path.join(OUT, `${shot.name}${theme === "light" ? "-light" : ""}.png`);
    // Nothing is drawn as pointed at.
    await page.mouse.move(0, 0);
    await page.waitForTimeout(250);
    if (shot.locator) await shot.locator(page).screenshot({ path: file, scale: shot.scale ?? "device" });
    else await page.screenshot({ path: file, fullPage: Boolean(shot.fullPage), scale: shot.scale ?? "device" });
    console.log(`captured ${shot.name.padEnd(12)} ${theme.padEnd(5)} ${url}`);
  } catch (error) {
    failures.push(`${shot.name} (${theme}): ${error.message.split("\n")[0]}`);
    console.error(`FAILED   ${shot.name.padEnd(12)} ${theme.padEnd(5)} ${url}`);
  }
}
await context.close();
}

await browser.close();

if (failures.length > 0) {
  console.error(`\n${failures.length} screenshot(s) failed:`);
  for (const failure of failures) console.error(`  ${failure}`);
  process.exit(1);
}
console.log(`\n${wanted.length * themes.length} screenshots written to docs/assets/screenshots`);
