import { resolve } from "node:path";
import { defineConfig, devices } from "@playwright/test";

/** End-to-end suite, run against a SIMULATION_MODE=1 backend.
 *
 * `scripts/run-e2e-tests.sh` builds the UI, starts that backend and points
 * this config at it; CI does the same steps by hand. The specs therefore talk
 * to the FastAPI app that serves the built SPA — same origin, no Vite proxy.
 */
export default defineConfig({
  testDir: ".",
  testMatch: "**/*.spec.ts",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  // A test that fails now and then has a cause: it is found, not retried
  // (`./scripts/run-e2e-tests.sh --repeat 30` finds it).
  retries: 0,
  // One worker, everywhere. The backend under test holds its state in one
  // process — a single node registry and a single deployment store — so specs
  // in different files racing each other is not a hypothetical: `nodes.spec`
  // asserting the registry it just read while `multinode.spec` enrols three
  // peers into it failed on roughly every parallel run. `mode: "serial"` only
  // orders a file against itself, and CI already ran with one worker, so this
  // makes a local run mean what a CI run means. It costs nothing: the whole
  // suite takes about the same wall-clock time either way.
  workers: 1,
  // Resolved against the working directory the job runs in (web/): Playwright
  // otherwise resolves both against this file's directory, tests/e2e, and the
  // artifact upload in CI looks in web/ and finds nothing.
  outputDir: resolve(
    process.cwd(),
    process.env.PW_OUTPUT_DIR || "test-results",
  ),
  reporter: process.env.CI
    ? [
        [
          "html",
          {
            outputFolder: resolve(
              process.cwd(),
              process.env.PW_REPORT_DIR || "playwright-report",
            ),
            open: "never",
          },
        ],
      ]
    : "list",
  timeout: 45_000,
  expect: { timeout: 10_000 },
  use: {
    baseURL: process.env.E2E_BASE_URL || "http://127.0.0.1:8100",
    trace: "retain-on-failure",
    // The default project asserts on desktop layout: the header nav shows at
    // 900px and up, the menu button below it.
    viewport: { width: 1280, height: 900 },
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
    // A phone, at the width the audit measured. Chromium at an iPhone 13's
    // viewport rather than `devices["iPhone 13"]`, which is WebKit: CI installs
    // chromium alone, and the shell is a layout question rather than an engine
    // one.
    //
    // Every spec, rather than a list of the ones that survive 390px. That list
    // existed because most pages did not, and it grew a line per PR as each
    // page was reshaped; with the deploy form — the last thing laying out two
    // columns unconditionally — it had nothing left to leave out. Matching
    // everything is also what makes a regression fail here: a page kept off a
    // list is not passing on a phone, it is unmeasured.
    {
      name: "mobile",
      testMatch: "**/*.spec.ts",
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 390, height: 844 },
        isMobile: false,
        hasTouch: true,
      },
    },
  ],
});
