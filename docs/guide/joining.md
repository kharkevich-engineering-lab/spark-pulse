# Joining a node

There are two ways in. Both end the same way: the agent holds a mutually authenticated stream to the control plane and nothing uses SSH again. [Nodes and the cluster](nodes.md) has the detail of each; this page says what you need.

| | From the browser | The join command |
|---|---|---|
| Who acts | The control plane logs in to the node over SSH, once | You run one command on the node |
| You need | An SSH login to the node: a password, a key, or the control plane's own key | A shell on the node, with `curl` and `sha256sum` (or `shasum`, on a Mac) |
| The control plane must reach | The node's SSH port | Nothing on the node |
| The node must reach | The control plane's session port (8110) | Its web port, 8110 and the enrolment port 8111 |
| Admission | Admitted as it installs | Waits for you to admit it, unless the token is `preapproved` |

Pick the browser when you can already SSH to the node. Pick the join command when the control plane cannot reach the node (NAT, another network), when somebody else owns the node, or on an HA control plane, where the load balancer answers the node's calls.

An Apple silicon Mac joins either way. Its agent runs as your own launchd job and needs no sudo password; for the browser, turn on **Remote Login** in the Mac's Sharing settings first.

The agent starts when you log in. For a Mac that serves with nobody logged in, add `--boot` to the join command, or use the doctor's **Starts at boot** repair; either needs `sudo` once. With FileVault on, a Mac still waits for your password after a reboot before anything can start.

## From the browser

On **Nodes**, add the address, then **Install agent**. Enter the SSH user and a password, a key, or choose the control plane's key. Check the host key fingerprint the dialog shows against `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the node. A sudo password is optional. The report lists every step.

## With the join command

On the control plane, **Join a node** on Nodes, or:

```bash
spark-pulse node join-token --name spark-b [--ttl 900] [--preapproved] [--sudoers | --no-sudoers] [--helper] [--url http://control:8100]
```

It prints the command, with the token on its own line beside it. Run the command on the node as the user the agent should run as, and paste the token at the `Join token:` prompt. The token is single use, shown once, and valid for `--ttl` seconds (60 to 3600, default 900).

The node then appears under **Awaiting approval**, with its address and hardware fingerprint. **Admit** lets it connect; **Deny** removes it. A token minted with `--preapproved` skips that step: keep it short-lived. Minting a token and admitting a node are not MCP tools, so a client cannot approve its own join.

`--helper` (**Install the helper** in the dialog) also installs the [privileged helper](nodes.md#the-privileged-helper); `--sudoers` (the default; **Allow node tuning** in the dialog) installs the doctor's sudo rules. Both need `sudo` on the node. Sudo asks for its password on the terminal. Where no terminal is attached, add `--sudo-password-stdin` to the `spark-pulse-agent install` line and pipe the password in; the token then comes from `--token-file` or `SPARK_PULSE_JOIN_TOKEN`, because stdin carries the password.

On a node that has the package, `spark-pulse install --role agent --join …` runs the same install. See [the CLI](../reference/cli.md#install-roles).

A node you do not want runs placed on can be set not [schedulable](nodes.md#schedulable). A node that joined has no SSH login, so its models arrive by the agents' own copy ([replication](models.md#replicating-to-other-nodes)) and the doctor repairs it through its helper or hands you the lines to run.
