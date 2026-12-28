# Development

This document covers the development workflow: how to install dependencies, run the app locally in various modes, and use the provided scripts.

---

## Prerequisites

| Tool | Version | Purpose |
|---|---|---|
| Python | ≥3.10 (recommended: 3.14) | Backend |
| Node.js | Latest LTS | Frontend |
| npm | Latest | Frontend package manager |
| pip | Latest | Python package manager |

---

## Installation

```bash
# Python dependencies
python3 -m pip install -e ".[dev]"

# Frontend dependencies
cd web && npm install && cd ..
```

---

## Dev Scripts Overview

All scripts live in `scripts/` and are executable (`chmod +x`).

| Script | Mode | Hot-reload | Frontend | Auth | Use Case |
|---|---|---|---|---|---|
| [run-dev-server.sh](#scriptsrun-dev-serversh) | Simulation | ✅ | Vite dev server | None | Full dev (frontend + backend, no auth) |
| [run-dev-oidc.sh](#scriptsrun-dev-oidcsh) | Real tools | ✅ | Backend serves built UI (build it first) | Mock OIDC | SSO dev against this machine |
| [run-dev-oidc-full.sh](#scriptsrun-dev-oidc-fullsh) | Real tools | ✅ | Builds the UI if missing | Mock OIDC | The same, from a fresh checkout |
| [run-backend.sh](#scriptsrun-backendsh) | Simulation | ✅ | — | Forced off | Backend only (API testing, screenshots, `localhost:8100`) |
| [run-production.sh](#scriptsrun-productionsh) | Production | ❌ | Built UI bundled | Configurable | Real environment (production mode) |
| [build-ui.sh](#scriptsbuild-uish) | N/A | N/A | N/A | N/A | Build frontend bundle only |
| [release.sh](#scriptsreleasesh) | N/A | N/A | N/A | N/A | Bump version and build distributable |
| [native-deploy-check.sh](#scriptsnative-deploy-checksh) | Production | N/A | — | N/A | Verify the native deploy path on a real Spark |
| [run-e2e-tests.sh](#scriptsrun-e2e-testssh) | Simulation | ❌ | Built UI, served by the backend | Forced off | Run the Playwright end-to-end suite |

The rest of `scripts/` builds and checks the node side, and is what CI runs:

| Script | What it does |
|---|---|
| `build-agent.sh` | Builds the static musl agent for `TARGET` (default `aarch64-unknown-linux-musl`) in a podman or docker container, natively only, into `spark_pulse/agent/bin/`. `TARGET=aarch64-apple-darwin` builds the Mac's agent on a Mac with cargo and `protoc`, no container, signed ad hoc unless `CODESIGN_IDENTITY` names a certificate. |
| `build-helper.sh` | Builds the glibc helper on `ubuntu:22.04` for `TARGET` (default `aarch64-unknown-linux-gnu`), then runs `check-helper-binary.sh` on it. |
| `build-helper-ebpf.sh` | Compiles the helper's BPF objects into `helper/ebpf/prebuilt/`. |
| `check-helper-binary.sh` | Fails on a `GLIBC_` symbol above 2.35 or a `libnvidia-ml`/`libbpf` `NEEDED` entry. |
| `check-helper-no-test-roots.sh` | Fails when a release-profile helper carries a test trust root. |
| `test-helper-sandbox.sh` | Runs every helper action's `dry-run` under its unit's sandbox and restarts each unit (CI job `helper-sandbox`; needs systemd and sudo). |
| `generate-proto.sh` | Regenerates the committed agent and helper protocol stubs; `tests/test_generate_proto.py` fails on a stale one. |
| `export-tuning-catalogue.py` | Writes the node-tuning catalogue the helper embeds (`helper/catalogue/tunings.json`). |
| `helper-trust.py` | The offline tool for the helper's signing keys and certificates. |
| `check-agent-only.sh` | Runs `tests/test_no_local_operations.py` and prints what is still allowed to act on this machine, and why. |
| `start-pgbouncer-ci.sh` | Starts PgBouncer in front of CI's PostgreSQL for the topology tests. |

---

## Local Development Scripts

### `./scripts/run-dev-server.sh`

**Best for:** Frontend-heavy development (working on the React UI).

- Starts **backend** in simulation mode on port **8100** (mocks all tool calls)
- Starts **frontend** dev server on port **3000** (Vite, HMR)
- No authentication

```bash
./scripts/run-dev-server.sh
```

**Open:**
- Frontend: http://localhost:3000 (proxies API calls to backend)
- Backend API docs: http://localhost:8100/docs

The script creates the Python venv and installs frontend dependencies if missing, builds the UI once, and turns benchmarking on (`SPARK_PULSE_BENCHMARKING_ENABLED=true`) so the Benchmarks tab of Runs is there.

---

### `./scripts/run-backend.sh`

**Best for:** Backend-only development or API testing without a frontend.

- Starts **backend** in simulation mode on port **8100** (mocks all tool calls)
- No frontend. Auth is forced off with `SPARK_PULSE_AUTH_ENABLED=false`, so a
  `~/.config/spark-pulse/settings.json` left behind by `run-dev-oidc-full.sh`
  cannot turn it on here — with auth on this backend answers 401 to everything,
  and the documentation screenshot capture hangs on a login page it has no
  credentials for.

```bash
./scripts/run-backend.sh              # port 8100, hot-reload
./scripts/run-backend.sh --port 9000  # custom port
./scripts/run-backend.sh --no-reload  # disable auto-reload

# What the documentation screenshots are captured against:
npm --prefix web run build
./scripts/run-backend.sh --port 8123 --no-reload &
node web/scripts/capture-screenshots.mjs --base http://127.0.0.1:8123
```

**Open:** http://localhost:8100/docs (Swagger UI)

The script creates the Python venv if missing.

Every simulated node is a DGX Spark unless told otherwise. `SPARK_PULSE_SIM_PROFILE=workstation ./scripts/run-backend.sh` makes every node the lab workstation instead (#174): x86_64, an RTX 3060 with 12 GiB of its own memory, rootless Podman 4.9.3 with a CDI GPU, reporting agent facts the way a connected agent does. Recipe fit, the memory budget, the pre-flight's runtime checks and the platform refusal then run the workstation's paths. `SPARK_PULSE_SIM_FLEET=mixed-mac` puts a simulated Mac mini beside a Spark (#522); `./scripts/run-e2e-tests.sh --fleet mixed-mac` runs the browser tests over it. A test picks a machine per node with `spark_pulse.mock.profiles.use(address, profiles.WORKSTATION)`.

In simulation every node of the fleet has a connected agent (`mock/sim_agents.py`): it enrols through the control plane's own enrolment listener with a throwaway CA, opens a real session to the hub and answers the typed reads the pages ask (facts and heartbeats, `Diagnose`, `CheckNode`, the helper, `ProbeOutbound`, node stats, host events) from the simulated node's own model, so a demo shows a healthy install: both agents current, ports reported, the doctor giving results. Any other operation answers `UnknownOp`, which reads as unavailable. The CA and the identities live in a temporary directory and the ledger rows are removed on the way out, so nothing is left under `~/.config/spark-pulse`. `SPARK_PULSE_SIM_AGENTS=0` turns them off (the pytest default, so existing tests see what they always saw; a test of them sets it to `1`). `SIMULATION_MODE=1` refuses to start on a PostgreSQL `database_url`, because the simulated agents would take certificates from that cluster's CA; `SPARK_PULSE_SIM_ALLOW_DATABASE=1` is how a job with a throwaway server of its own (CI, `tests/integration`) allows it. `SPARK_PULSE_SIM_TIME_SCALE=0.05` runs the simulation's clock fast for what has waits in it (a before-and-after measurement's settles and legs, the engine gauge's sampling): the end-to-end suite sets it so a nine-leg trial is seconds. `SPARK_PULSE_SIM_FLEET=duplicate-id` is the fleet whose two Sparks report one machine-id, for the duplicate diagnostic.

---

### `./scripts/run-dev-oidc.sh`

**Best for:** Backend development with OIDC auth enabled (SSO flow).

- Starts **mock OIDC provider** on port **9400**
- Creates `~/.config/spark-pulse/settings.json` and `secrets.json` with dev credentials
- Starts **backend** with auth enabled on port **8100**, serving the built UI (`spark_pulse/ui/`, so build it first)

Neither OIDC script sets `SIMULATION_MODE`, so the backend runs the real tools against this machine. Prefix it with `SIMULATION_MODE=1` to work against the simulated cluster.

Both scripts overwrite `~/.config/spark-pulse/settings.json` and `secrets.json` with the dev values. `run-backend.sh` and `run-e2e-tests.sh` force auth off, so those files do not leak into them.

```bash
./scripts/run-dev-oidc.sh
```

**Open:** http://localhost:8100

**Dev credentials:**
| Field | Value |
|---|---|
| Provider URL | `http://localhost:9400` |
| Client ID | `spark-pulse-dev` |
| Client Secret | `dev-secret` |

Press `Ctrl+C` — the script cleans up all background processes (OIDC mock + backend).

---

### `./scripts/run-dev-oidc-full.sh`

**Best for:** Full-stack development with OIDC auth and hot-reload on the backend.

This script is similar to `run-dev-oidc.sh` but:
- Creates the Python venv if missing, as the other one does
- Rebuilds frontend if `spark_pulse/ui/` is missing
- Waits for all services to be ready before printing the startup banner

```bash
./scripts/run-dev-oidc-full.sh
```

**Open:** http://localhost:8100

**Dev credentials** (same as `run-dev-oidc.sh`):
| Field | Value |
|---|---|
| Provider URL | `http://localhost:9400` |
| Client ID | `spark-pulse-dev` |
| Client Secret | `dev-secret` |

---

## Production

### `./scripts/run-production.sh`

Starts the backend in **production mode** — real tools (no simulation), bundled UI, no auto-reload.

```bash
./scripts/run-production.sh              # port 8100, 1 worker
./scripts/run-production.sh --port 443   # custom port
```

`--workers` must be 1: several workers are several control planes on one database, each with its own agent hub and background loops, and both this script and `spark-pulse start` refuse anything else. Replicas are separate processes on PostgreSQL with a cluster key, and one of them leads at a time. In simulation (dev server, e2e, screenshots) a second process on the same database file is allowed on purpose and runs without the lease.

It binds `127.0.0.1`. Authentication comes from `settings.json`/`secrets.json` or the environment; see [Authentication](authentication.md). Sessions are database rows and survive a restart.

---

## The deployment runtime

There is one: **native**, through the Docker run backend. Each node's agent
drives Docker on that node: it starts an idle container from the engine's
image, applies the recipe's mods, execs the rendered launch script with its
output redirected to PID 1's stdout (so `docker logs` carries it), and the
control plane waits on the engine's readiness endpoint. A run of N nodes is
the same path, one container per rank. See
[Architecture](architecture/overview.md) for the layers.

`runtime` is a constant: `/api/config` and `/api/settings` report it, nothing
reads it to decide a path, and no setting changes it. Records also carry
`backend` (`docker`) and `intent_hash`.

`POST /api/deployments/plan` is the dry run: it resolves the
engine, image ref, model, mods, port, rendered command and container profile
without starting anything. The deploy dialog's **Preview** and the
`plan_deployment` MCP tool both call it; `POST /api/deployments/plan/kubernetes`
renders the same run as manifests and applies nothing.

### `./scripts/native-deploy-check.sh`

**Best for:** verifying the native path on real hardware — the one thing the
simulation-mode test suite cannot cover, since it needs a Docker daemon, a GPU
and the engine image pulled.

Deploys a recipe through the REST API, waits for readiness, hits `/v1/models`
on the served port, and tears the deployment down again. Any failure exits
non-zero after printing the deployment's log tail.

```bash
./scripts/native-deploy-check.sh qwen3-8b
./scripts/native-deploy-check.sh qwen3-8b --engine sglang --timeout 1200
./scripts/native-deploy-check.sh qwen3-8b --keep      # leave it running
./scripts/native-deploy-check.sh --help
```

**Prerequisites on the Spark:**

- spark-pulse running (the script checks that `/api/config` reports `runtime: native`)
- the engine image pulled and the recipe's model already in the local catalogue
- `curl` and `jq` on `PATH`

---

## End-to-end tests

### `./scripts/run-e2e-tests.sh`

**Best for:** checking the primary journeys through the real built SPA before
opening a PR — the same thing CI's `Run E2E tests` job does.

The specs live in `web/tests/e2e/` and drive a `SIMULATION_MODE=1` backend that
serves the built UI, so they exercise the routers and the mock tools together
rather than a mocked `fetch`. The script builds `spark_pulse/ui/` if it is
missing, starts the backend on port 8100, runs Playwright against it and stops
the backend again. A backend already listening on that port is reused and left
running.

```bash
./scripts/run-e2e-tests.sh                                # the whole suite
./scripts/run-e2e-tests.sh --file tests/e2e/jobs.spec.ts  # one spec
./scripts/run-e2e-tests.sh --headed                       # watch it happen
./scripts/run-e2e-tests.sh --ui                           # Playwright UI mode
./scripts/run-e2e-tests.sh --debug                        # step through it
./scripts/run-e2e-tests.sh --project mobile               # one viewport
./scripts/run-e2e-tests.sh --port 8111                    # a different port
./scripts/run-e2e-tests.sh --control-only                 # simulation with SPARK_PULSE_CONTROL_AGENT=off
./scripts/run-e2e-tests.sh --profile spark-with-helper --file tests/e2e/helper-present.spec.ts
./scripts/run-e2e-tests.sh --profile spark-without-helper --file tests/e2e/helper-absent.spec.ts
./scripts/run-e2e-tests.sh --help
```

First run only, to fetch the browser:

```bash
cd web && npx playwright install chromium
```

The backend log goes to `/tmp/spark-pulse-e2e-backend.log`; a failed run leaves
a report behind, viewable with `cd web; and npx playwright show-report`.

**Notes:**

- The script starts the backend with `SPARK_PULSE_AUTH_ENABLED=false`, so a
  `~/.config/spark-pulse/settings.json` left over from `run-dev-oidc-full.sh`
  cannot bounce the suite to the login page. CI has auth off already.
- `npm run test:e2e` from `web/` runs the suite against an
  already-running backend (`E2E_BASE_URL`, default `http://127.0.0.1:8100`).
  It has no `--pass-with-no-tests`: an empty suite is a failure.
- Specs are independent and run in any order. Anything that mutates backend
  state — the deploy journey, a model download — arranges and cleans up after
  itself over the REST API.
- **Two projects, one spec set.** `chromium` runs at 1280x900 and `mobile` at
  390x844, and both match every spec: a page that stops working on a phone
  fails rather than going unmeasured. `--project chromium` or
  `--project mobile` runs one of them — useful while reshaping a page, since
  the whole suite is twice the tests.
- `--port N` (or `$E2E_PORT`) moves the backend and the base URL together, so
  a run does not collide with a dev server already on 8100.
- `web/tests/e2e` is type-checked by `npx tsc -b` (and by `npm run build`) via
  `tsconfig.e2e.json`. `tsc --noEmit` checks nothing at all here — the root
  `tsconfig.json` is `files: []` with project references — so `-b` is the
  command, and it is what CI runs.
- The Monitoring page runs against the simulated cluster: each node's agent
  answers `GetNodeStats` with a GB10's numbers, so there is a real path to
  assert on. `page.route` still stubs the two shapes that cluster cannot
  produce — a machine with no GPU at all, and a control plane too old to
  answer per node.

---

## The documentation site

The landing page and the documentation are an Astro + Starlight project in `site/` with its own `package.json`. It reads `docs/` in place, so a page is edited where it always was.

```bash
cd site
npm install
npm run dev            # http://localhost:4321, reloads as you edit docs/
npm run build          # -> site/dist
npm run check          # links, anchors, images, nothing loaded from outside
npm test               # the old #/ links reach their pages (needs a build)
```

A page needs `title` and `description` frontmatter and no `# H1`; a page without frontmatter still builds, with its first `# Heading` as the title. Link to other pages with relative file links (`../reference/cli.md#install`) and to images under `docs/assets/`. A new page is listed in `site/sidebar.mjs`, the one sidebar; `npm run check` fails for a published page that is not in it. `docs/design/`, `docs/research/` and `docs/reference/internals.md` are not published: links to them go to GitHub. Mermaid diagrams are drawn at build time, so there is nothing to load in the browser. Astro caches rendered Markdown in `site/node_modules/.astro`: delete it after changing a plugin in `site/lib/`.

The address is `site/site.config.mjs`: `SITE_URL` and `SITE_BASE` override it (`SITE_URL=https://example.org SITE_BASE=/docs npm run build`). CI builds the default and a `/spark-pulse` base on every PR that touches `docs/` or `site/` (the `site` job), and `pages.yml` publishes from `main`. The JSON schemas in `spark_pulse/schemas/` are copied into the build at `/schemas/`.

## Which events start CI

Pull-request workflows run on open, reopen and push. Editing a PR's title or body starts nothing (a skipped job would replace a failed result on the same commit), except the title check, which re-reads the title. A PR retargeted to another branch is not re-tested by itself: push a commit, or run the **Unit tests** workflow by hand (Actions, Run workflow, pick the branch). A new push cancels the run before it.

### Which jobs run

`unit-tests.yml` starts with a `changes` job (`scripts/ci-changes.py`) that diffs the PR against its own base (for a stacked PR, the other PR's branch) and sets one flag per area: `agent`, `helper`, `python`, `ui`, `e2e`, `topology`, `site`. Each job runs only when its flag is true, so a docs-only PR runs the Python tests and the docs site build and skips the Rust, E2E and topology jobs and a web-only PR skips the Python and Rust ones. The mapping from paths to areas is in the script and tested in `tests/test_ci_changes.py`; add a row there when a new directory matters to a job.

It fails open. A path the script does not know, an empty diff, a git error, a change to `unit-tests.yml` or the script, a manual run and every PR into `main` run every job, so the release PR is always fully tested. `pre-commit` always runs. The `CI result` job runs last, always, and fails if any job failed or was cancelled (or `changes` itself failed); a job skipped on purpose passes. Require that one check, not the individual jobs.

## What CI checks beyond the unit tests

Four jobs run what the simulation cannot, each in its own workflow so it can be read and rerun alone.

| Workflow | What it proves | Run it yourself |
| --- | --- | --- |
| `real-runtime.yml` | A run goes from create to ready to removal on the real control plane, the real agent and Docker, with a CPU stub engine built in the job (`tests/real_runtime/`). The agent asks for a GPU on every container, so the job puts a no-op NVIDIA hook on Docker's path. | Needs Docker and `cd agent && cargo build --release`; then `SPARK_PULSE_REAL_RUNTIME=1 pytest tests/real_runtime` after building `tests/real_runtime/stub_engine` as `spark-pulse-ci/stub-engine:ci`. |
| `wheel.yml` | The wheel built as `scripts/release.sh` builds it installs in a clean virtualenv, boots in simulation, and starts on data the previous release left (`scripts/check-wheel.py`, `scripts/check-upgrade.py`). | `python scripts/check-wheel.py dist/*.whl`; add `--require-agents` for a release. |
| `upgrade.yml` | The previous release's agent enrols against this control plane, an operation it lacks reads as an outdated agent, and it updates over the stream (`tests/test_previous_release_agent.py`). | Set `SPARK_PULSE_PREVIOUS_AGENT` to that release's x86_64 musl agent. |
| `compat.yml` | Python 3.10, the real rsync, ssh, skopeo and `sudo -n -l`, and the real llama-benchy against a stub server. | `pytest tests/test_external_tools.py tests/test_benchmarking_real_tool.py`. |

The type baseline and the coverage floors are described under "Type and coverage gates" below. A changed column needs a migration: `tests/test_db_schema_snapshot.py` fails until `db.MIGRATIONS`, `db.SCHEMA_VERSION` and `tests/data/schema_v<N>.json` agree.

## Build & Release

### `./scripts/build-ui.sh`

Builds the React frontend bundle and copies it into `spark_pulse/ui/`:

```bash
./scripts/build-ui.sh
```

This is also run automatically by `run-production.sh` if the UI is missing.

---

### `./scripts/release.sh`

Bumps the version, builds the UI, and creates a Python source distribution and wheel:

```bash
./scripts/release.sh 1.2.3
```

This script:
1. Installs frontend dependencies and builds the React bundle
2. Updates the version in `pyproject.toml`
3. Runs `python3 -m build` to create `dist/` artifacts

### Branches and releases

Feature PRs go to `next`; a batch is merged from `next` into `main` in one PR, and a push to `main` runs `release.yml`: semantic-release works out the version, the agents and helpers are built natively per architecture, `release.sh` builds the wheel with them in a job that cannot publish, and the release job publishes it to PyPI. `release.sh` refuses to build a wheel without both agent binaries. Never hand-edit the version in `pyproject.toml`.

To try a build on hardware before it is released, build the wheel the way `release.sh` does (both agents in `spark_pulse/agent/bin/`) and install it into the Python the control node's service runs (the interpreter in the unit's `ExecStart`), then restart the service. The control node's agent moves with the package; peers are moved by the agent auto-update. [Upgrades](guide/upgrades.md) has the order.

Each node gets the agent for its own architecture (#170): the installer reads `uname -m` over SSH, and an update reads the platform the agent reports (`linux/arm64` · `linux/amd64`). The wheel carries both `aarch64-unknown-linux-musl` and `x86_64-unknown-linux-musl`, and an agent too old to report a platform is taken to be a Spark, as every one of them was. Any other architecture is refused before anything is shipped.

---

## Configuration Quick Reference

| File | Purpose | Survives Updates? |
|---|---|---|
| `config.yaml` | Bundled defaults (read-only) | ❌ |
| `~/.config/spark-pulse/settings.json` | Persistent overrides | ✅ |
| `~/.config/spark-pulse/secrets.json` | Secure secrets (mode `0600`) | ✅ |

### Priority Order

```
Environment variables > ~/.config/spark-pulse/settings.json > config.yaml
```

### Common Settings

| Key | Type | Default | Description |
|---|---|---|---|
| `webui_port` | int | `8100` | Port the web UI listens on |
| `auth_enabled` | bool | `false` | Enable OIDC authentication |
| `oidc_provider_url` | string | *(empty)* | OIDC provider URL |
| `oidc_client_id` | string | *(empty)* | OIDC client ID |
| `mcp_enabled` | bool | `true` | Enable MCP server |
| `deploy_ready_timeout_seconds` | int | `900` | How long a native deploy waits for the engine's readiness endpoint |
| `simulation_mode` | bool | *(env only)* | Set `SIMULATION_MODE=1` to mock tools |

The full list is [Configuration](reference/configuration.md).

## Type and coverage gates

Two gates only move one way.

- **Types.** `python scripts/check-types.py` runs mypy and compares its findings with `scripts/mypy-baseline.txt` (no line numbers, so an edit above a finding does not move it). A new finding fails; so does a fixed one still listed. `--update` rewrites the baseline and refuses to add a line unless `--allow-new` is given. mypy's output depends on the types of the libraries it reads, so install them the way CI does: `pip install -c scripts/types-constraints.txt -e . mypy types-PyYAML types-requests`, and regenerate the constraints and the baseline together.
- **Coverage.** `pytest --cov=spark_pulse --cov-report=` then `python scripts/check-coverage.py` holds the package and a few files to the floors in `scripts/coverage-floors.json`. `--print` shows the measure without judging it.
