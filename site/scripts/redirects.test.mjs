// The old-link script on the landing page, run against the built page.
//   npm run build && npm test
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { BASE_PREFIX } from "../site.config.mjs";

const dist = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "dist");
const html = fs.readFileSync(path.join(dist, "index.html"), "utf8");
const scripts = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
const script = scripts.find((s) => s.includes("redirectData"));
assert.ok(script, "the old-link script is on the landing page");

function go(hash) {
  const calls = [];
  const sandbox = { location: { hash, replace: (u) => calls.push(u) }, decodeURIComponent, encodeURIComponent };
  vm.runInNewContext(script, sandbox);
  return calls[0];
}
const docs = `${BASE_PREFIX}/docs/`;
const repo = "https://github.com/kharkevich-engineering-lab/spark-pulse/blob/main/docs/";

// Every link of the old site's sidebar (docs/_sidebar.md, as released).
const OLD_SIDEBAR = [
  "/",
  "/guide/getting-started", "/guide/tour",
  "/guide/deploying", "/guide/models", "/guide/engines", "/guide/monitoring", "/guide/nodes", "/guide/doctor",
  "/guide/topologies", "/guide/joining", "/guide/ha-runbook", "/guide/backups", "/guide/upgrades",
  "/architecture/overview", "/architecture/agent", "/architecture/communication", "/architecture/reconciliation",
  "/architecture/engines", "/architecture/persistence", "/architecture/control-plane-ha", "/architecture/model-transfer",
  "/reference/configuration", "/reference/cli", "/reference/api", "/reference/mcp", "/reference/helper",
  "/reference/host-telemetry", "/reference/releases",
  "/development", "/reference/internals", "/reference/design-notes",
  "/research/nvml-support-matrix", "/research/ebpf-kernel-matrix",
  "/design/native-runtime-plan", "/design/cluster-agent-plan", "/design/rank-state-transport",
  "/design/transport-reexamined", "/design/health-history", "/design/cluster-evidence",
];
const PUBLISHED_ELSEWHERE = new Set(["/reference/internals"]);

for (const old of OLD_SIDEBAR) {
  test(`#${old}`, () => {
    const got = go(`#${old}`);
    if (old === "/") return assert.equal(got, docs);
    if (/^\/(design|research)\//.test(old) || PUBLISHED_ELSEWHERE.has(old)) {
      return assert.equal(got, `${repo}${old.slice(1)}.md`);
    }
    assert.equal(got, `${docs}${old.slice(1)}/`);
  });
}

test("the one-line stubs went to design/", () => {
  for (const name of ["native-runtime-plan", "cluster-agent-plan", "rank-state-transport", "transport-reexamined", "health-history", "cluster-evidence"]) {
    assert.equal(go(`#/${name}`), `${repo}design/${name}.md`);
    assert.equal(go(`#/${name}.md`), `${repo}design/${name}.md`);
  }
});

test("an id becomes an anchor", () => {
  assert.equal(go("#/reference/mcp?id=tools"), `${docs}reference/mcp/#tools`);
  assert.equal(go("#/guide/tour?id=the%20nodes%20page"), `${docs}guide/tour/#the%20nodes%20page`);
});

test("a page that is gone lands on the docs, a plain hash is left alone", () => {
  assert.equal(go("#/no/such/page"), docs);
  assert.equal(go("#features"), undefined);
  assert.equal(go(""), undefined);
});
