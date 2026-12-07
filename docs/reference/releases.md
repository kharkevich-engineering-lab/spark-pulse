# Releases and provenance

Every release is built by `.github/workflows/release.yml`. The node agent
(`spark-pulse-agent-<target>`) and the privileged helper
(`spark-pulse-helper-<target>`) are built natively per architecture, and each
binary is attested with GitHub artifact attestations
([`actions/attest-build-provenance`](https://github.com/actions/attest-build-provenance))
right after it is built, so the attested bytes are the bytes that ship in the
wheel.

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

The helper updates itself from a signed bundle, pushed by the control plane
after an agent update. A node reports one of `current`, `pending` or
`unavailable: <reason>` as `helper_update` on `/api/nodes`. It is `current` only
when both helper units run the shipped build. If a release changes the helper
protocol, the old helper cannot be updated in place: the node reads
`unavailable: needs a reinstall (protocol N→M)` and stays that way until
`spark-pulse install-helper --force` is run on it (root, over SSH or sudo).

The two trust roots are 1-of-N: a certificate signed by either one is
accepted. There are two for rotation and recovery (lose one, keep releasing),
not as a two-person rule; whoever holds either key can issue a release key. The
serial floor is kept in `/etc/spark-pulse/helper-min-serial`, and the helper
refuses to update at all unless that directory is root-owned and writable by
nobody else.

An agent updated by one too old to stage the helper stages its own bundle's
helper when it starts, so the first update after an upgrade needs no second
push.

The control node's helper is never updated this way: it moves with the package,
and `spark-pulse install-helper` is the route. `POST /api/nodes/{id}/update`
answers at once and runs the helper pass for a peer in the background,
whatever `agent_auto_update` says: it waits (bounded) for the agent to come
back on the pushed bundle and for its stage to be checked, then updates the
helper; `helper_update` on `/api/nodes` shows where it got to. A refusal that
the same release will always get (a lower version, a revoked serial, a wrong
target or root, a bad signature) is final for
that release, as a protocol mismatch is; a helper with no trust root compiled in
reads `unavailable: unsigned release`. An untrusted state directory is fixable
on the node, so it is retried at most once an hour. The release script verifies every signed helper in
the wheel against `helper/trust/roots.pub` before building it, and a signed
helper with no recorded version fails the build.
