# State and persistence

## One database

Structured state lives in a single SQLAlchemy-backed database: deployments and their event history, nodes, the enrolment ledger, benchmark results, recipe customizations, scheduled deploys, run footprints, node events, the health sweep and the doctor's history, browser sessions, OAuth grants and the pending OIDC and OAuth states, MCP tasks, and in HA the leader lease and the shared settings, secrets, CA and library (see [HA](control-plane-ha.md#shared-state-settings-secrets-the-ssh-identity-and-mcp-confirmations)).

SQLite in WAL mode by default — `~/.config/spark-pulse/spark-pulse.db`, mode `0600` because it holds OIDC tokens. SQLAlchemy is there so the scale case is a URL rather than a rewrite:

```yaml
database_url: postgresql+psycopg://spark@db.internal/spark_pulse
```

```bash
pip install spark-pulse[postgres]
```

Every table is compiled for the PostgreSQL dialect in the test suite, so a SQLite-only column type fails in CI rather than in front of an operator. `spark-pulse db copy --to <url>` copies every table into an empty database, which is how a single control plane moves to PostgreSQL keeping its nodes enrolled.

## The schema has a version

`db.SCHEMA_VERSION` is stored as `meta.schema_version`; a database with no version row is baseline 1. `db.MIGRATIONS` maps each version above 1 to an additive step — new tables, new nullable columns, never destructive across a minor — that is idempotent and uses only the connection it is given. It must be exactly versions 2 to `SCHEMA_VERSION`. The current values are in `db.SCHEMA_VERSION` and `db.MIGRATIONS`.

`db.engine()` runs one startup sequence, under a lock that serialises two processes starting together (a PostgreSQL session advisory lock, or a `flock` on `<db>.startup.lock` beside a SQLite file):

1. Read the stored version. One that is not an integer is `SchemaVersionInvalid`; one newer than this build is `SchemaTooNew`, naming both. Both are refused **before any DDL**.
2. A database with no application tables is new: create it and stamp it current together.
3. An existing one is stamped 1 if it never was, its steps run in order, each committed with a stamp guarded on the version it started from, and `create_all` runs last as a net that creates nothing a step already made.

A permanent refusal is cached for the URL and logged once. `db.schema_status()` is the read-only reading — it never creates, stamps or migrates, and opens an existing SQLite file read-only.

In HA only the lease holder migrates: a replica on newer code than the database creates missing tables (the lease lives in one) and leaves the steps to whoever leads, which calls `db.migrate()` on taking the lease. A replica older than the database says so once and keeps waiting, polling the schema version, rather than starting (`app._acquire_before_runtime`); it never exits on its own.

## Migrating from the JSON files

Earlier builds kept deployments, nodes and benchmarks in JSON files. Each store imports its old file **once**, on first read, recorded in a `meta` table — not inferred from an empty table, because deleting the last row would re-import and resurrect what an operator had removed. The JSON files are left where they are.

This is the one compatibility path kept deliberately: it is somebody's data, not somebody's code.

## What is a file on purpose

| Path | Why |
|---|---|
| `~/.config/spark-pulse/agent/` | The CA key and node certificates, `0600`, read by tooling. In HA the CA is sealed in the database instead. |
| `~/.config/spark-pulse/settings.json` | Config, layered under env vars. In HA the shared settings are a database row and only `database_url` stays here. |
| `~/.config/spark-pulse/secrets.json` | Secrets, `0600`. Never returned unmasked. Sealed in the database in HA. |
| `~/.config/spark-pulse/custom-recipes/`, `custom-mods/` | Yours to edit by hand. In HA the database holds them and each replica's files are a rendering (`library_store.py`). |
| `registries.yaml` | OCI registry list. Rows in the database in HA (sealed: it holds credentials), rendered to the file. |
| `~/.cache/spark-pulse/` | Index and metadata caches. |

## Deployment records

A record is a SQLAlchemy row with `id`, `status` and `runtime` promoted to columns and the rest kept as a JSON document — so a new field (`sync`, `sync_reason`, `sync_intent`, `ranks`, `orphans`, `intent_hash`, `serves`) needs no migration.

Records are written **per row**, never as "the set is now this": a whole-set save read before a concurrent create would delete the deployment somebody made in between.

Every write is checked against the run state machine (`run_state.check_transition`): under the test suite an illegal transition raises and nothing is written; on a running control plane it is logged as an error and written. In HA each write also checks the lease row for this holder and term in the same transaction, so a deposed leader cannot commit one.

Finished records are purged by `job_retention_days`, and the purge writes back only the rows it decided about, for the same reason.

## What is not persisted, deliberately

The engine-metrics window — one hour of five-second readings per deployment — and the host-pressure window per node are in memory only and lost on restart. Retention is Prometheus's job; the windows exist so you can see the last hour without deploying one, and pretending they survive a restart would be worse than saying they do not.

What is kept is bounded on write: a run's events and a node's events at most 1000 rows each and nothing older than 30 days.

## Tests

Every test gets its own database through an autouse fixture, which also points every JSON migration source at a temporary directory — without that, a test run would import the developer's real deployments.
