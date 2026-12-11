"""The ConnectX fabric's live state, and whether the nodes of a cluster agree.

Every read is unprivileged: the RDMA ports and their counters under
``/sys/class/infiniband`` and the netdev's ``mtu`` and ``operstate`` are
world-readable (measured on both Sparks, 2026-12-07). The node's own agent takes
them (``Diagnose``'s ``fabric``, ``fabric_counters``, ``fabric_peers`` and
``versions``) and answers typed readings; this reads them, pure, and none of it
logs in over SSH. A node whose agent finds no RDMA device (the workstation) is
not a fabric node and produces nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import AddressValueError, IPv4Address, IPv4Interface
from typing import Mapping

from spark_pulse.agent.doctor_checks.model import (
    NEEDS_DECISION,
    Check,
    CheckContext,
    Finding,
    FleetCheck,
    FleetFinding,
    Reads,
    reason_words,
)

#: ``fabric_plan.FABRIC_MTU``, restated because this package is pure and the
#: plan lives in ``tools``; ``tests/test_doctor_fabric.py`` holds the two equal.
EXPECTED_MTU = 9000

#: What a CX-7 port negotiates against a direct cable, in Gb/s.
EXPECTED_RATE_GBPS = 200.0

IB_ROOT = "/sys/class/infiniband"

#: The hard link errors: a cable, a transceiver or a port that is failing.
#: These alone are judged as a delta. They do not move on a busy fabric.
PORT_COUNTERS: tuple[str, ...] = (
    "link_downed",
    "symbol_error",
    "port_rcv_errors",
    "local_link_integrity_errors",
    "excessive_buffer_overrun_errors",
)

#: ``counters/`` entries that are reported but never judged: discards move
#: with congestion as much as with faults.
PORT_REPORTED_COUNTERS: tuple[str, ...] = ("port_xmit_discards",)

#: ``hw_counters/`` names present on every port of both Sparks (measured
#: 2026-12-07). A name outside the allowlists is never read: the directory
#: holds dozens that are statistics, not faults, and some differ between
#: drivers. All of these are reported, none judged: sequence errors, retries
#: and buffer overruns are what congestion and loss look like, and a fabric
#: that is only busy must not read as broken.
HW_ERROR_COUNTERS: tuple[str, ...] = (
    "out_of_buffer",
    "packet_seq_err",
    "local_ack_timeout_err",
    "implied_nak_seq_err",
    "rnr_nak_retry_err",
    "out_of_sequence",
    "req_transport_retries_exceeded",
    "req_rnr_retries_exceeded",
    "req_cqe_error",
    "resp_cqe_error",
    "rx_icrc_encapsulated",
)

#: Congestion signals: reported beside the verdict, never the cause of one.
HW_ECN_COUNTERS: tuple[str, ...] = (
    "np_ecn_marked_roce_packets",
    "np_cnp_sent",
    "rp_cnp_handled",
)

JUDGED_COUNTERS = tuple(f"counters/{n}" for n in PORT_COUNTERS)
REPORTED_COUNTERS = tuple(f"counters/{n}" for n in PORT_REPORTED_COUNTERS) + tuple(
    f"hw_counters/{n}" for n in HW_ERROR_COUNTERS + HW_ECN_COUNTERS
)

#: The most peer addresses one run of ``fabric-peer`` asks. The agent holds the
#: same bound; this is what the request carries.
MAX_PEERS = 4

#: Every counter the agent is asked to read, as ``counters/<name>`` or
#: ``hw_counters/<name>``: the control plane owns which are judged and which
#: are only reported, so it names them and the agent reads exactly these.
COUNTER_NAMES = JUDGED_COUNTERS + REPORTED_COUNTERS


# -- Reading ---------------------------------------------------------------


@dataclass(frozen=True)
class PortRow:
    device: str
    state: str  # "4: ACTIVE", or "" when unreadable
    rate: str
    netdev: str
    operstate: str
    mtu: int | None
    cidrs: tuple[str, ...]

    @property
    def active(self) -> bool:
        return "ACTIVE" in self.state.upper() and "INACTIVE" not in self.state.upper()

    @property
    def addresses(self) -> tuple[str, ...]:
        return tuple(c.partition("/")[0] for c in self.cidrs)


def ports_of(reads: Reads) -> list[PortRow]:
    """One row per RDMA device the agent found, from its typed ``fabric`` read."""
    rows: list[PortRow] = []
    for row in reads.rows_of("port"):
        values = row.values
        mtu = values.get("mtu")
        rows.append(
            PortRow(
                row.subject,
                str(values.get("state", "")),
                str(values.get("rate", "")),
                str(values.get("netdev", "")),
                str(values.get("operstate", "")),
                int(mtu) if isinstance(mtu, (int, float)) else None,
                tuple(values.get("cidrs", ())),
            )
        )
    return rows


_RATE = re.compile(r"^\s*([\d.]+)\s*Gb/sec", re.IGNORECASE)


def parse_rate_gbps(text: str) -> float | None:
    """``200 Gb/sec (2X NDR)`` -> 200.0."""
    match = _RATE.match(text or "")
    return float(match.group(1)) if match else None


def counters_of(reads: Reads) -> dict[str, float]:
    """``{"<device>/<port>/<dir>/<name>": value}``: the readings, as named."""
    return {
        name: float(value)
        for name, value in reads.values.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


def _by_netdev(rows) -> list[PortRow]:
    """One row per netdev: the twin RoCE devices of a port share a netdev, its
    MTU and its addresses, and a finding must name that once."""
    seen: set[str] = set()
    kept: list[PortRow] = []
    for row in rows:
        key = row.netdev or row.device
        if key not in seen:
            seen.add(key)
            kept.append(row)
    return kept


def _label(row: PortRow) -> str:
    return f"{row.device} ({row.netdev})" if row.netdev else row.device


def _same_net(a: str, b: str) -> bool:
    try:
        return IPv4Interface(f"{a}/24").network == IPv4Interface(f"{b}/24").network
    except ValueError:
        return False


# -- fabric-ports ----------------------------------------------------------


def evaluate_ports(reads: Reads, ctx: CheckContext) -> Finding | None:
    rows = ports_of(reads)
    if not rows:
        return None
    record = ctx.fabric
    named = set(record.infiniband_interfaces) if record else set()
    problems: list[str] = []
    told: set[tuple[str, str]] = set()
    up = 0
    for row in rows:
        key = row.netdev or row.device
        if row.active:
            up += 1
            rate = parse_rate_gbps(row.rate)
            if (
                rate is not None
                and rate < EXPECTED_RATE_GBPS
                and (key, "rate") not in told
            ):
                told.add((key, "rate"))
                problems.append(
                    f"{_label(row)} is up at {row.rate.split(' (')[0]}, "
                    f"expected {EXPECTED_RATE_GBPS:.0f} Gb/sec"
                )
        elif (
            row.device in named
            or row.operstate == "up"
            or (record and row.netdev and row.netdev == record.ethernet_interface)
            or (record and set(row.addresses) & set(record.addresses))
        ) and (
            key,
            "state",
        ) not in told:
            told.add((key, "state"))
            # An uncabled twin is normal (one QSFP port is two RoCE devices);
            # one the registry names, or whose netdev says it is up, is not.
            state = row.state.split(":")[-1].strip() or "unreadable"
            problems.append(
                f"{_label(row)} is not ACTIVE ({state}): check the cable in "
                f"that cage"
            )
    if not problems and up == 0 and record is not None:
        problems.append(
            "no RoCE port is ACTIVE, and a fabric is recorded for this node"
        )
    if problems:
        return Finding(
            "fabric-ports",
            "warn",
            "; ".join(problems),
            verdict=NEEDS_DECISION,
            remedy="reseat the cable or move it to the cage the plan names; "
            "a port that came up slow after a hot-plug returns to full rate "
            "when the link is cycled",
        )
    return Finding("fabric-ports", "ok", f"{up} of {len(rows)} RoCE ports active")


# -- fabric-mtu ------------------------------------------------------------


def evaluate_mtu(reads: Reads, ctx: CheckContext) -> Finding | None:
    if ctx.fabric is None or not ctx.fabric.configured:
        return None  # nothing has been applied, so there is nothing to expect
    rows = ports_of(reads)
    if not rows:
        return None
    mine = _by_netdev(r for r in rows if set(r.addresses) & set(ctx.fabric.addresses))
    if not mine:
        return None  # fabric-registry names the missing address
    bad = [r for r in mine if r.mtu is not None and r.mtu != EXPECTED_MTU]
    unread = [r for r in mine if r.mtu is None]
    if bad:
        return Finding(
            "fabric-mtu",
            "warn",
            "; ".join(
                f"{r.netdev or r.device} has MTU {r.mtu}, the fabric plan applied "
                f"{EXPECTED_MTU}"
                for r in bad
            ),
            verdict=NEEDS_DECISION,
            remedy="re-apply the fabric from the node page (it rewrites the "
            "connections and briefly drops the link, so it is disruptive); "
            "re-addressing is the operator's call",
        )
    if unread:
        return Finding(
            "fabric-mtu",
            "unknown",
            f"could not read the MTU of {', '.join(r.netdev or r.device for r in unread)}",
        )
    return Finding("fabric-mtu", "ok", f"MTU {EXPECTED_MTU} on every fabric port")


# -- fabric-registry -------------------------------------------------------


def evaluate_registry(reads: Reads, ctx: CheckContext) -> Finding | None:
    record = ctx.fabric
    if record is None or not (
        record.ethernet_interface or record.infiniband_interfaces or record.addresses
    ):
        return None
    rows = ports_of(reads)
    if not rows:
        return Finding(
            "fabric-registry",
            "warn",
            "the registry records a fabric, and this node reports no RoCE device",
            verdict=NEEDS_DECISION,
            remedy="the ConnectX card is not visible to the kernel; check the "
            "node itself, then re-apply the fabric",
        )
    devices = {r.device for r in rows}
    netdevs = {r.netdev for r in rows if r.netdev}
    held = {a for r in rows for a in r.addresses}
    problems = [
        f"RoCE device {d} is not on the node"
        for d in record.infiniband_interfaces
        if d not in devices
    ]
    if record.ethernet_interface and record.ethernet_interface not in netdevs:
        problems.append(
            f"netdev {record.ethernet_interface} is not on the node (renamed "
            f"by an update? it has {', '.join(sorted(netdevs)) or 'none'})"
        )
    problems += [
        f"address {a} is not held by any fabric port"
        for a in record.addresses
        if a not in held
    ]
    if problems:
        return Finding(
            "fabric-registry",
            "warn",
            "; ".join(problems),
            verdict=NEEDS_DECISION,
            remedy="re-apply the fabric so the registry is rewritten from what "
            "the node reports",
        )
    return Finding("fabric-registry", "ok", "the registry matches the node")


# -- fabric-errors ---------------------------------------------------------


def evaluate_errors(reads: Reads, ctx: CheckContext) -> Finding | None:
    now = counters_of(reads)
    if not now:
        return None
    judged = {k: v for k, v in now.items() if k.split("/", 2)[2] in JUDGED_COUNTERS}
    reported = {k: v for k, v in now.items() if k not in judged}
    congestion = {k: v for k, v in reported.items() if v}
    note = (
        "; congestion, ECN and CNP (reported, not judged): "
        + ", ".join(f"{k}={v:.0f}" for k, v in sorted(congestion.items()))
        if congestion
        else ""
    )

    def finding(status: str, detail: str, **extra: object) -> Finding:
        return Finding(
            "fabric-errors", status, detail + note, readings=dict(now), **extra  # type: ignore[arg-type]
        )

    before = ctx.previous
    if not before:
        nonzero = {k: v for k, v in judged.items() if v}
        if not nonzero:
            return finding(
                "ok",
                "no baseline yet; every error counter reads zero (a climb cannot be detected until the sweep stores readings, #271)",
            )
        # Lifetime totals say nothing about whether they are still climbing,
        # so this is neither a fault nor a clean bill.
        return finding(
            "unknown",
            "no baseline yet, so a climb cannot be detected until the sweep stores readings (#271); non-zero since boot: "
            + ", ".join(f"{k}={v:.0f}" for k, v in sorted(nonzero.items())),
        )
    rising: list[str] = []
    reset: list[str] = []
    for key, value in judged.items():
        if key not in before:
            continue
        delta = value - before[key]
        if delta < 0:
            reset.append(key)
        elif delta > 0:
            rising.append(f"{key} +{delta:.0f}")
    if rising:
        return finding(
            "warn",
            "error counters are climbing: " + ", ".join(sorted(rising)),
            verdict=NEEDS_DECISION,
            remedy="a rising symbol_error, link_downed or receive error is a "
            "cable or transceiver",
        )
    if reset:
        return finding(
            "unknown",
            "a counter went backwards (the driver or node was reset): "
            + ", ".join(sorted(reset)),
        )
    return finding("ok", "no error counter has moved since the last reading")


# -- fabric-peer -----------------------------------------------------------


def peers_of(ctx: CheckContext) -> tuple[str, ...]:
    if not ctx.fabric:
        return ()
    valid = []
    for address in ctx.fabric.peer_addresses:
        try:
            IPv4Address(address)
        except AddressValueError:
            continue  # a registry entry that is not an address is not pinged
        valid.append(address)
    return tuple(valid[:MAX_PEERS])


def evaluate_peer(reads: Reads, ctx: CheckContext) -> Finding | None:
    peers = peers_of(ctx)
    if not peers:
        return None
    rows = reads.rows_of("peer")
    # A ping the agent could not finish (it timed out) says why, in words.
    unanswered = {r.subject: reason_words(r.reason) for r in rows if r.status != "ok"}
    answered = {r.subject: r.values for r in rows if r.status == "ok"}

    def code(address: str) -> int:
        value = answered.get(address, {}).get("code")
        return int(value) if isinstance(value, (int, float)) else -1

    def message(address: str) -> str:
        if address in unanswered:
            return unanswered[address]
        return str(answered.get(address, {}).get("message") or "ping failed")

    # ``ping`` exits zero when any reply came back, and 1 when every one was
    # lost, so one dropped packet is not a finding. Any other exit is the tool
    # failing (no route, a local ``message too long``), which is not the peer's
    # fault and reads as unknown.
    lost = [a for a in peers if a in answered and code(a) == 1]
    failed = [a for a in peers if a not in answered or code(a) not in (0, 1)]
    if lost:
        return Finding(
            "fabric-peer",
            "warn",
            "; ".join(f"{a} answers none of three 9000-byte pings" for a in lost)
            + "".join(f"; {a}: {message(a)}" for a in failed),
            verdict=NEEDS_DECISION,
            remedy="a path that drops 8972-byte packets is a cable, an MTU "
            "mismatch on either end, or a peer that is down",
        )
    if failed:
        return Finding(
            "fabric-peer",
            "unknown",
            "; ".join(f"{a}: {message(a)}" for a in failed),
        )
    return Finding(
        "fabric-peer",
        "ok",
        f"{len(peers)} peer address(es) answer a 9000-byte ping",
    )


# -- versions and fleet-skew -----------------------------------------------

VERSION_FIELDS = ("kernel", "driver", "firmware", "runtime")


def parse_versions(reads: Reads) -> dict[str, str]:
    return {name: reads.text(name).strip() for name in VERSION_FIELDS}


def evaluate_versions(reads: Reads, ctx: CheckContext) -> Finding:
    found = parse_versions(reads)
    if not found["kernel"]:
        return Finding("versions", "unknown", "the node did not report its kernel")
    return Finding(
        "versions",
        "ok",
        ", ".join(f"{k} {v or 'unavailable'}" for k, v in found.items()),
    )


def evaluate_skew(
    readings: Mapping[str, Mapping[str, Reads]],
) -> list[FleetFinding]:
    parsed = {
        node: parse_versions(checks["versions"])
        for node, checks in readings.items()
        if "versions" in checks and checks["versions"].reachable
    }
    # A node that could not be read has nothing to differ from: it is dropped
    # before anything is counted or attached.
    versions = {n: v for n, v in parsed.items() if any(v.values())}
    if len(versions) < 2:
        return []
    rows: list[str] = []
    differing: list[str] = []
    for name in VERSION_FIELDS:
        values = {n: v[name] for n, v in versions.items() if v[name]}
        if len(set(values.values())) > 1:
            differing.append(name)
            rows.append(
                f"{name}: " + ", ".join(f"{n}={v}" for n, v in sorted(values.items()))
            )
    if not rows:
        return []
    return [
        FleetFinding(
            tuple(
                sorted(n for n in versions if any(versions[n][f] for f in differing))
            ),
            Finding(
                "fleet-skew",
                "warn",
                "the nodes of this cluster differ — " + "; ".join(rows),
                verdict=NEEDS_DECISION,
                remedy="bring the nodes to one kernel, driver and firmware "
                "before a multi-node run; a mixed pair is the shape of the "
                "kernel 7.0 / 6.17 outage",
            ),
        )
    ]


def has_fabric(ctx: CheckContext) -> bool:
    """Whether this node is a fabric node at all: the registry records one, or
    its agent reports a RoCE link. Asked before any command is sent, so a node
    with neither reports nothing even when it cannot be reached."""
    record = ctx.fabric
    if record is not None and (
        record.ethernet_interface or record.infiniband_interfaces or record.addresses
    ):
        return True
    return bool(getattr(ctx.facts, "roce_links", ()))


FABRIC_CHECKS: tuple[Check, ...] = (
    Check(
        "fabric-ports", "fabric", "light", "fabric", evaluate_ports, applies=has_fabric
    ),
    Check("fabric-mtu", "fabric", "light", "fabric", evaluate_mtu, applies=has_fabric),
    Check(
        "fabric-errors",
        "fabric",
        "light",
        "fabric_counters",
        evaluate_errors,
        applies=has_fabric,
    ),
    Check(
        "fabric-registry",
        "fabric",
        "light",
        "fabric",
        evaluate_registry,
        applies=has_fabric,
    ),
    Check(
        "fabric-peer",
        "fabric",
        "full",
        "fabric_peers",
        evaluate_peer,
        applies=lambda ctx: bool(ctx.fabric and ctx.fabric.peer_addresses),
    ),
    Check("versions", "host", "light", "versions", evaluate_versions),
)

FLEET_CHECKS: tuple[FleetCheck, ...] = (
    FleetCheck("fleet-skew", "host", evaluate_skew),
)
