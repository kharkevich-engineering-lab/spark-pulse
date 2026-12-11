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
| [run-dev-server.sh](#run-dev-serversh) | Simulation | ✅ | Vite dev server | None | Full dev (frontend + backend, no auth) |
| [run-dev-oidc.sh](#run-dev-oidcsh) | Simulation | ✅ | Backend serves built UI | Mock OIDC | Backend + SSO dev (frontend on backend) |
| [run-dev-oidc-full.sh](#run-dev-oidc-fullsh) | Simulation | ✅ | Backend serves built UI | Mock OIDC | Full dev with backend reload |
| [run-backend.sh](#run-backends) | Simulation | ✅ | — | Forced off | Backend only (API testing, screenshots, `localhost:8100`) |
| [run-production.sh](#run-productionsh) | Production | ❌ | Built UI bundled | Configurable | Real environment (production mode) |
| [build-ui.sh](#build-uish) | N/A | N/A | N/A | N/A | Build frontend bundle only |
| [release.sh](#releasesh) | N/A | N/A | N/A | N/A | Bump version and build distributable |
| [native-deploy-check.sh](#native-deploy-checksh) | Production | N/A | — | N/A | Verify the native deploy path on a real Spark |
| [run-e2e-tests.sh](#run-e2e-testssh) | Simulation | ❌ | Built UI, served by the backend | Forced off | Run the Playwright end-to-end suite |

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

The script creates the Python venv and installs frontend dependencies if missing.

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

Every simulated node is a DGX Spark unless told otherwise. `SPARK_PULSE_SIM_PROFILE=workstation ./scripts/run-backend.sh` makes every node the lab workstation instead (#174): x86_64, an RTX 3060 with 12 GiB of its own memory, rootless Podman 4.9.3 with a CDI GPU, reporting agent facts the way a connected agent does. Recipe fit, the memory budget, the pre-flight's runtime checks and the platform refusal then run the workstation's paths. A test picks a machine per node with `spark_pulse.mock.profiles.use(address, profiles.WORKSTATION)`.

---

### `./scripts/run-dev-oidc.sh`

**Best for:** Backend development with OIDC auth enabled (SSO flow).

- Starts **mock OIDC provider** on port **9400**
- Creates `~/.config/spark-pulse/settings.json` and `secrets.json` with dev credentials
- Starts **backend** in simulation mode with auth enabled, serves built UI on port **8100**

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
- Also creates the Python venv from scratch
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

**Authentication:** Production auth mode is determined by your `settings.json`/`secrets.json` configuration or environment variables.

```bash
# Enable OIDC in production
SPARK_PULSE_AUTH_ENABLED=true spark-pulse start
```

> **Note:** In-memory token storage does not survive server restarts. For production deployments with persistent sessions, consider a Redis-backed token store.

---

## The deployment runtime

There is one: **native**. Spark Pulse drives Docker itself — it starts an idle
container from the engine's image, applies the recipe's mods over `docker
exec`, execs the rendered launch script with its output redirected to PID 1's
stdout (so `docker logs` carries it), and waits on the engine's readiness
endpoint. A deployment of N nodes is the same path, one container per rank.

There was a second runtime once — fork a script out of a checkout on disk,
track a PID, SIGTERM the process group — and `runtime` was the setting that
chose between them. It is a constant now: `/api/config` and `/api/settings`
report it so an operator can see what runs, nothing reads it to decide a path,
and no value in settings.json or the environment changes it. Deployment
*records* still carry a `runtime` field, which is a note about how a run was
made.

A deployment made by the removed runner before an upgrade is not abandoned: it
is still listed, its log file is still readable, and stopping it still signals
the PID it recorded. It simply cannot be recreated — redeploy it natively.
Startup names any such deployment that is still running.

`POST /api/deployments/plan` is the dry run: it resolves the
engine, image ref, model, mods, port, rendered command and container profile
without starting anything. The Deploy drawer's **Preview** button and the
`plan_deployment` MCP tool both call it.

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

- spark-pulse running with `runtime: native` (the script refuses otherwise)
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

### Testing v2 on a cluster

The `v2` branch (the run-backend work, #175) is never released: it does not go to PyPI and is not merged into `main`. To run it on real hardware, `.github/workflows/v2-build.yml` builds a wheel on every push to `v2` with the same steps as a release (both agents, the UI) and keeps it as a workflow artifact named `spark-pulse-v2-wheel` for 30 days. Its version is `2.0.0.dev<run>+v2.<sha>`, so `/version` and every agent say which commit is running.

**Only the control node is installed by hand.** On a two-Spark cluster that is the Spark running the `spark-pulse` service; the other Spark runs only an agent (a systemd unit pointing at `~/…/current/bin/spark-pulse-agent`), and nothing is installed on it.

1. Back up `~/.config/spark-pulse/` on the control node (settings, secrets, the database, the CA and node certificates). v2 has not changed the database so far, but it is the branch where that will happen.
2. Get the wheel. Download it on any machine with `gh` signed in and copy it to the control node, or run this there:

   ```bash
   gh run download --repo kharkevich-engineering-lab/spark-pulse \
     "$(gh run list --repo kharkevich-engineering-lab/spark-pulse --workflow v2-build.yml --branch v2 --status success --limit 1 --json databaseId -q '.[0].databaseId')" \
     -n spark-pulse-v2-wheel -D /tmp/spark-pulse-v2
   ```

3. Install it into the Python the service runs, not whatever `python3` is first on the path. `spark-pulse install` wrote that interpreter into the unit's `ExecStart`:

   ```bash
   systemctl --user cat spark-pulse.service | grep ExecStart   # drop --user for a system install
   /path/from/ExecStart/python -m pip install /tmp/spark-pulse-v2/*.whl
   systemctl --user restart spark-pulse.service
   ```

   The restart moves the control node's own agent too: it runs as a child of the control-plane process, from the package. Running engine containers are Docker's, not the service's, and survive the restart; startup recovery adopts them again from their labels.
4. The peer follows on its own. Every peer agent reports the SHA-256 of its binary on each heartbeat; every 5 minutes, with `agent_auto_update` on (the default), the control plane sends a connected peer whose digest is not the wheel's agent for that peer's architecture the new bundle over its stream, and the agent stages it, checks it runs, repoints `current` and restarts itself. The v2 agent is a different binary even where its Rust is unchanged (the version is compiled in), so the peer is moved. To skip the wait, use **Update agent** on the node in Fleet. A peer that is offline is moved at the first sweep after it reconnects.
5. Check: `/version` on the control node and the agent version on each node in Fleet say `2.0.0.dev…+v2.<sha>`.

To go back, install the release into the same Python (`… -m pip install spark-pulse==<version>`) and restart; the comparison is by digest, not by which version is newer, so the peer is moved back the same way.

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
