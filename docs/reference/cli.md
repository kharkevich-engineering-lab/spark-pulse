---
title: CLI
description: Every spark-pulse command and option, and how to install and run the control plane and its agents from the command line.
---

The commands, with what they are for, come first. The generated [command reference](#command-reference) at the end lists every command and option the CLI has.

```bash
spark-pulse --help
```

## Running it

```bash
spark-pulse start [--host 127.0.0.1] [--port 8100] [--workers 1] [--env-file FILE] [--control-only] [--dry-run]
```

Starts the web app. `--dry-run` prints the command it would run and exits.
`--workers` must be 1: several workers would be several control planes on one
database, so replicas are separate processes on PostgreSQL with a cluster key
([HA runbook](../guide/ha-runbook.md)).
`--control-only` runs a control plane with no agent of its own — no GPU, Docker
or NVIDIA stack needed on this machine, every GPU node an agent-only peer. It is
the same as `SPARK_PULSE_CONTROL_AGENT=off`. The persistent route is
`control_plane: {agent: off}` in `settings.json`, or `spark-pulse install
--control-only`, which writes `Environment=SPARK_PULSE_CONTROL_AGENT=off` into
the unit and drops its dependency on Docker. The install also writes that
setting to the service user's `settings.json` before the unit starts (a file it
cannot parse stops the install), so a plain reinstall keeps it. `install
--with-agent` undoes it; `uninstall` leaves `settings.json` alone.

`--host` defaults to loopback. With `auth_enabled` off (the default) the API
answers unauthenticated callers, so a non-loopback bind exposes every mutating
endpoint to the network — the process refuses to start in that posture. To
serve other hosts, enable auth (`SPARK_PULSE_AUTH_ENABLED=true` plus the OIDC
config) and pass a real bind address, or set `SPARK_PULSE_ALLOW_INSECURE_BIND=1`
to accept the exposure explicitly. Turning auth on but leaving the OIDC provider,
client id or client secret unset is likewise refused rather than served open.

## As a service

```bash
spark-pulse install [--host …] [--port …] [--service-user …] [--user] [--no-start] [--role control|agent|both | --control-only | --with-agent]
                      [--database-url URL --cluster-key-file FILE --advertise-url https://… [--replica]]
spark-pulse status  [--user]
spark-pulse start-service [--user]
spark-pulse stop-service  [--user]
spark-pulse uninstall [--user]
```

`--user` installs a user-scoped systemd unit instead of a system-wide one.

### Install roles

`--role` says what this machine is. Without it, `both` is the install that has always been (a reinstall keeps a persisted control-only setting).

- `both`: the control plane and this machine's own agent. The unit and env file are unchanged.
- `control`: the control plane alone (`--control-only` is the same thing). The unit sets `SPARK_PULSE_CONTROL_AGENT=off` and has no `docker.service` dependency, so it starts on a machine with no Docker. The env file records `SPARK_PULSE_ROLE=control`. `--database-url`, `--cluster-key-file` and `--advertise-url` (https) are written to the env file (the env file is mode 0600 whenever `--database-url` is given, even over an older 0644 file; a system env file without one is 0644, and a user-scope one is always 0600), and a plain reinstall without `--role` keeps the role and these settings, an explicit `--role` replaces them. Values with spaces, quotes or backslashes are quoted for systemd. `--replica` requires all three: one of several control planes on one database (see the [HA runbook](../guide/ha-runbook.md)).
- `agent`: an agent-only node. There is no second installer: the package's own agent binary runs `spark-pulse-agent install --join`, which enrols, lays out the release and starts the agent's user unit. Pass the values the printed join command carries (`--join`, `--control`, `--enroll-target`, `--pin`, `--bundle-sha256`, optionally `--sudoers`, `--helper`, `--name`) and the token by `--token-file`, `--token-stdin` or `SPARK_PULSE_JOIN_TOKEN`; a token argument is refused because `ps` shows it, and the command refuses without a token (mint one with `spark-pulse node join-token`). The service options (`--host`, `--port`, `--service-user`, `--user`, `--no-start`) are refused with this role. Run it as the agent's user, not as root. A node with the join command's one-liner needs no Python at all.

`spark-pulse status` prints `role: control` or `role: agent` for those roles, and for `agent` reports the agent's unit. A system-scope `uninstall` also removes the agent's sudoers drop-ins and prints any it had to leave.

## Joining nodes

```bash
spark-pulse node join-token --name NAME [--ttl 900] [--preapproved] [--sudoers | --no-sudoers] [--helper] [--url URL]
```

Mints a single-use join token and prints the command to run on the new node. The token is shown once and is a credential: anyone holding it can enrol a machine until it expires (`--ttl`, 60 to 3600 seconds) or is used. `--preapproved` lets the node in without waiting for you to admit it. `--sudoers` (the default) has the node install the doctor's sudoers drop-ins (`nmcli,memory,tuning`); `--no-sudoers` leaves them out. `--helper` installs the privileged helper too. Both need sudo on the node. `--url` (or `SPARK_PULSE_URL`) names the control plane (default: this machine). With sign-in on, mint the token from **Nodes → Join a node** instead. See [Joining a node](../guide/joining.md).

## Several control planes

```bash
spark-pulse cluster key generate [--file PATH] [--force]
spark-pulse cluster key rotate --new FILE [--offline] [--accept-unreadable]
spark-pulse cluster adopt-ca [--directory DIR]
spark-pulse cluster adopt-settings [--settings FILE] [--secrets FILE] [--force]
```

`key generate` writes the 32-byte [cluster key](../guide/ha-runbook.md#the-cluster-key), mode 0600, to `--file` (default `$SPARK_PULSE_CLUSTER_KEY_FILE`, else `~/.config/spark-pulse/cluster.key`). It refuses to overwrite one: `--force` does, and makes every sealed row unreadable. `key rotate` re-seals every sealed value under the key in `--new` (created, mode 0600, when the file does not exist), on the leader's machine only; see [Rotating the key](../guide/ha-runbook.md#rotating-the-key). `adopt-ca` imports this machine's file CA, SSH bootstrap key and known hosts into the shared database, once. `adopt-settings` imports `settings.json` and `secrets.json`; the first HA start does it by itself, so use it to take another replica's files (`--force` needs both `--settings` and `--secrets`). The two `adopt` commands need the PostgreSQL database and the key configured, and refuse otherwise.

```bash
spark-pulse db copy --to postgresql+psycopg://USER:PASSWORD@HOST/DB
```

`db copy` copies every table of the configured database into an empty one of the same schema version, for moving a single control plane to PostgreSQL ([how](../guide/ha-runbook.md#moving-from-a-single-control-plane)). The URL can come from `--to`, from `SPARK_PULSE_COPY_TO`, or from stdin with `--to -`, so a password need not be on the command line. It refuses a target that holds any row (a schema a failed copy left behind is reused), a schema version that differs, and the same database on both sides; it prints the rows per table and checks, before it commits, both the counts and a digest of each table's contents (a SQL NULL stays NULL, a JSON null stays JSON null). Stop the control plane first. Sealed values are copied as they are, so the cluster key is the same on both sides.

## The privileged helper

```bash
spark-pulse install-helper [--apply] [--force] [--agent-user NAME] [--binary PATH] [--sudo-password-stdin]
```

`--binary` installs a helper binary other than the one this package ships.

Installs the helper's root services on **this** machine (the node page's Helper section does the same over SSH, for any node). `--agent-user` names the one account the helper will answer. It defaults to the account the control node's agent unit runs as, and warns when you name another; the plan and the apply always use the same account, the one you named. Without `--apply` it reads what is installed, makes the same decision `--apply` would make and prints what would change together with the one command to run (`spark-pulse install-helper --apply --agent-user <you>`); with `--apply` it does it: the command runs the agent's `install-helper` as you, which re-runs itself under `sudo` for the root part (you are asked for your password there), naming the account the plan named. Where sudo needs a password and no terminal is attached, pipe it in with `--sudo-password-stdin`: the first line of stdin (asked without echo on a terminal) is handed to the agent on its stdin, never as an argument or in a file. A password sudo refuses is reported as refused. After the files are in place it restarts the helper through its sockets and checks that each unit answers. The command is the package's own agent binary, unpacked into a private directory with its bundle and removed afterwards; nothing is a shell script. The helper binary goes to a root-owned directory, with `/etc/spark-pulse/helper.toml` and six systemd units (three sockets and the three services they start on demand); running it twice changes nothing, and an installed helper that is not healthy (a disabled socket, a missing binary) is repaired. The shipped version is read from a `.version` file the build leaves beside the helper and recorded in `/etc/spark-pulse/helper.version`; no helper binary is ever run to learn it. A helper newer than the one this package ships is not replaced unless `--force`, which installs with no signature check and is the recovery path after a suspected compromise.

## MCP over stdio

```bash
spark-pulse mcp [--url http://spark-a:8100]
```

A stdio bridge to a control plane's `/mcp` endpoint. Each message is forwarded over HTTP, so the tools and the protocol versions are the endpoint's own, and it works from any machine with spark-pulse installed. `--url` also reads `SPARK_PULSE_URL`; with neither, it bridges to this machine's own port. When the control plane has sign-in on, the first call opens your browser to sign in and approve the bridge, which then keeps its tokens in `~/.config/spark-pulse/mcp-bridge.json` and refreshes them. See [MCP](mcp.md).

## Recipes

```bash
spark-pulse recipes validate <path…> [--json]
```

Validates recipe files against the schema, version 1 or 2, and reports what is wrong with each. [Recipe format](recipe-format.md) lists every field. Useful in CI for a repository of your own recipes.

```bash
spark-pulse recipes list [--registry NAME] [--version TAG] [--json] [--dry-run]
spark-pulse recipes install <collection> [--version TAG] [--registry NAME] [--dry-run]
spark-pulse recipes update [--collection NAME] [--all] [--registry NAME] [--dry-run]
spark-pulse recipes auto-update [--enable | --disable | --dry-run]
```

Recipe collections published as OCI artifacts: list them, install every recipe of one collection, and update what you installed. `auto-update` with no option runs the update once and installs what it finds, if auto-update is enabled. `--dry-run` reports what would be updated, enabled or not, and changes nothing. `--enable` and `--disable` save the switch (in the settings, so it outlasts the command and, in HA, reaches every replica). While it is on, the control plane's background check applies the updates it finds, on its interval (`oci_background_check_interval_seconds`); a recipe with local edits is left alone unless `oci_auto_update_overwrite_local` is on. `--dry-run` cannot be combined with `--enable` or `--disable`.

## OCI registries

```bash
spark-pulse oci add-registry <name> <url> [--default]
spark-pulse oci list-registries
spark-pulse oci remove-registry <name>
```

Registries are stored in `registries.yaml`. Each names its own token endpoint in the `WWW-Authenticate` header it returns — ghcr.io at `/token`, Docker Hub at `auth.docker.io`, nvcr.io at `/proxy_auth` — and Spark Pulse follows whichever the registry asks for rather than assuming one.

## The node agent

The package's own agent binary (`spark-pulse-agent`) installs itself. These are what the join command, the SSH onboarding and `spark-pulse install --role agent` run; you seldom type them.

```bash
spark-pulse-agent install --join URL --control HOST:PORT --enroll-target HOST:PORT --pin PIN
                          --bundle-sha256 TARGET=SHA256,… (--token-stdin | --token-file PATH)
                          [--sudoers nmcli,memory,tuning] [--helper] [--name NAME]
                          [--sudo-password-stdin] [--dry-run] [--json]
spark-pulse-agent install --sudoers KIND,… --sudoers-only
spark-pulse-agent install-helper [--bundle FILE --bundle-sha256 HEX] [--agent-user NAME] [--force]
                                 [--sudo-password-stdin] [--dry-run] [--json]
spark-pulse-agent uninstall [--remove-identity] [--privileged-only] [--sudo-password-stdin] [--dry-run] [--json]
spark-pulse-agent render unit --control HOST:PORT [--user U] [--home DIR] [--name N]
spark-pulse-agent render sudoers <nmcli|memory|tuning> --user U [--sudo-version LINE]
```

`install` fetches the bundle from `--join`, holds it to `--bundle-sha256`, enrols over TLS after checking the CA against `--pin`, lays out the release, writes the user unit and the sudoers drop-ins (each checked with `visudo -cf`), installs the helper with `--helper`, and starts the unit. It runs as the agent's user, never as root; it asks for sudo only for the drop-ins and the helper. The token comes from `SPARK_PULSE_JOIN_TOKEN`, `--token-file` (0600) or `--token-stdin`; `--token` is refused because `ps` shows it. `--sudoers-only` writes the drop-ins and nothing else (the doctor's repair). `install-helper` re-runs itself under `sudo`. `uninstall` keeps the identity unless `--remove-identity`, so installing again rejoins as the same node. `render` prints what the installer would write, for the doctor to compare. `render sudoers` writes for this machine's own sudo unless `--sudo-version` gives the first line of `sudo -V` on the machine the drop-in is for (empty: it could not be read); a drop-in that sudo cannot take prints nothing and exits 3. `--dry-run` changes nothing, `--json` prints the report.

Run without a subcommand, the binary is the agent itself. Its flags are `--control`, `--enroll-target`, `--token-file`, `--trust-bundle`, `--pin`, `--dir`, `--name`, `--rotate`, `--reset-epoch`, `--enroll-only`, `--check-identity` and `--verbose`; its unit carries those it needs.

## Development scripts

Not part of the installed CLI, but in the repository:

```bash
./scripts/run-dev-server.sh      # backend :8100 (simulation, reload) + Vite :3000
./scripts/run-backend.sh         # backend only, simulation, Swagger at /docs
./scripts/run-production.sh      # real tools, built UI, no reload
./scripts/run-dev-oidc-full.sh   # + a mock OIDC provider on :9400
./scripts/run-e2e-tests.sh       # Playwright against a simulation backend
./scripts/check-agent-only.sh    # the "nothing runs locally" ratchet, and what is excused
./scripts/generate-proto.sh      # regenerate the agent protocol stubs (with grpcio-tools pinned to the grpcio floor)
./scripts/build-agent.sh         # build the node agent binary
./scripts/build-helper.sh        # build the glibc helper that ships beside it
./scripts/build-helper-ebpf.sh   # build the helper's BPF objects (pinned nightly, bpf-linker)
./scripts/test-helper-sandbox.sh # every helper action's dry run under its unit's systemd properties
```

## Command reference

Generated from the CLI itself by `scripts/generate-reference.py`; `spark-pulse COMMAND --help` prints the same.

<!-- generated:cli-commands -->
### `spark-pulse cluster adopt-ca`

Import this machine's file CA into the shared database, once.

```
spark-pulse cluster adopt-ca [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--directory` | directory |  | The agent directory holding ca/ (default: the control plane's own). |

### `spark-pulse cluster adopt-settings`

Import settings.json and secrets.json into the shared database.

```
spark-pulse cluster adopt-settings [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--settings` | file |  | A replica's settings.json (default: this machine's). |
| `--secrets` | file |  | A replica's secrets.json (default: this machine's). |
| `--force` | flag |  | Replace the settings already in the database and merge these secrets over the sealed ones. Needs --settings and --secrets. |

### `spark-pulse cluster key generate`

Write a new 32-byte cluster key, readable by its owner only.

```
spark-pulse cluster key generate [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--file` | file |  | Where to write it (default: $SPARK_PULSE_CLUSTER_KEY_FILE, else ~/.config/spark-pulse/cluster.key). |
| `--force` | flag |  | Overwrite an existing key. |

### `spark-pulse cluster key rotate`

Re-seal everything under a new cluster key; run on the leader's machine.

```
spark-pulse cluster key rotate [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--new` | file |  | The new key file. Created (0600) when it does not exist. |
| `--offline` | flag |  | Rotate with every replica stopped (no leader to run on). |
| `--accept-unreadable` | flag |  | Rotate even when some rows open under neither key (they stay as they are). |

### `spark-pulse db copy`

Copy every table of the current database into an empty one.

```
spark-pulse db copy [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--to` | text |  | The empty target database URL, e.g. postgresql+psycopg://user:pw@host/db. Or set SPARK_PULSE_COPY_TO, or pass - to read it from stdin: the password then stays off the command line. |

### `spark-pulse install`

Install this machine by role: control plane, agent only, or both.

```
spark-pulse install [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--host` | text |  | Systemd service bind address (default: what the installed service has, else loopback; non-loopback requires auth) |
| `--port` | integer |  | Systemd service bind port (default: what the installed service has, else 8100) |
| `--service-user` | text |  | System service Unix user (default: the invoking user) |
| `--user` | flag |  | Install a user-scoped systemd service |
| `--no-start` | flag |  | Install but don't start |
| `--role` | `control` or `agent` or `both` |  | What this machine is: control (the control plane, no agent, no Docker needed), agent (only a node's agent, joined with a token) or both (the control plane and this machine's own agent; the default, and what a reinstall keeps) |
| `--control-only` | flag |  | Same as --role control. It is persisted as control_plane.agent in the service user's settings.json, so a plain reinstall keeps it |
| `--with-agent` | flag |  | Same as --role both: run an agent for this machine again |
| `--database-url` | text |  | control: the shared database (SPARK_PULSE_DATABASE_URL) |
| `--cluster-key-file` | file |  | control: the cluster key every replica shares (SPARK_PULSE_CLUSTER_KEY_FILE) |
| `--advertise-url` | text |  | control: the https:// address replicas and agents reach this one at |
| `--replica` | flag |  | control: one of several control planes on one database (needs the three options above) |
| `--join` | text |  | agent: the control plane's web URL |
| `--control` | text |  | agent: HOST:PORT the agent dials |
| `--enroll-target` | text |  | agent: HOST:PORT of the enrolment listener |
| `--pin` | text |  | agent: SPKI pin of the cluster CA |
| `--bundle-sha256` | text |  | agent: TARGET=SHA256,... the bundles to trust |
| `--token-file` | file |  | agent: read the join token from this 0600 file |
| `--token-stdin` | flag |  | agent: ask for the join token (no echo) |
| `--sudoers` | text |  | agent: sudoers drop-ins, e.g. nmcli,memory,tuning |
| `--helper` | flag |  | agent: install the privileged helper too |
| `--name` | text |  | agent: this node's name |

### `spark-pulse install-helper`

Install the privileged helper's root units on this machine.

```
spark-pulse install-helper [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--apply` | flag |  | Do it (under sudo) instead of saying what would change |
| `--force` | flag |  | Install over an existing helper, even an older or newer one, with no signature check: the compromise-recovery path |
| `--agent-user` | text |  | The account this machine's agent runs as (default: read from its service) |
| `--binary` | file |  | A helper binary to install (default: the one this package ships) |
| `--sudo-password-stdin` | flag |  | Read the sudo password from the first line of stdin, for a machine whose sudo asks for one and no terminal is attached |

### `spark-pulse mcp`

Serve MCP on stdio, bridged to a control plane's /mcp endpoint.

```
spark-pulse mcp [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--url` | text |  | The control plane, e.g. http://spark-01:8100 (default: this machine). |

### `spark-pulse node join-token`

Mint a join token and print the command to run on the new node.

```
spark-pulse node join-token [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--name` | text |  | A name for the node that will join. |
| `--ttl` | integer | `900` | Seconds the token stays valid (60 to 3600). |
| `--preapproved` | flag |  | Let the node in without waiting for you to admit it. |
| `--sudoers`, `--no-sudoers` | flag | on | Install the doctor's sudoers drop-ins on the node (needs sudo there). |
| `--helper` | flag |  | Also install the privileged helper on the node (needs sudo there). |
| `--boot` | flag |  | A Mac starts the agent at boot, with nobody logged in (needs sudo there). The command carries it only to a Mac. |
| `--url` | text |  | The control plane, e.g. http://spark-01:8100 (default: this machine). |

### `spark-pulse oci add-registry`

Add a new OCI registry.

```
spark-pulse oci add-registry [OPTIONS] NAME URL
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `NAME` | argument, required |  |  |
| `URL` | argument, required |  |  |
| `--default` | flag |  | Set as default registry |

### `spark-pulse oci list-registries`

List configured OCI registries.

```
spark-pulse oci list-registries [OPTIONS]
```

### `spark-pulse oci remove-registry`

Remove an OCI registry.

```
spark-pulse oci remove-registry [OPTIONS] NAME
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `NAME` | argument, required |  |  |

### `spark-pulse recipes auto-update`

Switch recipe auto-update on or off, or run it once.

```
spark-pulse recipes auto-update [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--enable` | flag |  | Turn auto-update on and save it |
| `--disable` | flag |  | Turn auto-update off and save it |
| `--dry-run` | flag |  | Report what would be updated and change nothing |

### `spark-pulse recipes install`

Install a recipe collection from an OCI registry.

```
spark-pulse recipes install [OPTIONS] NAME
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `NAME` | argument, required |  |  |
| `--version` | text |  | Version tag (default: latest) |
| `--registry` | text |  | Registry name |
| `--dry-run` | flag |  | Show what would be installed |

### `spark-pulse recipes list`

List available recipe collections from OCI registries.

```
spark-pulse recipes list [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--registry` | text |  | Registry name to filter by |
| `--version` | text |  | Version tag to filter by |
| `--json` | flag |  | Output as JSON |
| `--dry-run` | flag |  | Show command without executing |

### `spark-pulse recipes update`

Check for and apply updates to installed OCI recipe collections.

```
spark-pulse recipes update [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--collection` | text |  | Collection to update |
| `--all` | flag |  | Update all collections |
| `--registry` | text |  | Registry to check |
| `--dry-run` | flag |  | Show available updates without applying |

### `spark-pulse recipes validate`

Validate recipe files against the published schema.

```
spark-pulse recipes validate [OPTIONS] TARGETS...
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `TARGETS` | argument, required |  |  |
| `--json` | flag |  | Output results as JSON |

### `spark-pulse start`

Start the Spark Pulse web server.

```
spark-pulse start [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--host` | text | `127.0.0.1` | Bind address (default: loopback; a non-loopback bind requires auth) |
| `--port` | integer | `8100` | Bind port |
| `--workers` | integer | `1` | Number of workers |
| `--env-file` | path |  | Environment file path |
| `--control-only` | flag |  | Run without an agent for this machine (no GPU or Docker needed): same as SPARK_PULSE_CONTROL_AGENT=off |
| `--dry-run` | flag |  | Show command without executing |

### `spark-pulse start-service`

Start the systemd service.

```
spark-pulse start-service [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--user` | flag |  | Start user-scoped systemd service |

### `spark-pulse status`

Check systemd service status.

```
spark-pulse status [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--user` | flag |  | Check user-scoped systemd service status |

### `spark-pulse stop-service`

Stop the systemd service.

```
spark-pulse stop-service [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--user` | flag |  | Stop user-scoped systemd service |

### `spark-pulse uninstall`

Remove the systemd service.

```
spark-pulse uninstall [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--user` | flag |  | Uninstall user-scoped systemd service |

### `spark-pulse upgrade`

Upgrade this control plane to the newest release, with a way back.

```
spark-pulse upgrade [OPTIONS]
```

| Option | Type | Default | What it does |
|---|---|---|---|
| `--user` | flag |  | Restart the user-scoped systemd service |
| `--yes` | flag |  | Do not ask before upgrading |
<!-- /generated:cli-commands -->
