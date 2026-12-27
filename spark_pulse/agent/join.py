"""Joining a node without SSH (#282, #311).

A join token is a credential. It is stored only as a SHA-256 hash (the ledger's
rule for every token), it is single use and short lived, it is shown once, in
the response that minted it, and nothing here logs it. What the operator copies
is one string, ``sp-join-v1.<ca_pin>.<secret>``: the pin of the cluster's CA
travels *inside* the token, so a token cannot be separated from the check that
the control plane answering is the one that minted it, and there is no flag to
skip that check.

The token is presented only on the enrolment listener, over TLS, after the
agent has verified the CA against the pin. It never touches the web port: the
web port serves the installer script and the agent bundle, both public and
both trusted only by a SHA-256 the operator's own command carries.
"""

from __future__ import annotations

import functools
import hashlib
import ipaddress
import logging
import re
import shlex
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from spark_pulse.agent import bundle as agent_bundle
from spark_pulse.agent.enrollment import EnrollmentLedger, LedgerEntry

logger = logging.getLogger(__name__)

__all__ = [
    "JOIN_PREFIX",
    "bundle_hashes",
    "bundle_for",
    "forget_registered",
    "format_token",
    "parse_token",
    "peer_address",
    "register_joined",
    "binary_info",
    "binary_hashes",
    "summary_of",
    "awaiting_payload",
]

#: The token's version tag. A control plane that does not know a newer tag
#: reads the token as an opaque legacy one and refuses it as "not recognised".
JOIN_PREFIX = "sp-join-v1"

#: The environment variable the command passes the token through: an argument
#: is visible in ``ps`` to every user on the node, the environment is not.
TOKEN_ENV = "SPARK_PULSE_JOIN_TOKEN"


def format_token(ca_pin: str, secret: str) -> str:
    return f"{JOIN_PREFIX}.{ca_pin}.{secret}"


def parse_token(token: str) -> tuple[str, str] | None:
    """``(ca_pin, secret)`` for a join token, ``None`` for anything else.

    A legacy token (the SSH installer's) has no prefix and is not a join token.
    Pure: nothing about a token is checked here beyond its shape.
    """
    parts = token.strip().split(".")
    if len(parts) != 3 or parts[0] != JOIN_PREFIX or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def peer_address(peer: str) -> str:
    """The IP address in a gRPC peer string (``ipv4:1.2.3.4:5678``), or ``""``.

    Empty is reported as empty: a registry row is never made with a guess.
    """
    kind, _, rest = (peer or "").partition(":")
    if kind == "ipv4":
        return rest.rpartition(":")[0]
    if kind == "ipv6":
        # gRPC percent-encodes the peer string (``ipv6:%5Bfe80::1%5D:4242``).
        host = unquote(rest).rpartition(":")[0].strip("[]")
        try:
            mapped = ipaddress.ip_address(host).ipv4_mapped
        except ValueError:
            return host
        # A dual-stack listener reports an IPv4 peer as ``::ffff:a.b.c.d``; the
        # registry holds it dotted, as every other path writes it.
        return str(mapped) if mapped is not None else host
    return ""


def summary_of(facts: Any) -> dict[str, Any]:
    """What the operator deciding on a node is shown, from the facts it sent."""
    return {
        "hostname": str(getattr(facts, "hostname", "") or ""),
        "platform": str(getattr(facts, "platform", "") or ""),
        "kernel": str(getattr(facts, "kernel", "") or ""),
        "cpu_count": int(getattr(facts, "cpu_count", 0) or 0),
        "memory_bytes": int(getattr(facts, "memory_bytes", 0) or 0),
        "agent_version": str(getattr(facts, "agent_version", "") or ""),
    }


def short_fingerprint(entry: LedgerEntry) -> str:
    """The first twelve characters of the print the ledger compares, or ``""``."""
    full = (
        entry.fingerprint_v2 or entry.stable_fingerprint or entry.hardware_fingerprint
    )
    return full[:12]


def awaiting_payload(entry: LedgerEntry) -> dict[str, Any]:
    """The ``awaiting`` block of a node listing: what an operator decides on."""
    return {
        "fingerprint": short_fingerprint(entry),
        "facts": dict(entry.summary),
        "enrolled_at": entry.enrolled_at,
    }


class Registration:
    """What :func:`register_joined` did, held by the enrolment in flight.

    Truthy when this call made the row. ``adopted`` is the snapshot of the row
    it took over, which a rollback puts back; it lives only as long as the
    enrolment does and is dropped when the join becomes final.
    """

    __slots__ = ("created", "adopted")

    def __init__(self, created: bool, adopted: Any = None):
        self.created = created
        self.adopted = adopted

    def __bool__(self) -> bool:
        return self.created


def register_joined(
    ledger: EnrollmentLedger, node_id: str, address: str
) -> Registration:
    """Create the registry row for a node that just redeemed a join token.

    With the address its enrolment connection came from. A row that cannot be
    made (the address is another node's) raises :class:`ValueError`, which the
    caller turns into a refused enrolment. Returns ``True``: this call made
    the row, which is what :func:`forget_registered` is handed to take it back.

    A row already at the address is *taken over* when no live identity stands
    behind it: it was registered by hand (no ledger entry) or its identity was
    denied (the machine is back after a reimage). It is kept as a snapshot,
    its settings are carried onto the new row, and it is restored on any
    failure after it was removed, a later :func:`forget_registered` included.
    """
    from spark_pulse import tools
    from spark_pulse.tools import is_simulation

    entry = ledger.get(node_id)
    awaiting = entry is not None and entry.state == "awaiting_approval"
    if is_simulation() and _is_loopback(address):
        address = _simulated_address()
    taken = _row_to_take_over(ledger, address)
    if taken is not None:
        tools.node_registry.remove_node(taken.id)
    try:
        tools.node_registry.register_joined(
            node_id=node_id,
            name=entry.name if entry is not None else "",
            address=address,
            state="awaiting_approval" if awaiting else "unknown",
        )
        if taken is not None:
            carried = {
                key: getattr(taken, key)
                for key in _CARRIED
                if getattr(taken, key) != getattr(type(taken)(id=""), key)
            }
            if carried:
                tools.node_registry.update_node(node_id, **carried)
    except Exception:
        if taken is not None:
            forget_registered(node_id, Registration(True, taken))
        raise
    return Registration(True, taken)


#: What a joining machine keeps of the row it replaces: everything but its id
#: (a new identity), its name (the token's) and its state (awaiting).
_CARRIED = (
    "ssh_user",
    "ssh_key_path",
    "ethernet_interface",
    "infiniband_interfaces",
    "fabric_addresses",
    "fabric_mode",
    "schedulable",
    "machine_id",
)


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return address == "localhost"


def _simulated_address() -> str:
    """A distinct loopback address per simulated join, so the registry's
    one-address-one-node rule holds in simulation exactly as in production."""
    from spark_pulse import tools

    # registry-all: every row's address, whatever its state.
    used = {n.address for n in tools.node_registry.list_nodes()}
    for index in range(2, 255):
        candidate = f"127.0.0.{index}"
        if candidate not in used:
            return candidate
    return "127.0.0.1"


def _lapsed(entry: LedgerEntry) -> bool:
    """An accepted identity whose issued certificate has expired, by the
    expiry the ledger recorded at issue: it cannot connect any more, and
    taking its row over still needs an operator-minted token."""
    return (
        entry.state == "accepted"
        and entry.cert_not_after > 0
        and entry.cert_not_after < time.time()
    )


def _row_to_take_over(ledger: EnrollmentLedger, address: str):
    """The row already holding ``address`` when it may be taken over: not the
    control plane's, and no live identity behind it (none at all, or a denied
    one). An awaiting, pending or accepted identity is another machine's and
    the join is refused (the registry says so)."""
    from spark_pulse import tools

    # registry-all: looking for whoever holds this address, whatever its state.
    for row in tools.node_registry.list_nodes():
        if getattr(row, "address", "") != address:
            continue
        if getattr(row, "is_control_plane", False):
            return None
        held = ledger.get(row.id)
        if held is not None and held.state != "denied" and not _lapsed(held):
            return None
        return row
    return None


def forget_registered(node_id: str, created: "bool | Registration") -> None:
    """Take back the registry row *this enrolment created*, whatever its state.

    ``created`` is what :func:`register_joined` returned: a pre-approved join's
    row is not awaiting, and an SSH token's enrolment made none, so the state
    says nothing about whose row it is. A row the join took over is put back
    as it was. Best effort.
    """
    from spark_pulse import tools

    if not created:
        return
    try:
        tools.node_registry.remove_node(node_id)
    except Exception:  # noqa: BLE001 — a rollback never raises
        logger.exception("could not take back the registry row of %s", node_id)
    taken = getattr(created, "adopted", None)
    if taken is not None:
        try:
            tools.node_registry.restore_node(taken)
        except Exception:  # noqa: BLE001 — a rollback never raises
            logger.exception("could not put back the registry row of %s", taken.id)


# ── What the web port serves ─────────────────────────────────────────────────


@functools.lru_cache(maxsize=8)
def _binary_digest(path: str, stamp: tuple) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def binary_info(target: str) -> tuple[Path, str]:
    """``(path, sha256)`` of the agent binary for ``target``, as the join command
    fetches it. Hashed once per file on disk (keyed on its size and mtime, as the
    bundle is), so a replaced binary is a new digest.

    Raises :class:`~spark_pulse.agent.bundle.MissingAgentBinary`.
    """
    path = agent_bundle.agent_binary(target)
    return path, _binary_digest(str(path), _stat_of(path))


def binary_hashes() -> dict[str, str]:
    """``{target: sha256 of the agent binary}`` for every packaged target: what
    the join command checks the binary against before it runs it."""
    return {target: binary_info(target)[1] for target in bundle_targets()}


def bundle_targets() -> list[str]:
    """Every target this control plane has an agent binary for."""
    found = []
    for target in agent_bundle.ALL_TARGETS:
        try:
            agent_bundle.agent_binary(target)
        except agent_bundle.MissingAgentBinary:
            continue
        found.append(target)
    return found


@functools.lru_cache(maxsize=8)
def _bundle(target: str, stamp: tuple) -> agent_bundle.AgentBundle:
    return agent_bundle.build_bundle(target=target)


def _stat_of(path: Path | None) -> tuple[int, int]:
    if path is None or not path.is_file():
        return (0, 0)
    info = path.stat()
    return (info.st_size, info.st_mtime_ns)


def _bundle_stamp(target: str) -> tuple:
    """Everything the bundle is built from: the agent binary, the helper and
    its signatures, the version and the text of every template it carries."""
    from spark_pulse.version import __version__
    from spark_pulse.agent.bootstrap import render_helper_templates

    helper = agent_bundle.helper_binary(target)
    templates = hashlib.sha256()
    table = render_helper_templates()
    for name in sorted(table):
        templates.update(name.encode())
        templates.update(table[name].encode())
    return (
        _stat_of(agent_bundle.agent_binary(target)),
        _stat_of(helper),
        _stat_of(Path(f"{helper}.sig") if helper else None),
        _stat_of(Path(f"{helper}.cert") if helper else None),
        __version__,
        templates.hexdigest(),
    )


def bundle_for(target: str) -> agent_bundle.AgentBundle:
    """The bundle for ``target``, built once per binary on disk.

    Keyed on what it is built from (:func:`_bundle_stamp`: the agent and the
    helper with their signatures, the version and the templates' text), so a
    replaced file or an edited template is a new bundle.
    Raises :class:`~spark_pulse.agent.bundle.MissingAgentBinary`.
    """
    return _bundle(target, _bundle_stamp(target))


def bundle_hashes() -> dict[str, str]:
    """``{target: sha256 of the bundle}`` for every packaged target."""
    return {target: bundle_for(target).digest for target in bundle_targets()}


# ── The command ──────────────────────────────────────────────────────────────


def host_port(host: str, port: int | str) -> str:
    """``host:port``, an IPv6 literal bracketed."""
    return (
        f"[{host}]:{port}"
        if ":" in host and not host.startswith("[")
        else f"{host}:{port}"
    )


def join_command(
    *,
    web_url: str,
    control: str,
    enroll_targets: str,
    ca_pin: str,
    bundles: dict[str, str],
    binaries: dict[str, str],
    sudoers: bool = False,
    helper: bool = False,
    boot: bool = False,
) -> str:
    """The one line an operator pastes on the new node.

    It is the bootstrap and nothing more: pick the agent binary for this
    machine's architecture, fetch it, check it against the SHA-256 the command
    carries and run ``spark-pulse-agent install --join``. **The command carries no
    token**: an argument is readable by every user through ``ps`` and
    ``/proc``, and a command wrapped in ``sh -c`` is one. The agent is run with
    ``--token-stdin`` and prompts for it, so the operator pastes the token (shown
    beside the command) at the prompt, with no echo. The binary and the bundle it
    then fetches are pinned by hashes written into the command itself, so nothing
    the node downloads over plain HTTP is trusted by anything else.

    ``boot`` asks a Mac to start the agent at boot, with nobody logged in. The
    agent refuses the flag on Linux, so the command carries it only where the
    shell says it is on a Mac (``uname -s``), the same question that picks the
    binary.
    """
    base = web_url.rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"not a usable control plane URL: {web_url!r}")
    if not re.fullmatch(r"[A-Za-z0-9._:/\[\]-]+", base):
        raise ValueError(f"not a usable control plane URL: {web_url!r}")
    arms = " ".join(
        f"{'|'.join(_PLATFORMS_OF[target])}) T={target} H={binaries[target]};;"
        for target in sorted(binaries)
        if target in _PLATFORMS_OF
    )
    pick = (
        f'case "$(uname -s)/$(uname -m)" in {arms} '
        '*) echo "no agent is shipped for $(uname -s)/$(uname -m)" >&2; false;; esac'
    )
    hashes = ",".join(
        f"{target}={digest}" for target, digest in sorted(bundles.items())
    )
    parts = [
        pick,
        _WORKDIR,
        *(
            ['if [ "$(uname -s)" = Darwin ]; then F=--boot; else F=; fi']
            if boot
            else []
        ),
        f'curl -fsSL --retry 5 --retry-delay 2 "{base}/agent/bin?platform=$T"'
        " -o spark-pulse-agent",
        # An older macOS has no ``sha256sum``; every macOS has ``shasum``.
        'if command -v sha256sum >/dev/null; then S=sha256sum; else S="shasum -a 256"; fi',
        'echo "$H  spark-pulse-agent" | $S -c -',
        "chmod +x spark-pulse-agent",
        (
            "./spark-pulse-agent install"
            f" --join {shlex.quote(base)}"
            f" --control {shlex.quote(control)}"
            f" --enroll-target {shlex.quote(enroll_targets)}"
            f" --pin {shlex.quote(ca_pin)}"
            + (f" --bundle-sha256 {shlex.quote(hashes)}" if hashes else "")
            + (" --sudoers nmcli,memory,tuning" if sudoers else "")
            + (" --helper" if helper else "")
            + (" $F" if boot else "")
            + " --token-stdin"
        ),
    ]
    # One ``sh -c``: pasted into fish or csh, the operator's shell only has to
    # run ``sh`` and quote one word; everything inside is POSIX.
    return f"sh -c {shlex.quote(' && '.join(parts))}"


#: Where the command works: a fresh ``mktemp -d`` that is removed on any exit
#: (``trap``), the first of the temporary directory, ``$XDG_RUNTIME_DIR`` and
#: ``~/.cache`` that will actually *run* a file (a ``noexec`` mount will not).
_WORKDIR = (
    'for B in "${TMPDIR:-/tmp}" "${XDG_RUNTIME_DIR:-/nonexistent}" "$HOME/.cache"; do '
    'D=$(mktemp -d "$B/spark-pulse-join.XXXXXX" 2>/dev/null) || continue; '
    'printf \'#!/bin/sh\\n\' > "$D/t" && chmod +x "$D/t" && "$D/t" && break; '
    'rm -rf "$D"; D=; done '
    '&& test -n "$D" '
    "&& trap 'rm -rf \"$D\"' EXIT && trap 'exit 1' INT TERM HUP "
    '&& cd "$D"'
)

#: What ``uname -s``/``uname -m`` say on each target. The system is asked too:
#: an Apple Silicon Mac says ``arm64``, as some Linux machines do. There is no
#: agent for an Intel Mac, so the command refuses there.
_PLATFORMS_OF = {
    "aarch64-unknown-linux-musl": ("Linux/aarch64", "Linux/arm64"),
    "x86_64-unknown-linux-musl": ("Linux/x86_64", "Linux/amd64"),
    "aarch64-apple-darwin": ("Darwin/arm64",),
}
