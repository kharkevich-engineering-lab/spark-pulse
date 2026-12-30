---
title: State and persistence
description: What the control plane stores and where, how the schema is versioned and migrated, and what is deliberately not kept.
---

## One database

Structured state lives in a single SQLAlchemy-backed database: deployments and their event history, nodes, the enrolment ledger, benchmark results, recipe customizations, scheduled deploys, run footprints, metric history, node events, the health sweep and the doctor's history, browser sessions, OAuth grants and the pending OIDC and OAuth states, MCP tasks, and in HA the leader lease and the shared settings, secrets, CA and library (see [HA](control-plane-ha.md#shared-state)).

SQLite in WAL mode by default — `~/.config/spark-pulse/spark-pulse.db`, mode `0600` because it holds OIDC tokens. SQLAlchemy is there so the scale case is a URL rather than a rewrite:

```yaml
database_url: postgresql+psycopg://spark@db.internal/spark_pulse
```

Install the driver with the `postgres` extra: `uv tool install 'spark-pulse[postgres]'`.

Every table is compiled for the PostgreSQL dialect in the test suite, so a SQLite-only column type fails in CI rather than in front of an operator. `spark-pulse db copy --to <url>` copies every table into an empty database, which is how a single control plane moves to PostgreSQL keeping its nodes enrolled.

## The schema has a version

`db.SCHEMA_VERSION` is stored as `meta.schema_version`; a database with no version row is baseline 1. `db.MIGRATIONS` maps each version above 1 to an additive step — new tables, new nullable columns, never destructive across a minor — that is idempotent and uses only the connection it is given. It must be exactly versions 2 to `SCHEMA_VERSION`. The current values are in `db.SCHEMA_VERSION` and `db.MIGRATIONS`.

`db.engine()` runs one startup sequence, under a lock that serialises two processes starting together (a PostgreSQL session advisory lock, or a `flock` on `<db>.startup.lock` beside a SQLite file):

1. Read the stored version. One that is not an integer is `SchemaVersionInvalid`; one newer than this build is `SchemaTooNew`, naming both. Both are refused **before any DDL**.
2. A database with no application tables is new: create it and stamp it current together.
3. An existing one is stamped 1 if it never was, its steps run in order, each committed with a stamp guarded on the version it started from, and `create_all` runs last as a net that creates nothing a step already made.

A permanent refusal is cached for the URL and logged once. `db.schema_status()` is the read-only reading — it never creates, stamps or migrates, and opens an existing SQLite file read-only.

In HA only the lease holder migrates: a replica on newer code than the database creates missing tables (the lease lives in one) and leaves the steps to whoever leads, which calls `db.migrate()` on taking the lease. A replica older than the database says so once and keeps waiting, polling the schema version, rather than starting (`app._acquire_before_runtime`); it never exits on its own.

## Importing the JSON files

Runs, nodes and benchmarks used to be JSON files. Each store imports its old file **once**, on first read, and records that in the `meta` table. An empty table does not trigger it, because deleting the last row would otherwise resurrect what an operator removed. The files are left where they are.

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

Every write is checked against the run state machine ([Reconciliation](reconciliation.md#one-phase-decided-on-the-server)). In HA each write also checks the lease row for this holder and term in the same transaction, so a deposed leader cannot commit one.

Finished records, finished download and image pull jobs and settled scheduled deploys are purged by `job_retention_days`, and the purge writes back only the rows it decided about, for the same reason.

## Metric history

The three samplers (GPU and memory, host pressure, engine metrics) hold their last hour of readings in memory. Every reading is also folded into the `metric_points` table, one row per node or run, kind and step:

| Points | Kept for | Rows at most, per kind and per node or run |
|---|---|---|
| One a minute | 2 days | 2,880 |
| One every 15 minutes | 30 days | 2,688 |

A point holds the mean, the low and the peak of its readings, so folding minutes into quarters of an hour loses no extreme. Deleting the run or removing the node deletes its rows. The minute being filled is in memory: a clean stop writes it, a crash loses at most that minute.

## What is not persisted, deliberately

The single readings behind the points are gone after an hour. Queries, alerts, percentiles and anything past 30 days are Prometheus's job.

What is kept is bounded on write: a run's events and a node's events at most 1000 rows each and nothing older than 30 days.
