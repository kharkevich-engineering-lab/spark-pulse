# CLI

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

Validates recipe files against the schema — v1 or v2 — and reports what is wrong with each. Useful in CI for a repository of your own recipes.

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
spark-pulse-agent render sudoers <nmcli|memory|tuning> --user U
```

`install` fetches the bundle from `--join`, holds it to `--bundle-sha256`, enrols over TLS after checking the CA against `--pin`, lays out the release, writes the user unit and the sudoers drop-ins (each checked with `visudo -cf`), installs the helper with `--helper`, and starts the unit. It runs as the agent's user, never as root; it asks for sudo only for the drop-ins and the helper. The token comes from `SPARK_PULSE_JOIN_TOKEN`, `--token-file` (0600) or `--token-stdin`; `--token` is refused because `ps` shows it. `--sudoers-only` writes the drop-ins and nothing else (the doctor's repair). `install-helper` re-runs itself under `sudo`. `uninstall` keeps the identity unless `--remove-identity`, so installing again rejoins as the same node. `render` prints what the installer would write, for the doctor to compare. `--dry-run` changes nothing, `--json` prints the report.

Run without a subcommand, the binary is the agent itself (`--control`, `--dir`, `--rotate`, `--reset-epoch`, `--enroll-only`, `--check-identity`); its unit carries those flags.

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
