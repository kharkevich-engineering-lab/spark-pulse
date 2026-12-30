---
title: Development
description: Set up a checkout, run the app in simulation, run the tests and know what CI checks.
---

For contributors. How the code is built is in [internals](https://github.com/kharkevich/spark-pulse/blob/main/docs/reference/internals.md); this page is how to run it and test it.

## Set up

You need Python 3.10 or newer, Node.js (CI uses 24) and npm. The Rust parts need `cargo` and are only built when you work on `agent/` or `helper/`.

```bash
python3 -m pip install -e ".[dev]"      # the backend and its test tools
cd web && npm install && cd ..          # the frontend
```

The app refuses to serve the UI unless `spark_pulse/ui/index.html` exists, so build it once with `./scripts/build-ui.sh` before running the backend on its own. `spark_pulse/ui/` is build output and is not committed.

## Run it

Everything below runs a simulation (`SIMULATION_MODE=1`) unless it says otherwise: simulated nodes with connected agents, no GPU, no Docker.

| Script | What it starts | Auth |
|---|---|---|
| `./scripts/run-dev-server.sh` | Backend on :8100 with reload, and Vite on :3000 with hot reload (proxies `/api`, `/sse`, `/health`). Turns benchmarking and the Playground on. | Off |
| `./scripts/run-backend.sh [--port N] [--no-reload]` | Backend only, with Swagger at `/docs`. | Forced off |
| `./scripts/run-dev-oidc.sh` | A mock OIDC provider on :9400 and the **real** tools with auth on, serving the built UI. Prefix `SIMULATION_MODE=1` to simulate. | Mock OIDC |
| `./scripts/run-dev-oidc-full.sh` | The same, building the UI first if it is missing. | Mock OIDC |
| `./scripts/run-production.sh [--port N]` | Real tools, built UI, no reload, bound to `127.0.0.1`. | From settings |

`run-production.sh` and `spark-pulse start` refuse `--workers` above 1: several workers would be several control planes on one database. Replicas are separate processes on PostgreSQL ([control plane HA](architecture/control-plane-ha.md)).

Both OIDC scripts overwrite `~/.config/spark-pulse/settings.json` and `secrets.json` with dev values (provider `http://localhost:9400`, client `spark-pulse-dev`, secret `dev-secret`). `run-backend.sh` and `run-e2e-tests.sh` force auth off, so those files cannot lock them out.

### Other machines

Every simulated node is a DGX Spark unless told otherwise.

- `SPARK_PULSE_SIM_PROFILE=<name>` makes every node that profile. The names are the keys of `PROFILES` in `spark_pulse/mock/profiles.py`: `spark`, `spark-with-helper`, `spark-without-helper`, `workstation` (x86_64, an RTX 3060, rootless Podman), `offline`, `mac-mini-m6` and `mac-m4-pro`.
- `SPARK_PULSE_SIM_FLEET=<name>` seeds a fleet (`FLEETS` in the same file). `mixed-mac` is a Spark and a Mac; `control-only` is a dedicated control node beside two GPU peers; `four-sparks` has room for a run over three or four nodes; `every-kind` is two Sparks, a PC and a Mac; `pc-only` and `mac-only` are one machine.
- A test picks a profile per node with `spark_pulse.mock.profiles.use(address, profiles.WORKSTATION)`.
- `duplicate-id` is a fleet whose two Sparks report one machine id, for the duplicate diagnostic.

### Simulated agents

Every simulated node has a connected agent (`spark_pulse/mock/sim_agents.py`). It enrolls through the control plane's own enrollment listener with a throwaway CA, opens a real session to the hub, heartbeats, and answers the typed reads the pages ask (facts, `Diagnose`, `CheckNode`, the helper, `ProbeOutbound`, node stats, host events) from the simulated node's own model. A demo therefore shows a healthy install: agents current, ports reported, the doctor giving results. Any other operation answers `UnknownOp`, which reads as unavailable. The CA and identities live in a temporary directory and nothing is left under `~/.config/spark-pulse`.

- `SPARK_PULSE_SIM_AGENTS=0` turns them off. That is the pytest default; a test of them sets it to `1`.
- `SIMULATION_MODE=1` refuses to start on a PostgreSQL `database_url`, because the simulated agents would take certificates from that cluster's CA. `SPARK_PULSE_SIM_ALLOW_DATABASE=1` lets a job with a throwaway server of its own (CI, `tests/integration`) through.
- `SPARK_PULSE_SIM_TIME_SCALE=0.05` runs the simulation's clock fast for what has waits in it (a before-and-after measurement's settles and legs, the engine gauge's sampling). The end-to-end suite sets it, so a nine-leg measurement takes seconds.

## Test

CI runs the full suite. Locally, run what you touched.

```bash
pytest                                      # all backend tests
pytest tests/test_tools_recipes.py          # one file
cd web && npm run test:run                  # vitest
cd web && npm run lint && npx tsc -b        # eslint, and the type check CI runs
cd agent && cargo test                      # the agent
cd helper && cargo test                     # the helper
```

`tsc --noEmit` checks nothing here: the root `tsconfig.json` is `files: []` with project references, so use `tsc -b`.

`pytest` forces simulation, `asyncio_mode=auto` and strict run-state transitions. Each test gets its own database. The rules that tests enforce (the simulation switch, agents execute and the control plane coordinates, no shell to nodes, sealed columns, and more) are listed in `AGENTS.md` at the root of the repository.

### Lint and format

```bash
black --check --diff tests/ spark_pulse/ && ruff check tests/ spark_pulse/
pre-commit run --all-files                  # black, ruff, eslint, prettier
```

### Gates that only move one way

- **Types.** `python scripts/check-types.py` runs mypy and compares it with `scripts/mypy-baseline.txt`. A new finding fails, and so does a fixed one that is still listed. `--update` rewrites the baseline and adds nothing unless `--allow-new` is given. Install the types the way CI does: `pip install -c scripts/types-constraints.txt -e . mypy types-PyYAML types-requests`.
- **Python coverage.** `pytest --cov=spark_pulse --cov-report=` then `python scripts/check-coverage.py` holds the package and a few files to `scripts/coverage-floors.json`. `--print` shows the numbers without judging.
- **Web coverage.** The vitest thresholds in `web/vitest.config.*` apply to every file under `src/`. Never lower them.
- **Database schema.** A changed column needs a step in `db.MIGRATIONS`, a bumped `db.SCHEMA_VERSION` and a new `tests/data/schema_v<N>.json`, or `tests/test_db_schema_snapshot.py` fails.

### Browser tests

Playwright specs live in `web/tests/e2e/` and run against a simulation backend serving the built UI. `scripts/run-e2e-tests.sh` is a fish script, so it needs `fish` installed.

```bash
cd web && npx playwright install chromium         # first run only
./scripts/run-e2e-tests.sh                         # the whole suite
./scripts/run-e2e-tests.sh --file tests/e2e/jobs.spec.ts --headed
./scripts/run-e2e-tests.sh --project mobile --port 8161
./scripts/run-e2e-tests.sh --profile spark-with-helper --file tests/e2e/helper-present.spec.ts
./scripts/run-e2e-tests.sh --file tests/e2e/jobs.spec.ts --repeat 30   # a test that fails now and then
./scripts/run-e2e-tests.sh --fleet mixed-mac
./scripts/run-e2e-tests.sh --control-only          # SPARK_PULSE_CONTROL_AGENT=off
./scripts/run-e2e-tests.sh --help
```

- The script builds the UI if it is missing, starts the backend, runs Playwright and stops it. A backend already on the port is reused and left running. `--port` (or `$E2E_PORT`) moves the backend and the base URL together.
- Two projects run every spec: `chromium` at 1280×900 and `mobile` at 390×844.
- The backend log goes to `/tmp/spark-pulse-e2e-backend.log`.
- `npm run test:e2e` in `web/` runs the suite against a backend you already started (`E2E_BASE_URL`, default `http://127.0.0.1:8100`). Start that backend with `--timeout-keep-alive 120`, as the script and CI do: uvicorn closes a connection after five idle seconds, and a test that reuses it then fails with `ECONNRESET` or `socket hang up`.
- A test is never retried: it passes or fails, and one that fails now and then has a cause. `--repeat N` runs every test N times, and a failed one keeps its trace (`web/test-results/`).
- Specs run in any order. A spec that changes state cleans up after itself over the REST API.

## Documentation site

The site is an Astro and Starlight project in `site/` that reads `docs/` in place.

```bash
cd site
npm install
npm run dev            # http://localhost:4321, reloads as you edit docs/
npm run build          # writes site/dist
npm run check          # links, anchors, images, nothing loaded from outside
npm test               # the old #/ links reach their pages (needs a build)
```

- A page needs `title` and `description` frontmatter and no `# H1`. Link to other pages with relative file links (`../reference/cli.md#install`).
- Add a new page to `site/sidebar.mjs`; `npm run check` fails for a published page that is not listed.
- `docs/design/`, `docs/research/` and `docs/reference/internals.md` are not published, so links to them go to GitHub.
- Mermaid diagrams are drawn at build time.
- The tables in `docs/reference/` (CLI, API, MCP, settings, helper actions) are written by `python scripts/generate-reference.py` from the code. Run it after changing one of them; `--check` fails on a stale page.
- The build also writes the site for programs, from the same files (`site/lib/agents.mjs`): each page as Markdown at its address with `.md` (`/docs/guide/tour.md`), `/llms.txt` with a list of them, `/llms-full.txt` with all of them, and `/robots.txt`. A new page is in them once it is in the sidebar. `site/lib/structured.mjs` holds the JSON-LD of the landing page and of each docs page: say there only what the page says.
- Astro caches rendered Markdown in `site/node_modules/.astro`. Delete it after changing a plugin in `site/lib/`.
- `SITE_URL` and `SITE_BASE` override the address in `site/site.config.mjs`.
- A UI change updates its screenshots: build the UI, run `./scripts/run-backend.sh --port 8123 --no-reload`, then `node web/scripts/capture-screenshots.mjs --base http://127.0.0.1:8123`.

## Build the node side

| Script | What it does |
|---|---|
| `build-agent.sh` | Builds the static musl agent for `TARGET` (default `aarch64-unknown-linux-musl`) in a podman or docker container, into `spark_pulse/agent/bin/`. `TARGET=aarch64-apple-darwin` builds the Mac agent on a Mac with cargo and `protoc`, no container. |
| `build-helper.sh` | Builds the glibc helper for `TARGET` (default `aarch64-unknown-linux-gnu`) on `ubuntu:22.04`, then runs `check-helper-binary.sh` on it. |
| `build-helper-ebpf.sh` | Compiles the helper's BPF objects into `helper/ebpf/prebuilt/`. |
| `check-helper-binary.sh` | Fails on a `GLIBC_` symbol above 2.35 or a `libnvidia-ml` or `libbpf` `NEEDED` entry. |
| `check-helper-no-test-roots.sh` | Fails when a release-profile helper carries a test trust root. |
| `check-darwin-agent.sh` | Fails when a Mac agent is not arm64, validly signed and linked only to what every Mac has. |
| `test-helper-sandbox.sh` | Runs every helper action's `dry-run` under its unit's sandbox (needs systemd and sudo). |
| `generate-proto.sh` | Regenerates the committed agent and helper protocol stubs. `tests/test_generate_proto.py` fails on a stale one. |
| `export-tuning-catalogue.py` | Writes the node-tuning catalogue the helper embeds (`helper/catalogue/tunings.json`). |
| `helper-trust.py` | The offline tool for the helper's signing keys and certificates. |
| `check-agent-only.sh` | Runs `tests/test_no_local_operations.py` and prints what may still act on this machine, and why. |
| `start-pgbouncer-ci.sh` | Starts PgBouncer in front of CI's PostgreSQL for the topology tests. |

`./scripts/native-deploy-check.sh <recipe-id>` is a manual check of a real deploy on a Spark, which the simulation cannot cover: it checks the server is up, deploys a recipe through the REST API, waits for readiness, requests `/v1/models` and tears the run down. Options: `--base-url`, `--engine`, `--model`, `--timeout`, `--keep`, `--help`. It needs `curl` and `jq`.

## CI

Pull-request workflows run on open, reopen and push. Editing a title or body starts nothing, except the title check. A retargeted PR is not re-tested by itself: push a commit or run **Unit tests** by hand.

`unit-tests.yml` starts with a `changes` job (`scripts/ci-changes.py`) that diffs the PR against its base and sets a flag per area: `agent`, `helper`, `python`, `ui`, `e2e`, `topology`, `site`. A job runs only when its flag is set. The path-to-area table is in the script and tested in `tests/test_ci_changes.py`; add a row when a new directory matters to a job. It fails open: an unknown path, an empty diff, a git error, a manual run, a change to the workflow or the script, and every PR into `main` run every job. `pre-commit` always runs. The `CI result` job runs last and fails if any job failed or was cancelled; a job skipped on purpose passes. Require that check, not the individual jobs.

Other workflows run what the simulation cannot, each on its own so it can be rerun alone.

| Workflow | What it proves | Run it yourself |
|---|---|---|
| `sudoers.yml` | The nmcli sudoers rules against a real sudo in Ubuntu, Debian and Fedora containers, only when the rules, their fixture or the test change. | Needs podman. `SPARK_PULSE_SUDO_CONTAINERS=1 pytest tests/test_sudoers_real_sudo.py`. |
| `real-runtime.yml` | A run goes from create to ready to removal on the real control plane, the real agent and Docker, with a CPU stub engine (`tests/real_runtime/`). | Needs Docker and `cd agent && cargo build --release`. Build `tests/real_runtime/stub_engine` as `spark-pulse-ci/stub-engine:ci`, then `SPARK_PULSE_REAL_RUNTIME=1 pytest tests/real_runtime`. |
| `wheel.yml` | The wheel installs in a clean virtualenv, boots in simulation and starts on the previous release's data (`scripts/check-wheel.py`, `scripts/check-upgrade.py`). | `python scripts/check-wheel.py dist/*.whl`; add `--require-agents` for a release. |
| `upgrade.yml` | The previous release's agent enrols against this control plane and updates over the stream (`tests/test_previous_release_agent.py`). | Set `SPARK_PULSE_PREVIOUS_AGENT` to that release's x86_64 musl agent. |
| `compat.yml` | Python 3.10, the real rsync, ssh, skopeo and `sudo -n -l`, and the real llama-benchy. | `pytest tests/test_external_tools.py tests/test_benchmarking_real_tool.py` |
| `types.yml` | The mypy baseline (above). | `python scripts/check-types.py` |
| `pages.yml` | Builds the docs site and publishes it from `main`. | `cd site && npm run build` |

The `site` job of `unit-tests.yml` builds the site with the default address and with a `/spark-pulse` base on every PR that touches `docs/` or `site/`.

## Branches and releases

Feature PRs go to `next`. A batch goes from `next` to `main` in one PR, and a push to `main` runs `release.yml`: semantic-release works out the version, the agents and helpers are built natively per architecture, `scripts/release.sh <version>` builds the wheel with them in a job that cannot publish, and the release job publishes it to PyPI. `release.sh` refuses to build a wheel without both agent binaries. Never edit the version in `pyproject.toml` by hand. PR titles are conventional commits (`feat`, `fix`, `docs`, `ci`, `chore`, `build`, `test`) with a lowercase subject; `scripts/check-pr-title.py` checks them.

The wheel carries the agent for `aarch64-unknown-linux-musl` and `x86_64-unknown-linux-musl`. The installer reads `uname -m` over SSH, and an update reads the platform the agent reports (`linux/arm64`, `linux/amd64`). Any other architecture is refused before anything is shipped.

To try a build on hardware before release, build the wheel as `release.sh` does, install it into the Python the control node's service runs (the interpreter in the unit's `ExecStart`), and restart the service. The control node's agent moves with the package; peers update through the agent's auto-update. [Upgrades](guide/upgrades.md) has the order.

## Configuration while developing

Settings are layered: `spark_pulse/config.yaml` (bundled), then `~/.config/spark-pulse/settings.json`, then environment variables. Secrets are in `secrets.json` (mode `0600`). The full list is [Configuration](reference/configuration.md).
