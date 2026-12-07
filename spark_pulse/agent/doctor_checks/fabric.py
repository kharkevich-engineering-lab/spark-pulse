"""The ConnectX fabric's live state, and whether the nodes of a cluster agree.

Every read is unprivileged: the RDMA ports and their counters under
``/sys/class/infiniband`` and the netdev's ``mtu`` and ``operstate`` are
world-readable (measured on both Sparks, 2026-12-07). Each check asks its node
one batched probe through the node's own agent and reads the answer here, pure;
none of them logs in over SSH. A node whose probe finds no RDMA device (the
workstation) is not a fabric node and produces nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import AddressValueError, IPv4Address, IPv4Interface
from typing import Mapping, Sequence

from spark_pulse.agent.doctor_checks.model import (
    NEEDS_DECISION,
    Check,
    CheckContext,
    Finding,
    FleetCheck,
    FleetFinding,
    Outcome,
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

#: One line per RDMA device: ``device|state|rate|netdev|operstate|mtu|cidrs``.
#: ``cidrs`` is every IPv4 address the netdev holds, comma-joined (a
#: link-local one may come first). Fields the node cannot read are empty.
PORTS_COMMAND = (
    f'for d in {IB_ROOT}/*; do [ -e "$d" ] || continue; '
    'n=$(ls "$d/device/net" 2>/dev/null | head -n 1); '
    'printf \'%s|%s|%s|%s|%s|%s|%s\\n\' "$(basename "$d")" '
    '"$(cat "$d/ports/1/state" 2>/dev/null)" '
    '"$(cat "$d/ports/1/rate" 2>/dev/null)" "$n" '
    '"$(cat "/sys/class/net/$n/operstate" 2>/dev/null)" '
    '"$(cat "/sys/class/net/$n/mtu" 2>/dev/null)" '
    '"$(ip -o -f inet addr show dev "$n" 2>/dev/null '
    '| awk \'{printf "%s%s", s, $4; s=","}\')"; done'
)

#: One ``<path>=<value>`` line per allowlisted counter of every device and
#: port, from both directories. The names come from the lists above.
COUNTERS_COMMAND = (
    f"for p in {IB_ROOT}/*/ports/*; do for f in "
    + " ".join(JUDGED_COUNTERS + REPORTED_COUNTERS)
    + '; do v=$(cat "$p/$f" 2>/dev/null) && echo "$p/$f=$v"; done; done; true'
)

#: The ConnectX firmware, through ``ethtool -i`` of the first RDMA netdev.
FIRMWARE_COMMAND = (
    f'for d in {IB_ROOT}/*/device/net/*; do [ -e "$d" ] || continue; '
    'ethtool -i "$(basename "$d")" 2>/dev/null '
    "| sed -n 's/^firmware-version: //p'; break; done"
)

KERNEL_COMMAND = "uname -r"
DRIVER_COMMAND = "nvidia-smi --query-gpu=driver_version --format=csv,noheader"
RUNTIME_COMMAND = "docker version --format '{{.Server.Version}}'"


#: The most peer addresses one run of ``fabric-peer`` asks.
MAX_PEERS = 4


_PING = "ping -c 3 -W 2 -w 6 -M do -s 8972 {}"


def peer_ping_command(address: str) -> str:
    """Three MTU-clean pings: 8972 payload bytes plus headers is a 9000 frame,
    and ``-M do`` forbids fragmenting it, so a path that cannot carry it fails.
    ``ping`` exits zero when any reply came back, and 1 when every one was
    lost, so one dropped packet is not a finding. Any other exit is the tool
    failing (no route, a local ``message too long``), which is not the peer's
    fault and reads as unknown. ``-w 6`` is the whole command's deadline, and
    at most :data:`MAX_PEERS` addresses are asked, so the check costs at most
    ``MAX_PEERS * 6`` seconds however many peers the registry lists."""
    IPv4Address(address)  # raises ValueError: nothing else reaches a shell line
    return _PING.format(address)


# -- Parsing ---------------------------------------------------------------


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


def parse_ports(text: str) -> list[PortRow]:
    rows: list[PortRow] = []
    for line in text.splitlines():
        fields = line.rstrip("\n").split("|")
        if len(fields) != 7 or not fields[0].strip():
            continue
        dev, state, rate, netdev, oper, mtu, cidr = (f.strip() for f in fields)
        cidrs = tuple(c.strip() for c in cidr.split(",") if c.strip())
        rows.append(
            PortRow(
                dev,
                state,
                rate,
                netdev,
                oper,
                int(mtu) if mtu.isdigit() else None,
                cidrs,
            )
        )
    return rows


_RATE = re.compile(r"^\s*([\d.]+)\s*Gb/sec", re.IGNORECASE)


def parse_rate_gbps(text: str) -> float | None:
    """``200 Gb/sec (2X NDR)`` -> 200.0."""
    match = _RATE.match(text or "")
    return float(match.group(1)) if match else None


_COUNTER = re.compile(
    r"^" + re.escape(IB_ROOT) + r"/([^/]+)/ports/(\d+)/((?:hw_)?counters/\w+)=(\d+)\s*$"
)


def parse_counters(text: str) -> dict[str, float]:
    """``{"<device>/<port>/<dir>/<name>": value}``, allowlisted names only."""
    allowed = set(JUDGED_COUNTERS) | set(REPORTED_COUNTERS)
    found: dict[str, float] = {}
    for line in text.splitlines():
        match = _COUNTER.match(line)
        if match and match.group(3) in allowed:
            dev, port, leaf, value = match.groups()
            found[f"{dev}/{port}/{leaf}"] = float(value)
    return found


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


def evaluate_ports(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding | None:
    out = outputs[0]
    if not out.ok:
        return Finding("fabric-ports", "unknown", out.message or "the probe failed")
    rows = parse_ports(out.stdout)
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


def evaluate_mtu(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding | None:
    if ctx.fabric is None or not ctx.fabric.configured:
        return None  # nothing has been applied, so there is nothing to expect
    out = outputs[0]
    if not out.ok:
        return Finding("fabric-mtu", "unknown", out.message or "the probe failed")
    rows = parse_ports(out.stdout)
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


def evaluate_registry(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding | None:
    record = ctx.fabric
    if record is None or not (
        record.ethernet_interface or record.infiniband_interfaces or record.addresses
    ):
        return None
    out = outputs[0]
    if not out.ok:
        return Finding("fabric-registry", "unknown", out.message or "the probe failed")
    rows = parse_ports(out.stdout)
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


def evaluate_errors(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding | None:
    out = outputs[0]
    if not out.ok:
        return Finding("fabric-errors", "unknown", out.message or "the probe failed")
    now = parse_counters(out.stdout)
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


def _peers_of(ctx: CheckContext) -> tuple[str, ...]:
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


def _peer_commands(ctx: CheckContext) -> tuple[str, ...]:
    return tuple(peer_ping_command(a) for a in _peers_of(ctx))


def evaluate_peer(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding | None:
    peers = _peers_of(ctx)
    if not peers:
        return None
    lost = [(a, o) for a, o in zip(peers, outputs) if o.returncode == 1]
    failed = [(a, o) for a, o in zip(peers, outputs) if o.returncode not in (0, 1)]
    if lost:
        return Finding(
            "fabric-peer",
            "warn",
            "; ".join(f"{a} answers none of three 9000-byte pings" for a, _ in lost)
            + "".join(f"; {a}: {o.message or 'ping failed'}" for a, o in failed),
            verdict=NEEDS_DECISION,
            remedy="a path that drops 8972-byte packets is a cable, an MTU "
            "mismatch on either end, or a peer that is down",
        )
    if failed:
        return Finding(
            "fabric-peer",
            "unknown",
            "; ".join(f"{a}: {o.message or 'ping failed'}" for a, o in failed),
        )
    return Finding(
        "fabric-peer",
        "ok",
        f"{len(peers)} peer address(es) answer a 9000-byte ping",
    )


# -- versions and fleet-skew -----------------------------------------------

VERSION_FIELDS = ("kernel", "driver", "firmware", "runtime")


def parse_versions(outputs: Sequence[Outcome]) -> dict[str, str]:
    def first(o: Outcome) -> str:
        return (
            o.stdout.strip().splitlines()[0].strip()
            if o.ok and o.stdout.strip()
            else ""
        )

    return dict(zip(VERSION_FIELDS, (first(o) for o in outputs)))


def evaluate_versions(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding:
    found = parse_versions(outputs)
    if not found["kernel"]:
        return Finding("versions", "unknown", "uname did not answer")
    return Finding(
        "versions",
        "ok",
        ", ".join(f"{k} {v or 'unavailable'}" for k, v in found.items()),
    )


def evaluate_skew(
    readings: Mapping[str, Mapping[str, Sequence[Outcome]]],
) -> list[FleetFinding]:
    parsed = {
        node: parse_versions(checks["versions"])
        for node, checks in readings.items()
        if "versions" in checks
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
        "fabric-ports",
        "fabric",
        "light",
        (PORTS_COMMAND,),
        evaluate_ports,
        applies=has_fabric,
        agent_only=True,
    ),
    Check(
        "fabric-mtu",
        "fabric",
        "light",
        (PORTS_COMMAND,),
        evaluate_mtu,
        applies=has_fabric,
        agent_only=True,
    ),
    Check(
        "fabric-errors",
        "fabric",
        "light",
        (COUNTERS_COMMAND,),
        evaluate_errors,
        applies=has_fabric,
        agent_only=True,
    ),
    Check(
        "fabric-registry",
        "fabric",
        "light",
        (PORTS_COMMAND,),
        evaluate_registry,
        applies=has_fabric,
        agent_only=True,
    ),
    Check(
        "fabric-peer",
        "fabric",
        "full",
        (_PING.format("PEER_ADDRESS"),),
        evaluate_peer,
        applies=lambda ctx: bool(ctx.fabric and ctx.fabric.peer_addresses),
        expand=_peer_commands,
        agent_only=True,
    ),
    Check(
        "versions",
        "host",
        "light",
        (KERNEL_COMMAND, DRIVER_COMMAND, FIRMWARE_COMMAND, RUNTIME_COMMAND),
        evaluate_versions,
        agent_only=True,
    ),
)

FLEET_CHECKS: tuple[FleetCheck, ...] = (
    FleetCheck("fleet-skew", "host", evaluate_skew),
)
