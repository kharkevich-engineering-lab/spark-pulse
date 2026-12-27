---
title: HA runbook
description: Set up, run and repair several control planes on one PostgreSQL database.
---

Several control planes on one PostgreSQL database, one of them leading. [Topologies](topologies.md) says when to choose it; [How nodes and the control plane talk](../architecture/communication.md#high-availability) says how the lease, the standby proxy and the agent redial work. This page is what you do.

## What you need

- **PostgreSQL**, reachable from every replica. SQLite is one replica only: a second process on the same file is refused, and a SQLite file on shared storage is never supported. Install the driver on each replica with `uv tool install 'spark-pulse[postgres]'`.
- **A cluster key**, one file given to every replica.
- **TLS in front.** Each replica advertises an `https://` address that the other replicas and the agents reach it at. You terminate TLS; Spark Pulse does not.
- **No agent on a replica.** A replica runs `control_plane.agent: off`. A GPU machine that shares a replica's host runs a normal agent and [joins](joining.md).
- A Linux host. A replica needs `CLOCK_BOOTTIME` to notice a VM freeze, and refuses to start without it.

The database is the single point of failure. Use synchronous replication or a managed HA PostgreSQL service: if a failover brings back an older copy of the lease row, the term can go backwards and agents refuse it (they recover, see [fencing](../architecture/agent.md#fencing), but it is a restart you avoid by not losing writes).

## The cluster key

```bash
spark-pulse cluster key generate [--file PATH]
```

Writes a 32-byte key, readable by its owner only; it will not overwrite an existing file. Copy the same file to every replica and point `SPARK_PULSE_CLUSTER_KEY_FILE` at its absolute path. The key seals the CA, the secrets and the SSH key in the database. A database dump alone opens none of them, and the key plus the dump is the CA, so keep them in different places.

## Setting it up

On each replica:

```bash
spark-pulse install --role control --replica \
  --database-url postgresql+psycopg://spark@db.example/spark_pulse \
  --cluster-key-file /etc/spark-pulse/cluster.key \
  --advertise-url https://cp1.example
```

`--replica` needs all three options. They go into the service's environment file (`SPARK_PULSE_DATABASE_URL`, `SPARK_PULSE_CLUSTER_KEY_FILE`, `SPARK_PULSE_ADVERTISE_URL`), and a reinstall without `--role` keeps them. Each replica gets its own advertise address; the load balancer's address is not one of them. Start the first, then the rest.

The first replica to start creates the schema and takes the lease. On its first start it also imports its own `settings.json` and `secrets.json` into the database and scrubs the secrets from the files; settings are shared from then on. `database_url` stays per replica.

Load balancer:

| Traffic | Target | Check |
|---|---|---|
| Web port | Any replica; a standby proxies to the leader | `GET /health` |
| Agents, 8110 | Any replica; a standby names the leader | TCP |
| Enrolment, 8111 | The leader only, or list several replicas in `--enroll-target` | `GET /health?role=leader` |
| To send only to the leader | The leader | `GET /health?role=leader` (503 on a standby) |

A standby refuses `Enroll` with `not the leader`, so a balancer that spreads 8111 over standbys fails joins at random. Send 8111 to the leader, or give the join's `--enroll-target` a comma-separated list of replicas: the agent tries them in order and skips a standby.

Point agents at the balancer's address, or give them several: `--control` takes a comma-separated list, and an agent learns the replicas from the leader.

To see who leads, `GET /health` on a replica answers `{"role": "leader"}` or `"standby"`, and `GET /api/settings` reports `environment.leader` (holder, URL, term, and an `error` when this replica could not prepare to lead).

### Moving from a single control plane

A single control plane moves to HA with its history. Nothing about the nodes changes: the ledger, the run history, benchmarks, recipe customisations and OAuth grants all move, so no node joins again.

1. Create an empty PostgreSQL database and install the driver: `uv tool install 'spark-pulse[postgres]'`. A new `uv tool install` replaces the extras, so add `benchmarking` if you use the benchmark tool: `'spark-pulse[benchmarking,postgres]'`.
2. Stop the control plane (`spark-pulse stop-service`). A write after the copy is not in the copy.
3. Copy the database. On the machine that holds the SQLite file:

   ```bash
   spark-pulse db copy --to postgresql+psycopg://spark@db.example/spark_pulse
   ```

   It prints the rows copied per table and checks the counts in the target. It refuses a target that is not empty and a schema version that differs from this release's (start the control plane once on this release first, so it migrates, then stop it). A refused or failed copy leaves the target empty.
4. Generate the [cluster key](#the-cluster-key), then install this machine as the first replica with the PostgreSQL URL (see Setting it up). With the URL and the key file set in the environment, import the CA, the SSH key and the settings once:

   ```bash
   spark-pulse cluster adopt-ca
   ```

   The CA is the same one, so the cluster id carries over and every node stays enrolled. The first start imports `settings.json` and `secrets.json` by itself.
5. Start it, then add the other replicas.

The SQLite file stays where it was. Keep it until the HA cluster has run for a while: it is the way back.

`cluster adopt-ca` imports the file CA, the SSH bootstrap key and the known hosts, once. To take another machine's settings files instead, or to replace what is in the database:

```bash
spark-pulse cluster adopt-settings [--settings FILE --secrets FILE [--force]]
```

Both refuse unless the database is PostgreSQL and the cluster key opens.

Starting from an empty database instead has no ledger rows, so each node is refused as `not enrolled` until it enrols again: mint a token (`spark-pulse node join-token`) and run the join command on it. An admit does not apply, because there is no row to admit. The installer sees the unknown identity, sets it aside and enrols anew.

## Adding a replica

Install it the same way, with the same database and key and its own advertise address. It starts as a standby, serves the UI and proxies to the leader. Add it to the balancer. Agents pick it up from the next `Welcome`.

## Removing a replica

```bash
spark-pulse stop-service
```

A graceful stop releases the lease at once if this replica led; another takes it. Remove it from the balancer. Agents drop it from what they learned. An address you gave them in `--control` stays until you change the agent's unit and restart it.

## Failover

Nothing to do. If the leader dies, its lease lapses within 15 seconds, a standby takes it at the next term, agents redial and the reconciler picks up runs in flight. Commands that were mid-flight fail definitely; engines keep serving. A leader that cannot reach the database stops acting within 10 seconds and closes its agent streams, so a paused leader cannot give a node an old order.

To fail over on purpose, stop the leader gracefully.

## A stuck lease

The lease lapses by itself, so "stuck" means one of three things:

1. **No one leads, the database is up.** Read `GET /api/settings` on each replica and look at `environment.leader.error`. A replica that cannot open the cluster key or render the SSH identity refuses the lease, and says why. Fix that, or start another replica.
2. **A holder that should be gone is still renewing.** It is alive: a forgotten process, or a replica on another host. Find it from `environment.leader.holder` and `url`, and stop it.
3. **The database is the problem.** Every replica stops acting while it is unreachable. Fix it first.

Last resort, with every replica stopped: set the row's expiry to the past. Do not delete the row, because the term lives in it and a lower term is refused by the agents.

```sql
UPDATE control_lease SET expires_at = 0 WHERE name = 'control';
```

A damaged term is a different failure, with its own repair in [the HA record](../architecture/control-plane-ha.md#repairing-a-damaged-term).

## A lost cluster key

Without the key the sealed CA cannot be opened. Every replica refuses to start, and standbys reject the proxy header. There is no recovery command; keep a copy (see [backups](backups.md)).

If you have a copy of the key, put it back and start. If you have none:

1. Stop every replica.
2. Start from an empty database (or a new one), a new key from `spark-pulse cluster key generate` on every replica, and `adopt-settings` for the settings you still have as files.
3. The CA is new, so the cluster id changes and every node enrols again. On each node run a fresh join command; if the agent keeps its old identity, run `spark-pulse-agent --rotate` with the new values first.

## Rotating the key

Rotate when the key may have leaked, or on a schedule. The CA and every node certificate stay as they are, so no node enrols again.

```bash
spark-pulse cluster key rotate --new /etc/spark-pulse/cluster-2.key
```

Run it on the replica that leads (`GET /health` says which), with that replica's environment: the command matches the lease's address with this replica's `SPARK_PULSE_ADVERTISE_URL`, so two replicas on one host are told apart. Anywhere else it refuses and names the leader. `--new` is a file: it is created, mode 0600, when it does not exist. With every replica stopped, `--offline` rotates without a leader. A row that opens under neither key (an unregistered library kind that is not sealed, or a damaged one) stops the rotation before anything changes and exits non-zero, with a count per table; `--accept-unreadable` rotates anyway and lists those rows as "could not open".

What it does, in one database transaction:

1. Opens every sealed value with the current key and seals it again under the new one. The values are the CA's key, the issued-certificate records, the shared secrets, the SSH bootstrap key, and the registry credentials in the shared library. Nothing is left under the old key.
2. Opens each result with the new key before it commits. A value that does not open with the current key (a damaged row, the wrong key file) stops the rotation with nothing changed.
3. Records which key the cluster now uses, in the same commit.
4. Points `SPARK_PULSE_CLUSTER_KEY_FILE` in this machine's service environment file at the new key, when it names the old one. Restart the service.

A library kind nobody registered is re-sealed if it opens with the current key and otherwise left as it is and listed. The command prints what to do next before it prints anything else, and removes a key file it created if the rotation fails.

Then give the new key file to every other replica, point `SPARK_PULSE_CLUSTER_KEY_FILE` at it and restart each. Until a replica does, it reads with the old key and what it cannot open fails with an error that says the key was rotated and names the new key file: a message, never wrong data. A replica already running fails its next read of a sealed value that way, until it is restarted. Requests a standby proxies to a leader on the other key are refused until both are on the same one.

A replica that has not restarted cannot write under the old key: after the rotation, sealing a certificate renewal or a saved secret with it is refused with the same message, so nothing lands unreadable. On every start in HA mode a replica also checks that each sealed row opens with its key, and logs the ones that do not.

Keep the old key until every replica is on the new one, then retire it; the new key goes into [backups](backups.md) at once. A database backup taken before the rotation needs the old key.

`spark-pulse cluster key generate --force` is not a rotation: it replaces the file and makes every sealed row unreadable, which is the lost-key case above.

See also [Backups and restore](backups.md) and [Upgrades](upgrades.md).
