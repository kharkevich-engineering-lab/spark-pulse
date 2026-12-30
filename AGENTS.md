# AGENTS.md

Guidance for anyone, person or coding agent, who changes this repository. This is the one copy: `CLAUDE.md` only imports it, so edit here. This page holds the rules and the traps. How each part is built is in **`docs/reference/internals.md`** (organised by area). Read the section for the area you are changing before you change it.

Spark Pulse is a FastAPI + React control plane and CLI for NVIDIA DGX Spark; Linux PCs with an NVIDIA GPU and Apple silicon Macs can be nodes too. It is compatible with [spark-vllm-docker](https://github.com/eugr/spark-vllm-docker): its recipe and mod *formats*, its engine images and its fabric addressing scheme are interchangeable. It runs a cluster its own way, through an agent on every node (`docs/upstream-cluster-parity.md`). No checkout of upstream is read: recipes come from the bundled set, OCI collections and `~/.config/spark-pulse`.

## Every change ships with its documentation

A fix or a feature is finished when the docs tell the truth again, **in the same PR**. Before you open it, go through this list, and say in the PR body what you updated or why nothing needed it.

| You changed | Update |
|---|---|
| What a user sees or does (a page, a setting, a default, a command, an error they act on) | The page under `docs/guide/` that covers it. A new feature gets its own section, or a page listed in `site/sidebar.mjs` |
| How something works inside | Its section in `docs/reference/internals.md`, and `docs/architecture/` when the picture changes |
| A setting, an environment variable, a CLI option, an MCP tool, the recipe or engine format | `python scripts/generate-reference.py` (`tests/test_generate_reference.py` fails when a page is out of date), then the hand-written text around the table |
| The helper's actions, or what the sensor or agent reads | `docs/reference/helper.md`, `docs/reference/host-telemetry.md` |
| Installing, upgrading or a default that changes for existing installs | `docs/guide/` install and upgrade pages, and a line for the release notes in the PR body |
| How a page looks | Its screenshots, see below |
| What the product is or runs on | `README.md` and the landing page in `site/` |
| A rule, a trap or a command on this page | This page |

- **Fix what you find.** A wrong sentence next to the one you change is part of the change. A bug fix whose old behaviour is described somewhere updates that too.
- **Remove with the feature.** What is deleted from the code is deleted from the docs, with its pictures.
- **Screenshots.** Retake one when a person would notice the difference: a new or moved control, a changed layout or label, not a changed number. Add one for a new page, or for a result that words do not show. `docs/development.md` has the commands; `--only <name>` takes a single picture, and a new one is added to `web/scripts/capture-screenshots.mjs` so it can be taken again. Each is taken dark and light. When several UI changes land together, retake them all from `next` once the last is merged, in one `docs:` PR, so that every picture shows the same interface. Open every picture before you commit it: healthy nodes, a run serving, no stray banner, and the host name `spark-01`. A caption says so when figures that look like a measurement come from the simulation.
- **Claims are checked.** A number in the docs was measured, and says on what. Simulated figures are never given as hardware results.
- **Plain and short.** Say what it does and what to do. No history of the change, no promise of a later one.

## Commands

```bash
# Setup
pip install -e ".[dev]"                 # Python (>=3.10; scripts default to python3.14)
cd web && npm install                   # Frontend

# Backend tests (pytest-env forces SIMULATION_MODE=1, asyncio_mode=auto, strict run-state transitions)
pytest                                  # all (CI's job; locally run what you touched)
pytest tests/test_tools_recipes.py      # one file
pytest tests/test_tools_recipes.py::test_list_recipes_parses_valid_and_skips_bad_yaml

# Frontend (run from web/)
npm run test:run                        # vitest, jsdom; `npm test` for watch mode
npm run test:run -- src/tests/hooks/useOperation.test.ts
npm run lint                            # eslint src/
npx tsc -b                              # type check (CI runs this; --noEmit checks nothing: root tsconfig is `files: []`)
npm run build                           # tsc -b && vite build -> ../spark_pulse/ui/

# E2E (Playwright, web/tests/e2e/playwright.config.ts, baseURL :8100)
./scripts/run-e2e-tests.sh              # builds UI if missing, starts a simulation backend, runs tests
./scripts/run-e2e-tests.sh --file <spec> --headed
./scripts/run-e2e-tests.sh --project mobile --port 8161   # 390x844 project, another port
./scripts/run-e2e-tests.sh --profile spark-with-helper    # also --control-only

# Python lint/format (pre-commit: black, ruff --fix, ruff-format, eslint, prettier for yaml)
black --check --diff tests/ spark_pulse/ && ruff check tests/ spark_pulse/
pre-commit run --all-files

# Run locally
./scripts/run-dev-server.sh             # backend :8100 (simulation, --reload) + Vite :3000 (proxies /api,/sse,/health)
./scripts/run-backend.sh [--port N] [--no-reload]   # backend only, simulation, auth forced off; Swagger at /docs
./scripts/run-dev-oidc-full.sh          # + mock OIDC provider on :9400
./scripts/run-production.sh             # real tools, serves built UI, no reload

# Docs site (run from site/)
npm install && npm run dev              # preview; `npm run build && npm run check && npm test` is what CI runs
python scripts/generate-reference.py    # from the root: rewrite the reference tables (--check only compares)

# Rust (node side)
cd agent && cargo test                  # the agent (static musl on Linux, a native binary on a Mac)
cd helper && cargo test                 # the helper (glibc); SPARK_PULSE_BPF_TESTS=1 for eBPF on a real kernel
./scripts/generate-proto.sh             # regenerate stubs after a .proto change (tests/test_generate_proto.py checks)
```

CI is the full test run: locally, run the targeted tests and lint for what you touched. The app refuses to serve the SPA unless `spark_pulse/ui/index.html` exists, so build the frontend before running the backend on its own. `spark_pulse/ui/` is gitignored build output. `docs/development.md` documents the dev scripts, CI and the branches.

## Layout

| Where | What |
|---|---|
| `spark_pulse/app.py` | App factory: middleware, routers, `/health`, `/version`, `/mcp`, SPA catch-all, `lifespan` (startup and the leader loops) |
| `spark_pulse/routers/` | Thin HTTP layer: calls `tools.<module>.<fn>()`, raises `HTTPException` |
| `spark_pulse/tools/` | Business logic, real implementations |
| `spark_pulse/mock/` | Simulation twins, profiles (`profiles.py`) and the simulated helper (`helper_sim.py`) |
| `spark_pulse/tools/backends/` | Run backends: `docker/` (`state`, `planning`, `images`, `replication`, `lifecycle`, `narrowing`, `memory_gate`, `compaction`), `native/` (a Mac's engines, run without a container), `kubernetes.py` (renders only), `runtime_report.py` |
| `spark_pulse/engines/` | Engine renderers and the registry (`registry.py`) |
| `spark_pulse/agent/` | Control-plane side of the agent: hub, enrolment, CA, bootstrap, doctor and its checks catalogue (`doctor_checks/`), protos |
| `agent/` (Rust) | The node agent: executor ops, `CheckNode`, `Diagnose`, install, self-update |
| `helper/` (Rust) | `spark-pulse-helper`: three root units (`serve`, `actions`, `caches`), the NVML `gpu-sensor`, eBPF probes, the trust chain |
| `web/src/` | React SPA: `pages/`, `components/`, `ui/` (primitives), `hooks/`, `lib/`, `i18n/` |
| `docs/` | The documentation, as Markdown: `guide/`, `architecture/`, `reference/`; `design/` and `research/` are repository files, not site pages |
| `site/` | The landing page and the docs site (Astro + Starlight, its own `package.json`), reading `docs/` in place |

## Rules that tests enforce

When one of these tests fails, fix the change, not the test. A ratchet's allowlist shrinks; it never grows without a stated reason.

- **The simulation switch.** `spark_pulse/tools/__init__.py` reads `SIMULATION_MODE` once at import and re-exports either `tools.<x>` or `mock.<x>`. Always go through the package (`from spark_pulse import tools; tools.native_runtime...`). A module the switch swaps needs a same-named twin in `mock/` and an entry in both `__init__` lists. `tests/test_mock_contract.py` is the source of truth.
- **Agents execute, the control plane coordinates.** Anything on a node (a container, an image, a GPU reading, a snapshot, a process) is reached through that node's agent, the control node included (over loopback; `service_for` has no local branch). `tests/test_no_local_operations.py` holds every module under `tools/` to it; `./scripts/check-agent-only.sh` prints what is still excused.
- **No shell to nodes.** The control plane sends typed ops (`CheckNode`, `Diagnose`, …), never a command line (`tests/test_no_shell_to_nodes.py`). A new `sh -c` in the agent needs a stated reason. Root work goes to the helper's declared actions (`InvokeHelper`) first; the narrow `sudo -n` drop-ins and SSH with sudo are the documented fallback, then a printed line for a human.
- **Only the backends call the runtime.** Nothing outside `native_runtime`, its mock twin and `tools/backends/docker/` calls the runtime's lifecycle functions or words its findings (`tests/test_run_backends.py`). `tools/deploy_dispatch.py` is the single entry point for routers, MCP, the reconciler and recovery.
- **`intent.py` imports nothing about execution** (`tests/test_tools_native_runtime.py`).
- **Every `/api` route is an MCP tool or excluded with a reason** (`mcp_tools.EXCLUDED_ROUTES`; `tests/test_mcp.py` checks against the OpenAPI schema).
- **Run-state writes go through the state machine.** `run_state.check_transition` against `TRANSITIONS`; under pytest an illegal transition raises `IllegalTransition`. If a test fails with `stopping → running`, mock the step that was skipped. Don't loosen the table.
- **Browser boundary.** CORS uses an explicit origin list, never `*`, and `CsrfMiddleware` refuses state-changing requests with a foreign `Origin` (`tests/test_security_boundaries.py`).
- **Settings writes are allowlisted** (`routers/settings.py`). `auth_enabled` and secrets live in the same file, so a new editable key goes into the allowlist on purpose. `hf_token` is only ever returned masked, and a serialised plan redacts any credential-named variable.
- **Sealed columns are inventoried** in `key_rotation.SEALED_COLUMNS` (`tests/test_key_rotation.py`). Add a new sealed column there.
- **Every table compiles for PostgreSQL** (`tests/test_db_and_sessions.py`). A new, renamed or retyped **column** needs an additive, idempotent step in `db.MIGRATIONS` and a higher `db.SCHEMA_VERSION`; a step uses only the `conn` it is given. A new **table** is built at start and needs neither. Both need the snapshot rewritten (`SPARK_PULSE_WRITE_SCHEMA_SNAPSHOT=1 pytest tests/test_db_schema_snapshot.py`).
- **Helper actions are declared once**, in `helper.proto` options. To add one: the message with its option, an `impl Action`, a line in `registry!` (`helper/src/catalogue.rs`), a `validate` test, a handler in `mock/helper_sim.py`, regenerated stubs, and the row in `docs/reference/helper.md`.
- **UI copy.** No English literals in `.tsx` under `pages/`, `components/`, `ui/` (`tests/lib/copy.test.ts`). Every `t()` key exists in `en.json` and `fr.json`, with no unused keys (`tests/lib/i18nKeys.test.ts`). A French value identical to the English one must be listed as deliberate. A missing key renders the key itself, never English.
- **Coverage thresholds** (vitest: 96% lines, 94% statements, 92% functions, 86% branches, over every file under `src/`) are a ratchet. Never lower them.
- **Type baseline** (`scripts/mypy-baseline.txt`, `python scripts/check-types.py`) only shrinks: a new finding fails, a fixed one must come out of the file (`--update`, which refuses additions). Findings depend on the libraries' types, so CI installs from `scripts/types-constraints.txt`.
- **Python coverage floors** (`scripts/coverage-floors.json`, `python scripts/check-coverage.py` after a `--cov=spark_pulse` run) sit just under the measure, for the package and for the agent wire, model store and run lifecycle files. Raise them when the measure rises; never lower them.
- **Docs links.** The site build fails on a relative link to a file that does not exist, and `npm run check` in `site/` fails on a broken link, anchor or image in the built output, on anything loaded from another origin, and on a published page missing from `site/sidebar.mjs`.
- **Generated reference.** The reference tables marked as generated in `docs/reference/` come from the code (`scripts/generate-reference.py`). Don't edit them by hand.

## Traps

- **Import form under pytest.** `from spark_pulse.tools import recipes` gives the **mock**. `import spark_pulse.tools.recipes` or `from spark_pulse.tools.recipes import fn` imports the **real** module *and rebinds* `spark_pulse.tools.recipes` to it for the rest of the process. Choose the form deliberately.
- **Patch where a name is defined.** `tools/native_runtime.py` only re-exports the Docker backend's submodules, and re-exporting is not patching. Patch `docker.state.publish_event`, `docker.lifecycle._wait_ready`, `docker.images.PULL_RETRY_BACKOFF_SECONDS`. Patch a name imported from elsewhere (`probe_ready`, `backends.docker.planning.get_registry`) where it is called. The same goes for names moved into `redaction`, `readiness`, `placement` and `runtime_errors`.
- **Unknown is never zero or absent.** A node that cannot be asked keeps its last reading and says why. A field NVML declines (`[N/A]` on a GB10) is absent, never 0. A counter that goes backwards gives `null` for that interval, never a negative. Every reading in the product follows this.
- **`running` means readiness was observed** (`ready_at`), not that a container is up. `status` (lifecycle) and `sync` (convergence) are separate fields. `run_state.phase_of` combines them into the one `phase` the UI shows.
- **Every path into `error` goes through `_record_error`**, which refuses an empty reason.
- **The engine runs as the operator, not root** (`ENGINE_USER`, resolved on the node). Setup steps that need root (`_apply_mods`, the launch script `chmod`) pass `user="root"` explicitly.
- **A recipe's port is a preference; a caller's `params.port` is a pin.** The planner moves the first and keeps the second.
- **Leader loops** register with `leadership.register_loop(name, start, stop)` in `app._register_leader_loops`. Don't start a singleton thread from `lifespan` directly. `--workers` above 1 is refused.
- **Simulation swaps the transport, not the logic.** Mocks reuse the real aggregators over `MockDockerService` and profiles (`SPARK`, `WORKSTATION`, `SPARK_WITH_HELPER`, `SPARK_WITHOUT_HELPER`, `OFFLINE`; fleets via `SPARK_PULSE_SIM_FLEET`). Add hardware behaviour to the profile, not to a mock-only path.
- **Each test gets its own database** (autouse fixture in `tests/conftest.py`, JSON migration sources pointed at `tmp_path`). Tests that need an HA lease take the `held_lease` fixture. `tests/integration/` runs only on PostgreSQL.
- **Rust tests share one process.** Don't change an environment variable the other tests read (`TMPDIR` above all): pass the value in. A test that waits on a flag clears it before it starts the thread that sets it.
- **No `pre_exec` for a command the agent runs on a Mac.** It makes Rust `fork`, and macOS can kill the child before it starts. External commands go through `executor/bounded.rs`, which uses `process_group(0)`.
- **GPU memory on a GB10 is in neither the cgroup nor RSS.** Only NVML's figure per process shows it. Anything that says who uses a node's memory reads NVML.

## Architecture, in one screen

Details for each item are in `docs/reference/internals.md`.

- **Request path.** SPA → `web/src/lib/api.ts` (one `json()` wrapper, 401 → `/login`) → `/api/*` routers → `tools/`. `/sse/*` streams metrics and deployment events; events are also stored (`tools/event_log.py`).
- **Runs.** `intent.resolve_intent` says *what* a run is (`RunIntent`, hashed as `intent_hash`). The backend's `realise` says *how* (ports, model file, containers, memory budget). `backend_for` always answers `DockerBackend` today. `tools/reconciler.py` converges nodes in the background and checks liveness. The pre-flight (`tools/preflight.py`) returns a `blocked` · `slow` · `ready` verdict.
- **Engines.** Specs come from the configured engine indexes (`engines/registry.py`); nothing about an engine ships in the wheel. Simulation reads `spark_pulse/mock/engines/*.yaml`. `engine_class(spec)` picks the renderer, and `GenericEngine` renders a solo engine from its spec alone. A recipe's `serves:` (chat, embedding, image, video, speech, transcription, music, decision) is checked against the engine's claim, and `benchmarking.DRIVERS` measures each kind.
- **Nodes.** Each node runs a static musl agent (mTLS, enrolled via the cluster CA; join tokens or SSH bootstrap) and optionally the glibc helper (three socket-activated root units plus the NVML sensor). The doctor (`agent/doctor.py`, checks in `agent/doctor_checks/`) diagnoses through typed `Diagnose` reads. Repairs go helper first, then SSH with sudo, then a printed line for a human. The health sweep runs the light tier on every node.
- **Models.** Presence and verification are judged on the control plane (`hub_cache.verify_listing`) from each node's `ListSnapshot`. Replication is a peer pull over mTLS when both agents support it, else rsync. Downloads can run on a node (`models.download_on`). A recipe can name extra repositories (`downloads`) and the files a run still reads after it starts (`keep_after_start`). A deploy copies what the run's nodes lack before any rank starts, and once the run is ready the rest is deleted (`models.narrow_after_start` turns that off).
- **State.** One SQLAlchemy database (SQLite WAL by default, PostgreSQL via `database_url`), with a versioned schema. Config layering: `spark_pulse/config.yaml` → `~/.config/spark-pulse/settings.json` → env vars. Secrets are in `secrets.json` (0600). In HA (PostgreSQL + cluster key) settings, secrets and the library live in the database and one replica holds the leader lease (`tools/leadership.py`).
- **Assistant.** A running model works the same MCP tools from inside the app (`tools/assistant.py`). What asks first is decided in code: a new tool that changes something asks by default, and one that takes or returns a credential goes into `NEVER`.
- **MCP.** `/mcp` (`mcp_http.py`) serves the catalogue in `mcp_tools.py`. Each tool is an in-process request to the REST API, so MCP behaviour is REST behaviour. With auth on, `/mcp` accepts only OAuth tokens from `oauth.py`.
- **Frontend.** One `PAGES` list in `App.tsx`. `web/src/ui/` is the primitives layer: pages import from `@/ui`, never the reverse. Nothing opens in a side panel but the assistant: something that needs more than a row gets a page (`ui/DetailHeader`) or a row that expands. Data comes through `hooks/useQuery.ts`, imports use the `@/` alias, and Playwright runs every spec at 1280×900 and 390×844.

## Conventions

- **Languages: Python for the control plane, Rust on the node, shell only where nothing else can run** (bootstrap: the few commands that fetch a binary before any of ours exists). CI, build and release scripts are exempt. Product code needs a stated reason for a new shell script, a shell command sent to a node, or a `sh -c` in the agent.
- **Words.** In operator-facing text a deployment is a **run** (code and API still say deployment), a machine is a **node**, an OCI bundle is a **collection**. Headings are short with no trailing period on page titles. Helpers that return a sentence take a `Translator`.
- **Tooltips.** Every control says what it is for: a `Button`, a table's `Th` and a `Field` carry a `tip` (what pressing it does, what the column holds, what the value is for), shown on hover and on focus by `ui/Tooltip`, never by the browser's `title`. A `Field` with a `hint` has said so already, and `tip={null}` says the element's own words are all of it (Cancel, Close). A tip adds something the label does not: one that repeats the label is noise. `tests/lib/tooltips.test.ts` counts the controls still without one in `tooltips.baseline.json`, by file; the count only goes down (`npm run tips:baseline` after adding tips).
- **UI controls.** One primary `Button` per page header. Row buttons are `size="sm"`. Filters use `Tabs variant="filter"` and section switches `Tabs variant="sections"`. A full-page load draws `ui/Skeleton`. Use the `ui/` primitive and don't hand-roll a control.
- **PR titles** are conventional commits with a lowercase subject. The type must be exactly one of `feat`, `fix`, `docs`, `ci`, `chore`, `build`, `test` (a refactor is `chore:`). Fix a wrong title with `gh api -X PATCH repos/<owner>/<repo>/pulls/<n> -f title=…`, because `gh pr edit` fails. Semantic-release derives the version, so never hand-edit it.
- **Branches.** A PR targets `next` and is squashed. `next` goes to `main` in one PR with a merge commit, and that publishes a release.
- **CI** (`unit-tests.yml`) works out what changed and runs pytest (SQLite and PostgreSQL), vitest, Playwright against a simulation backend, the Rust tests on Linux and macOS, the linters and the site build as separate jobs. `CI result` sums them up, and all must pass. A test that fails now and then has a cause: find it, don't retry it.
- **The repository is public.** No real host names, addresses, names or secrets in code, docs, pictures, commits or PRs. A security fix is described by what the code now requires.
- **Docs pages** have `title` and `description` frontmatter and no `# H1`; links between pages are relative file links with the extension (`../reference/cli.md#install`) and the site turns them into URLs. A new page goes into `site/sidebar.mjs` (the one sidebar). The address comes from `site/site.config.mjs` (`SITE_URL`, `SITE_BASE`). What to update with a change is at the top of this page.
- **No legacy shims.** When a subsystem is removed, delete its code. Data migrations (importing an old JSON file once, renaming installed recipes to slugs) are the only compatibility kept.
