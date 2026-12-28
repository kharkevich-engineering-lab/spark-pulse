---
title: Security
description: What is open by default and to whom, the ports, how to turn on sign-in, and what the certificates, secrets and the helper may do.
---

This page says what each setting does and when to use it. Spark Pulse controls machines, so the question is always who can reach it.

## Who can reach it

With sign-in off, which is the default, the API answers every caller. Whoever can open the web port can deploy any image on your nodes, read logs and settings, mint join tokens and admit nodes. That is a fine choice on a machine only you reach, or on a home or lab network you trust, and many installs run that way. Two things decide who can reach it: the address it listens on, and whether sign-in is on.

| Port | What | Open to |
|---|---|---|
| 8100 | The UI, `/api`, `/sse`, `/mcp` over HTTP | the address the service binds. Loopback unless you change it. |
| 8110 | The agents' session stream (mTLS) | every interface. A client needs a certificate this cluster issued. |
| 8111 | Enrolment (TLS) | only while a join token is live or an install is running. Needs a token. |
| 22 | SSH on a node | used for the first install, for model copies when two agents cannot copy directly, and for a doctor repair that needs sudo. You control it. |
| engine port, 8000 by default | A run's own API on its node | what the engine and the network allow. Spark Pulse does not put sign-in in front of it. |

### Listening on the network

`spark-pulse start` and the service unit bind `127.0.0.1`. To reach the UI from another machine, choose one:

- **Turn sign-in on** ([Authentication](../authentication.md)), then bind a wider address with `--host`, for example `spark-pulse install --host 0.0.0.0`.
- **Stay open on a network you trust.** Bind the wider address and set `SPARK_PULSE_ALLOW_INSECURE_BIND=1` in the service's environment file (`~/.config/spark-pulse/spark-pulse.env` for a user unit, `/etc/spark-pulse.env` for a system one). Without it the service refuses to start on a non-loopback address with sign-in off, and says why. The install command warns about this too.
- **Keep loopback** and reach it through an SSH tunnel or a reverse proxy that signs people in.

The refusal reads `Refusing to bind '0.0.0.0' with authentication disabled …`. The check reads the address the launcher reports, so a bare `uvicorn --host 0.0.0.0` bypasses it.

### What a browser may do while sign-in is off

The browser is the one caller you do not fully control, since any page you visit can try to talk to a service on your network. Three rules limit it.

- **Origin.** A state-changing request from a browser must come from this server's own origin, or one listed in `cors_allowed_origins` in `settings.json`. A request with no `Origin` header (curl, a script, the MCP bridge) is not a browser and passes.
- **Host name.** A request's `Host` must be a name this machine is known by: an IP address, `localhost`, a single-label name (`spark-01`), a name under `.local`, `.lan`, `.home.arpa`, `.internal` or `.localhost`, this machine's own host name, the host of `external_url` or the advertise URL, or a name you list. Anything else is answered `421`. Reaching the machine by its IP address or its usual host name needs no setting.
- **Listed names.** To allow another name, add it to `settings.json` and restart, or set the environment variable:

```json
{ "allowed_hosts": ["spark.example.com"] }
```

```bash
SPARK_PULSE_ALLOWED_HOSTS=spark.example.com,spark-gw.example.com
```

`/health`, `/agent/bin` and `/agent/bundle` are exempt. The check is off in simulation, and off whenever sign-in is on, because a session cookie is only ever sent to the name it was issued for. `allowed_hosts` cannot be changed from the API. The refusal text is in [Troubleshooting](troubleshooting.md#the-ui-says-host-is-not-one-this-server-answers-to).

## Turning on sign-in

[Authentication](../authentication.md) has the steps: any OIDC provider, a redirect URI, a client id and secret, and a restart. Then:

- **Who may sign in.** The provider decides who can authenticate. `auth_allow` narrows who may use this control plane, by provider subject, verified email or group. Unset, anyone the provider authenticates may sign in, and startup logs that. Taking someone off the list ends their browser sessions and MCP tokens at once.
- **`external_url`.** Set it whenever a proxy is in front or the host name is fixed. It is also the issuer MCP clients see.
- **A half-configured provider is refused.** With `auth_enabled` true and a provider URL, client id or secret missing, the service does not start.
- **What it changes elsewhere.** Pre-approved join tokens become available, the host-name check turns off, and the helper carries disruptive repairs (see below).
- **MCP.** `/mcp` then accepts only OAuth access tokens issued for it. Minting join tokens, admitting nodes and managing OAuth grants are never MCP tools.

## The assistant

[The assistant](assistant.md) is one of your running models, using the same requests as the pages, as the person who is signed in. It can do nothing that person cannot.

- **What it reads can try to steer it.** A log, a model card or a node's name is text from elsewhere. So the control plane, not the model, holds the rules: a change that can lose, add or set something waits for your **Approve**, and it is carried out as it was shown.
- **No credentials.** The tools that read or write a secret, install an agent or repair a node are not offered to it.
- **Who sees it.** Conversations and memory belong to the person signed in. With sign-in off, everyone who can open the app shares them.

## Join tokens, secrets and settings

- **A join token** is single use, lasts 15 minutes unless you say otherwise (60 seconds to an hour), and is shown once. The control plane stores only its hash. It is never in the printed command, on a command line, in a URL, or on the web port; it is spent over TLS, after the agent has checked the cluster CA against a pin.
- **`secrets.json`** (`~/.config/spark-pulse/`, mode 0600) holds the OIDC client secret and the Hugging Face token. The API returns `hf_token` masked and never returns the others. A saved plan hides any variable with a credential-like name.
- **The database** holds sign-in sessions keyed by a hash of the cookie, and the provider's access token. It also holds the assistant's conversations and memory, as text. The SQLite file is mode 0600. Treat a backup as sensitive.
- **In HA**, the CA, the secrets and the SSH key sit in the database sealed under the [cluster key](ha-runbook.md#the-cluster-key). A dump alone opens none of them. Keep the key apart from the dump.
- **Settings the API may write** are an allowlist. `auth_enabled`, the OIDC settings, `allowed_hosts` and `auth_allow` are not on it; you change them in the file or the environment.
- **SSH passwords and keys** you type to install a node are used for that call and kept nowhere. The node keeps the control plane's public key. The host key you confirmed is recorded in the control plane's own `known_hosts`.

## Node certificates

Every agent holds a certificate from the cluster's CA and presents it on each connection.

| What | Lifetime | Notes |
|---|---|---|
| The CA | 10 years | Its key never leaves the control node (in HA, sealed in the database). |
| A node's certificate | 90 days | The agent renews it while it is connected. The node's private key never leaves the node. |
| The control plane's listener certificate | 1 year | Issued again at every start, for every name the machine can be reached by. |

The agent pins the CA before it sends a token. A removed or denied node's identity ends at once: its certificate no longer opens a session or renews. A node that was offline longer than its certificate lasted joins again with a new command.

Enrolment also records a hardware fingerprint, and a node whose hardware changed under an accepted identity is denied. Approval is not a security control when sign-in is off, because whoever can reach the API can both mint a token and admit the node. Turn sign-in on before you join nodes you do not control.

## The helper

The agent runs as the operator. What needs root goes to `spark-pulse-helper`, in three root services (`serve`, `actions`, `caches`). The complete list of what it can do is in [the helper reference](../reference/helper.md).

- It answers only the agent's own user id. Any other caller is closed without a reply.
- Its actions are a closed list, declared once. None takes a command line from the caller, and only one takes a path (the engine-cache repair, confined to the operator's cache directories).
- A **disruptive** repair (restarting Docker, changing group membership, writing a kernel setting) goes through the helper only while sign-in is on. With it off, anyone who can reach the API counts as the operator, so such a repair stays a decision for a person.
- The helper's updates are unsigned for now and allowed by `allow_unsigned_updates` in `/etc/spark-pulse/helper.toml`. [Releases](../reference/releases.md#updating-the-helper) has the trade-off.
- A node without the helper keeps working and gives up what the doctor names.

### Sudoers rules

The agent installer can write three drop-ins in `/etc/sudoers.d/`, each for the agent's user and with no shell:

| File | Allows |
|---|---|
| `spark-pulse-agent-nmcli` | the five `nmcli connection` commands the fabric setup runs (`modify`, `down`, `add`, `up`), each with every property named and every value (profile `spark-pulse-<interface>`, interface, address, MTU, uuid) held to one word by a sudoers regular expression. Written only where sudo is 1.9.10 or later; an older sudo, and sudo-rs, get no such rule |
| `spark-pulse-agent-memory` | `tee` on exactly `/proc/sys/vm/drop_caches` and `/proc/sys/vm/compact_memory` |
| `spark-pulse-agent-tuning` | one literal command per node clean-up the doctor can apply or undo |

They are the fallback when there is no helper. A node that holds the wider rules an earlier release wrote is reported by the doctor as out of date; its repair writes the drop-ins again. Where sudo cannot read the narrower nmcli rule (older than 1.9.10, or sudo-rs), the repair writes the other two and says so, and a wide nmcli rule left by an earlier release stays: it still works, the helper replaces the need for it, and once the helper runs you remove it by hand with `sudo rm /etc/sudoers.d/spark-pulse-agent-nmcli`. If the node's sudo cannot be asked its version, the doctor says it cannot tell and offers no repair for that rule. `--no-sudoers` on a join command, or leaving them out of `install --sudoers`, skips them. A Mac needs none.

## What the control plane never does

It sends a node typed operations, never a shell command. It does not store SSH passwords. It does not read a checkout of anything on a node. Everything on a node is reached through that node's agent, the control node included, over loopback.
