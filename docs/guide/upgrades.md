---
title: Upgrades
description: Upgrade the control plane, then its agents and helpers, with a rolling upgrade for several replicas.
---

The order is the control plane, then the agents, then each node's helper. Agents and the helper follow the control plane on their own.

Back up first ([Backups and restore](backups.md)). A database moved to a newer schema cannot be run by an older release: it refuses with `the database is at schema version N, but this spark-pulse only knows version M`. Rolling back means restoring the backup.

## Knowing a release is out

The console marks the version in its corner when a newer release is on PyPI. The mark opens both versions, the release notes and an **Upgrade** button where this control plane [can upgrade itself](#from-the-control-plane-itself); where it cannot, it gives the reasons and the commands below. PyPI is asked only while somebody has the console open, and the answer is kept for six hours (half an hour when the request failed). `GET /api/update` gives the same answer: `update_available` is `null` when it is not known, with the reason in `detail`. On a closed network turn `update_check` off (Settings → General, or `SPARK_PULSE_UPDATE_CHECK=0`): no request is made then.

## The control plane

```bash
uv tool upgrade spark-pulse     # keeps the extras
spark-pulse stop-service
spark-pulse start-service
```

For an install made with pip in a virtual environment, use `<venv>/bin/pip install --upgrade spark-pulse` instead.
Add `--user` to both service commands for a user unit. `spark-pulse install` again rewrites the unit and keeps the role. On a startup the database is checked first: a newer schema is refused, and an older one is migrated at start (with several replicas, by the process that holds the leader lease). The agent of a colocated control plane is the packaged binary, so it moves with the package, and it stages the helper that package ships, so the control node's helper follows like a peer's ([The helper](#the-helper)).

### Moving a pip install to uv

Install with `uv tool install spark-pulse` (name the extras you use), then run `spark-pulse install` again, with `--user` if that is how you installed it. That points the service at the new install. Settings and data stay in `~/.config/spark-pulse/`.

It keeps the service's host, port and role, and every line you added to its environment file, and prints what it kept, by name. Pass `--host` or `--port` to change them.

It stops, and changes nothing, when:

- **The service would not start.** An address other than loopback needs sign-in, or `SPARK_PULSE_ALLOW_INSECURE_BIND=1` in the environment file: `/etc/spark-pulse.env`, or `~/.config/spark-pulse/spark-pulse.env` with `--user`. Do one of the two and run it again.
- **The unit was edited by hand**, or cannot be read. Pass both `--host` and `--port`.
- **The environment file cannot be read.** Fix its permissions first.

### From the control plane itself

The **Upgrade** button in the release dialog, `spark-pulse upgrade` (add `--user` for a user unit) and `POST /api/update/upgrade` do the three commands above with a way back. The dialog names each step as it runs, waits while the service restarts, and reloads the page when the new version answers; it can be closed meanwhile. It is offered only where it can work, and `GET /api/update/upgrade` gives the reasons when it is not: an install made by pip from PyPI (one made with uv keeps to the commands above, which the dialog shows), a site-packages the service may write, a SQLite database, one control plane, and a systemd unit that restarts on failure (the one `spark-pulse install` writes). With several replicas keep to [the rolling upgrade](#ha-a-rolling-upgrade).

What it does, in order, each step named in `~/.config/spark-pulse/upgrade.json` as it starts:

1. Backs up the database and `settings.json` and `secrets.json` into `~/.config/spark-pulse/backups/pre-<version>-<time>/`.
2. Downloads the wheel of the new release and of the running one, and refuses either unless its sha256 is the one PyPI publishes.
3. Installs the new wheel. An install that fails is put back, as below.
4. Checks it: a fresh Python imports the app and migrates a copy of the backed-up database. A build that fails is replaced by the old wheel at once, and nothing restarts.
5. Ends the service with a failure status after its ordinary shutdown, so the unit starts the new version. Nothing needs sudo.

A new version that fails to start three times is put back: the old wheel, the database and the two files from the backup. What was written between the backup and that moment is lost with it, which is seconds for a version that never came up. The old version then starts and the record says why.

Serving runs carry on across the restart. Download jobs and benchmarks do not: the plan counts them under `busy`, the dialog says so and its button then reads **Upgrade anyway**, and a start over the API that finds any is refused unless it says `{"confirm_busy": true}`. `self_update` off (Settings, or `SPARK_PULSE_SELF_UPDATE=0`) refuses the upgrade from both places. The backups are not pruned.

## Agents

Peers update themselves. With `agent_auto_update` on (the default; Settings → Nodes, or `SPARK_PULSE_AGENT_AUTO_UPDATE`) the control plane pushes the bundle it ships to every connected peer whose binary differs, over the agent's own stream. **Update** on a node (its tooltip reads *Update agent*), or `POST /api/nodes/{id}/update`, does it by hand (and runs the helper's update after it); turn the setting off to pin versions. A node is judged by its binary's SHA-256, not its version string, and the node list says **update available** until it matches. SSH is not involved. See [the agent's version](nodes.md#the-agents-version).

A node that is down when you upgrade updates when it reconnects.

**A bad build comes back out.** After an update the new agent is on trial. If it cannot start and connect, the unit's own restarts count its starts, and after three the agent returns to the version it replaced and exits so the unit starts that one. A start that fails only because the control plane is unreachable is not counted. The node's `rolled_back` field in `GET /api/nodes` then reads `needs a look: agent <version> was rolled back on this node`, and the control plane does not push that build again until a different one ships. **Update** pressed by hand tries it again.

An agent too old to update itself over the stream answers that it predates the operation. Reinstall it once from the browser ([Joining a node](joining.md#from-the-browser)) and it follows from then on.

## The helper

The helper updates itself from what its agent stages: on a peer the helper in the agent's bundle, on the control node the one in the package. It follows as soon as the agent is back on the new build, while `agent_auto_update` is on: an upgrade moves the whole chain at once. For ten minutes after a control plane starts the sweep comes every fifteen seconds, so a peer's agent is pushed within seconds of dialling back in and its helper right after it; then every five minutes. While that happens the overview and the node list say **Updating agent** or **Updating helper** where they would say an agent is outdated; **Agent outdated** is left for one that needs you: auto-update is off, the node rolled back from the release, or the update did not reach it. With it off, use **Reinstall** on the control node's page or `spark-pulse install-helper --apply` there. An update replaces the binary only: when a release changes the helper's unit files, reinstall it. Until release signing lands the update is unsigned and allowed by `allow_unsigned_updates` in `/etc/spark-pulse/helper.toml`; [Releases](../reference/releases.md#updating-the-helper) has the trade-off and how to turn it off. A node reports `helper_update` on `/api/nodes` as `current` (every unit runs the shipped build), `pending` or `unavailable: <reason>`. When a release changes the helper protocol the node reads `unavailable: needs a reinstall (protocol N→M)`: on the control node run `spark-pulse install-helper --apply --force`, and on a peer reinstall the agent with `force_helper` in the install request.

## HA: a rolling upgrade

Upgrade one replica at a time, **standbys first and the leader last**. Check who leads with `GET /health` on each (`"role"`), and take a replica out of the balancer while you work on it.

1. Upgrade a standby: `uv tool upgrade spark-pulse` (it keeps the PostgreSQL driver), `stop-service`, `start-service`. It rejoins as a standby.
2. Repeat for every other standby.
3. Stop the leader. It releases the lease at once; an upgraded standby takes it. The first upgraded leader migrates the schema, because only the lease holder migrates.
4. Upgrade the old leader and start it. It is a standby now.

Why this order:

- A replica on newer code than the database does not migrate. It waits until a replica that leads has: it logs `Database schema is version N, this build needs M: waiting for the leader to migrate it` and does not serve until then, so a standby that is quiet right after an upgrade is waiting, not hung. When an upgraded replica leads, it migrates and the waiting ones start.
- A replica on older code than the database refuses to start. So never leave a replica un-upgraded after an upgraded one has led.
- A standby serves its own copy of the UI and proxies API calls to the leader, which may still be a release behind. Across a minor release the API and the UI therefore only add: a new field or route, never a removal or a changed meaning.

Schema steps are additive (new tables, new nullable columns) and idempotent, and each runs in its own transaction with its version stamp.

Agents redial the new leader on their own and update after it does.
