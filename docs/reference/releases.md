---
title: Releases and provenance
description: How a release is built, what is attested, how to verify a binary by hand, and how the helper is updated.
---

Every release is built by `.github/workflows/release.yml`. The node agent
(`spark-pulse-agent-<target>`) and the privileged helper
(`spark-pulse-helper-<target>`) are built natively per architecture, and each
binary is attested with GitHub artifact attestations
([`actions/attest-build-provenance`](https://github.com/actions/attest-build-provenance))
right after it is built, so the attested bytes are the bytes that ship in the
wheel.

The order is fixed. A first job works out the next version with a
semantic-release dry run, because the checked-in `pyproject.toml` version is
stale by design; both binaries bake that version in. The agent matrix builds
`aarch64-unknown-linux-musl` and `x86_64-unknown-linux-musl`; the helper
matrix builds the BPF objects (`scripts/build-helper-ebpf.sh`, a pinned
nightly and `bpf-linker`) and then the glibc helper for
`aarch64-unknown-linux-gnu` and `x86_64-unknown-linux-gnu`. The `wheel` job
collects them into `spark_pulse/agent/bin/` and runs `scripts/release.sh`, which
builds the UI, writes the version and builds the wheel. That job has
`contents: read` and no OIDC token, so nothing in the build can tag or publish;
it hands the wheel to the release job as an artifact. The release job runs
semantic-release (no build command) and publishes that wheel to PyPI after
checking its version is the one being released.

Every action is pinned by commit SHA (the version is in a comment on the line),
semantic-release and its plugins are pinned to exact versions, the agent is built
with `--locked` in a Rust image pinned by digest, and the toolchain on the macOS
runner is pinned. `tests/test_workflow_pinning.py` checks the actions.

The Mac's agent (`aarch64-apple-darwin`) is built on a macOS runner and signed ad
hoc, which arm64 macOS needs to run a binary at all. That is enough for the join
command and the SSH install, which never mark a file as quarantined. With these
repository secrets it is signed with the owner's Developer ID under the hardened
runtime and notarized instead, which a browser download needs; a submission Apple
does not accept then fails the release, and so does setting only some of them:

The same job builds the Mac's helper (`scripts/build-helper.sh` with
`TARGET=aarch64-apple-darwin`), signed and notarized as the agent is, with the
identifier `com.sparkpulse.helper`. A failed build stops the release, and so does a
helper Apple did not notarize. A join with
`--helper`, `install-helper` or the node page installs it.

| Secret | What it is |
|---|---|
| `MACOS_CERTIFICATE_P12` | The Developer ID Application certificate and key, base64 |
| `MACOS_CERTIFICATE_PASSWORD` | The `.p12` file's password |
| `MACOS_SIGNING_IDENTITY` | `Developer ID Application: <name> (<team>)` |
| `MACOS_TEAM_ID` | The team the signature must carry |
| `MACOS_NOTARY_KEY` | An App Store Connect API key (`.p8`), as text |
| `MACOS_NOTARY_KEY_ID` | That key's id |
| `MACOS_NOTARY_ISSUER` | That key's issuer id |

`scripts/check-darwin-agent.sh` checks both kinds.

All three agent binaries and all three helpers are required: a build that fails
stops the release, and so does a missing binary, because the wheel would install
and then fail to enrol a node of that kind or leave it without its helper.

The wheel is checked before anything is tagged or published. A `verify` job takes
the wheel the `wheel` job built, the very file the release job uploads, and runs
`scripts/check-wheel.py --require-agents` (contents, a clean virtualenv, a boot
that answers `/health`, `/version` and `/`) and `scripts/check-upgrade.py` (the
previous release's data started on this wheel). The release job needs it, so a
wheel that fails leaves no tag, no GitHub release and nothing on PyPI. Every job
of the release and test workflows has a `timeout-minutes`.

## Verifying a binary by hand

Extract the binary from the wheel (a wheel is a zip file) or from an agent
bundle (a `.tar.gz`), then ask GitHub who built it:

```bash
pip download spark-pulse==<version> --no-deps -d wheel
unzip -j wheel/spark_pulse-<version>-*.whl 'spark_pulse/agent/bin/*' -d bin
gh attestation verify bin/spark-pulse-helper-aarch64-unknown-linux-gnu \
  --repo kharkevich-engineering-lab/spark-pulse
```

A binary that passes was built by this repository's release workflow from the
commit the attestation names.

## What the product trusts

The product never reads attestations. The helper, which runs as root, trusts
only the root keys compiled into it: an update must carry a certificate signed
by one of those roots and a bundle signature from the certificate's key
(`helper/src/trust.rs`, `scripts/helper-trust.py`). Attestations are for a person
checking a download; they are not part of that chain.

Every key in that chain is a pair, Ed25519 plus ML-DSA-65 (FIPS 204), and every
signature is the pair of signatures: **both must verify**, and a bundle signed
with only one half is refused. ML-DSA covers a future quantum computer forging
the roots that stay in shipped binaries for years; Ed25519 covers a defect in a
young ML-DSA implementation. Each half signs under a context naming its level
(`spark-pulse-helper/root-cert/v2` for the certificate, `.../bundle/v2` for the
bundle), so a signature cannot be lifted from one level to another. A root
key is 1984 bytes and a signature 3373, which is why a roots file line is 3968
hex digits.

## Updating the helper

The helper updates itself from a bundle pushed by the control plane after an
agent update. **Until release signing lands, updates are unsigned**: no trust
root is compiled in, so a helper installs what its agent stages, checked
against the digest in the bundle's metadata but not against a signature. That
is governed by one switch, `allow_unsigned_updates` in
`/etc/spark-pulse/helper.toml`, which is root-owned, is written `true` by every
install for now, and which a reinstall leaves at an explicit `false`. The
trade-off, in one line: the agent's sudo is narrow and passwordless only for
fixed paths, so unsigned updates do add reach (whoever controls the agent
process or the operator's account can install a root binary, which a
password-less agent could not do before), and the `.meta` digest only guards
against corruption, not tampering, since the agent writes both; signing closes
it. To turn it off, set `allow_unsigned_updates = false` in
`/etc/spark-pulse/helper.toml` and restart the helper units
(`sudo systemctl restart spark-pulse-helper.service spark-pulse-actions.service spark-pulse-caches.service`);
updates then read `unavailable: unsigned release; allow_unsigned_updates is off
on the node` and the helper has to be reinstalled by hand. A helper built with
trust roots ignores the switch and accepts only a signed bundle. Each unit
reports how it would update as `update_mode` (`signed`, `unsigned` or
`unavailable`), shown by `GET /api/nodes/{id}/helper` and by the doctor, which
reads `ok` with "updates unsigned (allowed by helper.toml)" rather than a
warning. A node reports one of `current`, `pending` or
`unavailable: <reason>` as `helper_update` on `/api/nodes`. It is `current` only
when every helper unit (`spark-pulse-helper`, `-actions`, `-caches`) runs the shipped build; while one is behind it reads `pending` and `helper_units_behind` names it. An update restarts every service but the one running it, then that one last, never a socket. If a release changes the helper
protocol, the old helper cannot be updated in place: the node reads
`unavailable: needs a reinstall (protocol N→M)` and stays that way until it
is reinstalled: the SSH onboarding again with `force_helper` on a peer, or
`spark-pulse install-helper --force` on the control node.

The two trust roots are 1-of-N: a certificate signed by either one is
accepted. There are two for rotation and recovery (lose one, keep releasing),
not as a two-person rule; whoever holds either key can issue a release key. The
serial floor is kept in `/etc/spark-pulse/helper-min-serial`, and the helper
refuses to update at all unless that directory is root-owned and writable by
nobody else.

An agent updated by one too old to stage the helper stages its own bundle's
helper when it starts, so the first update after an upgrade needs no second
push.

The control node is never sent a bundle. Its agent restarts with the package and
stages the helper the package ships, and the sweep then updates it as it does a
peer's. `POST /api/nodes/{id}/update`
answers at once and runs the helper pass for a peer in the background,
whatever `agent_auto_update` says: it waits (bounded) for the agent to come
back on the pushed bundle and for its stage to be checked, then updates the
helper; `helper_update` on `/api/nodes` shows where it got to. A refusal that
the same release will always get (a lower version, a revoked serial, a wrong
target or root, a bad signature) is final for
that release, as a protocol mismatch is; a helper that verifies signatures is
never sent an unsigned release (`unavailable: unsigned release`), and a helper
with no root and the switch off reads the same with the switch named. An untrusted state directory is fixable
on the node, so it is retried at most once an hour. The release script verifies every signed helper in
the wheel against `helper/trust/roots.pub` before building it, and a signed
helper with no recorded version fails the build.
