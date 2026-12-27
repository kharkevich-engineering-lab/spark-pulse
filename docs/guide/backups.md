---
title: Backups and restore
description: Back up the control plane's state and restore it, with nodes that stay enrolled.
---

Back up the control plane's state. The models, the engine caches and the containers on the nodes are not part of it: models download again, and a node's identity is the node's own.

## What to back up

| What | Where | Back it up by |
|---|---|---|
| The database | PostgreSQL, or `~/.config/spark-pulse/spark-pulse.db` (SQLite) | `pg_dump`, or `sqlite3 spark-pulse.db ".backup copy.db"`. For SQLite, a copy of the file alone misses its `-wal` while the service runs. |
| The cluster key (HA) | The file `SPARK_PULSE_CLUSTER_KEY_FILE` names | Copy it. Keep it **apart from the database dump**: the two together are the CA. After a [rotation](ha-runbook.md#rotating-the-key), back up the new one; a dump from before it needs the old. |
| The CA | `~/.config/spark-pulse/agent/` (colocated); in the database, sealed (HA) | The directory, or the database and the key |
| Settings and secrets | `settings.json` and `secrets.json` in `~/.config/spark-pulse/` (colocated); in the database, secrets sealed (HA) | The directory, or the database and the key |
| Per replica | The service's environment file (`~/.config/spark-pulse/spark-pulse.env` for a user unit, `/etc/spark-pulse.env` for a system one) | Copy it: it holds `database_url` and the advertise address |

In a colocated install, the whole of `~/.config/spark-pulse/` is the backup: the database, the CA and node certificates, settings and secrets, `registries.yaml`, custom recipes and mods, and the SSH key and known hosts. Stop the service first, or use the SQLite command above for the database.

A colocated database holds OIDC session tokens, so treat a dump as sensitive.

## Restoring

1. Stop every control plane.
2. Restore the database. For HA, restore the same cluster key file too: a different key cannot open the sealed rows, and every replica refuses to start.
3. For a colocated install, restore `~/.config/spark-pulse/`.
4. Start one control plane, then the rest.

Nodes carry on. Their agents hold the highest epoch they have seen, which can be above what an older backup stored. A control plane that sees an accepted node report a higher epoch raises its term above it, and the node attaches. If a node is refused with a message naming a jump too large, run `spark-pulse-agent --reset-epoch` on that node. See [fencing](../architecture/agent.md#fencing).

A node that enrolled after the backup is not in the restored ledger and has to [join](joining.md) again. Runs started after the backup are not in its records, though their containers still run.

A lost cluster key with no copy is not a restore. See [the HA runbook](ha-runbook.md#a-lost-cluster-key).

## Practice

Restore into a scratch database once, before you need it. An HA database also needs its own PostgreSQL backups or point-in-time recovery; replication is not a backup.
