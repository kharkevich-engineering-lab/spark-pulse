"""The node registry — the persisted set of machines this control plane knows.

Step one of ``docs/design/cluster-agent-plan.md`` section 7: *"Node registry including
the control node itself, populated from the existing discovery code."* Before
this module the cluster page had two free-text IP boxes whose contents vanished
on refresh, and nothing about a node survived a restart.

**Identity is a server-minted random id.** Not the hostname, and explicitly not
``/etc/machine-id``. Section 3.1 records the two reasons: DGX Sparks ship with
duplicate machine-ids, and every system surveyed that keys identity on a name
has a documented re-enrollment failure while every system that mints a random
id does not. k0s abandoned machine-id for identity in v1.30 for this exact
class of reason. So :func:`mint_node_id` is the only source of a node id, a
node keeps its id across a rename or a re-address, and the machine-id is read
only by :func:`read_machine_id` and used only by :func:`diagnose`, which warns
when two nodes report the same one.

State lives in the state database (:mod:`spark_pulse.db`). A pre-existing
``~/.config/spark-pulse/nodes.json`` is imported once, keyed on the ``meta``
table rather than on an empty ``nodes`` table — see :data:`_IMPORT_KEY` — and a
``nodes.json`` that exists but cannot be parsed is a hard error rather than an
empty cluster.

Writes are per row. Every mutation here changes exactly one node, so it reads
one row and writes one row; :func:`_save` is kept for the bulk case, where the
caller has a whole registry rather than one change. Both are serialised by
:data:`_MUTATION_LOCK`, because every rule this module enforces — one control
plane, one node per address — is set-wide, and so every mutation is a
look-then-write.

:func:`register_self` is what puts the control node in the registry on first
run. It is idempotent across restarts and it **fills blanks only**: a value an
operator has typed is never replaced by a discovered one.
"""

from __future__ import annotations

import contextlib
import logging
import sys
import threading
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import JSON, Boolean, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from sqlalchemy.exc import IntegrityError

from spark_pulse.db import Base, is_done, mark_done_within, session_scope
from spark_pulse.tools.atomic_json import read_state_file

logger = logging.getLogger(__name__)

__all__ = [
    "NODE_STATES",
    "Finding",
    "NodeRecord",
    "add_node",
    "admitted_nodes",
    "admitted_of",
    "diagnose",
    "get_node",
    "list_nodes",
    "mint_node_id",
    "read_machine_id",
    "register_joined",
    "register_self",
    "registry_path",
    "remove_node",
    "self_node",
    "update_node",
]

#: Where the registry lives. Same directory as every other piece of durable
#: control-plane state.
_REGISTRY_PATH = Path.home() / ".config" / "spark-pulse" / "nodes.json"

#: The three states section 8 insists are shown as three states. ``unknown`` is
#: the one that matters: a node we cannot reach while its rank is still serving
#: is unverified, not failed.
NODE_STATES = ("healthy", "unknown", "dead", "awaiting_approval")

#: A joined node an operator has not admitted (#282). It is never schedulable.
AWAITING = "awaiting_approval"

#: Files systemd and dbus keep the machine-id in. Read for diagnostics only.
_MACHINE_ID_FILES = (
    Path("/etc/machine-id"),
    Path("/var/lib/dbus/machine-id"),
)


def registry_path() -> Path:
    """The file the registry is persisted to."""
    return _REGISTRY_PATH


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_fabric_mode(value: Any) -> str:
    """A fabric mode we recognise, or ``""``.

    Imported lazily so the registry keeps no import-time dependency on
    discovery, which reaches for ``psutil`` and ``zeroconf``.
    """
    from spark_pulse.tools.discovery import FABRIC_MODES

    mode = str(value or "")
    return mode if mode in FABRIC_MODES else ""


def _clean_addresses(values: Any) -> tuple[str, ...]:
    """Fabric addresses as bare IPs, in order, without blanks or duplicates.

    A caller hands these straight out of the plan, where they carry a prefix
    (``192.168.177.12/24``); what anything dials is the address alone.
    """
    cleaned: list[str] = []
    for value in values or ():
        address = str(value).strip().split("/")[0]
        if address and address not in cleaned:
            cleaned.append(address)
    return tuple(cleaned)


def mint_node_id() -> str:
    """Mint a fresh node id.

    The *only* way a node id is produced. It is random, so it collides with
    nothing, survives a rename, and cannot be forged from a hostname that two
    machines happen to share.
    """
    return uuid.uuid4().hex


@dataclass(frozen=True, slots=True)
class NodeRecord:
    """One machine the control plane knows about.

    Attributes:
        id: The minted identity. Never derived from a name or a machine-id.
        name: Display name. Free for an operator to change; identity does not
            move when it does.
        address: IP or hostname used to reach the node.
        is_control_plane: Whether this record is the machine we run on. Exactly
            one record should carry it.
        ssh_user: SSH login for a peer. Empty means "let ssh_config decide".
        ssh_key_path: Optional path to the private key for this node. The key
            itself never leaves the control plane; only a path is stored.
        ethernet_interface: Management interface name, for NCCL/GLOO pinning.
        infiniband_interfaces: RoCE **device** names as they appear in
            ``/sys/class/infiniband`` — ``rocep1s0f1``, not the ``enp1s0f1np1``
            netdev it drives — in the order ``ibdev2netdev`` reported them.
            This is ``NCCL_IB_HCA``'s selector list, and it holds *both* twins
            of every cabled port: one QSFP port is two RoCE devices sharing a
            PCIe x4 pair, and naming one halves the bandwidth silently
            (``spark-vllm-docker`` ``docs/NETWORKING.md`` lines 15-40).
        fabric_addresses: Every address this machine holds on the ConnectX
            fabric, in the order the plan assigned them, written by a verified
            fabric apply. This is the source of truth for *whether a node has a
            fabric address, and which*, and it is a list because a mesh node
            sits on a different ``/24`` with each of its peers: only one of
            them is on a subnet any given other node shares. Bulk transfers
            prefer these over :attr:`address` — see
            :func:`spark_pulse.tools.node_service.transfer_route`.
        fabric_mode: How this machine is cabled, from
            :data:`~spark_pulse.tools.discovery.FABRIC_MODES` — ``direct`` for
            one cable (a pair, or a QSFP switch), ``mesh`` for the switchless
            three-node ring, ``""`` when it has not been determined. A mesh
            needs three extra NCCL settings that a direct fabric must not get.
        schedulable: Whether a run may be placed here. ``False`` is the taint of
            a dedicated control node: the row exists, its agent still serves
            the registry, the caches and the doctor, and no engine lands on
            it. A field of the JSON document, so a record written before it
            reads ``True``.
        state: One of :data:`NODE_STATES`.
        last_seen: ISO-8601 UTC timestamp of the last time we had contact, or
            ``None`` if we never have.
        machine_id: Diagnostic only. Present so :func:`diagnose` can warn about
            the duplicates this hardware ships with. Nothing keys on it.
    """

    id: str
    name: str = ""
    address: str = ""
    is_control_plane: bool = False
    ssh_user: str = ""
    ssh_key_path: str = ""
    ethernet_interface: str = ""
    infiniband_interfaces: tuple[str, ...] = ()
    fabric_addresses: tuple[str, ...] = ()
    fabric_mode: str = ""
    schedulable: bool = True
    state: str = "unknown"
    last_seen: str | None = None
    machine_id: str = ""

    @property
    def label(self) -> str:
        """Human-readable name for logs and error messages."""
        return self.name or self.address or self.id

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["infiniband_interfaces"] = list(self.infiniband_interfaces)
        data["fabric_addresses"] = list(self.fabric_addresses)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NodeRecord:
        """Build a record from persisted JSON, tolerating unknown keys.

        A record read back without an ``id`` is given one rather than dropped:
        losing a node because a file was hand-edited is worse than minting.
        """
        interfaces = data.get("infiniband_interfaces") or ()
        fabric_addresses = data.get("fabric_addresses") or ()
        state = str(data.get("state") or "unknown")
        return cls(
            id=str(data.get("id") or mint_node_id()),
            name=str(data.get("name") or ""),
            address=str(data.get("address") or ""),
            is_control_plane=bool(data.get("is_control_plane", False)),
            ssh_user=str(data.get("ssh_user") or ""),
            ssh_key_path=str(data.get("ssh_key_path") or ""),
            ethernet_interface=str(data.get("ethernet_interface") or ""),
            infiniband_interfaces=tuple(str(name) for name in interfaces),
            fabric_addresses=tuple(str(a) for a in fabric_addresses if a),
            fabric_mode=_valid_fabric_mode(data.get("fabric_mode")),
            schedulable=(
                data["schedulable"]
                if isinstance(data.get("schedulable"), bool)
                else True
            ),
            state=state if state in NODE_STATES else "unknown",
            last_seen=data.get("last_seen") or None,
            machine_id=str(data.get("machine_id") or ""),
        )


@dataclass(frozen=True, slots=True)
class Finding:
    """One diagnostic result: what we saw, and what to do about it.

    Section 8 asks for *diagnostics rather than mysteries*. A finding is never
    an error — every one of these describes a condition the cluster can run
    with, and every one of them costs an afternoon when it is not named.
    """

    code: str
    severity: str  # "info" | "warning"
    summary: str
    remedy: str
    node_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["node_ids"] = list(self.node_ids)
        return data


# ── The table ────────────────────────────────────────────────────────────────

#: Recorded once ``nodes.json`` has been imported. In ``meta`` rather than
#: inferred from an empty table: removing the last node empties the table, and
#: an import that re-ran then would resurrect a node the operator forgot.
_IMPORT_KEY = "nodes.imported_from_json"


class _NodeRow(Base):
    """One machine, as a row.

    ``id`` and ``address`` are columns because identity and reachability are
    what everything looks a node up by; the rest travels as a document, for
    the same reason the deployment record does — the shape is still growing.
    """

    __tablename__ = "nodes"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    address: Mapped[str] = mapped_column(String(255), default="", index=True)
    is_control_plane: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    record: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


def _row_of(node: NodeRecord) -> _NodeRow:
    """The row for a record: two queried columns, and the record as a document.

    ``address`` and ``is_control_plane`` are duplicated out of the document
    because they are what the uniqueness rules are checked against, and a check
    that scanned the document would have to read every node to write one.
    """
    return _NodeRow(
        id=node.id,
        address=node.address,
        is_control_plane=node.is_control_plane,
        record=node.to_dict(),
    )


# ── Per-row access ───────────────────────────────────────────────────────────


#: Held across every look-then-write in this module.
#:
#: Each rule here is set-wide — one control plane, one node per address — so
#: every mutation reads the registry before it writes, and two threads that
#: each *check, then write* both find the address free and both register it.
#: The whole-set save hid half of that behind a different bug: the second
#: writer replaced the entire registry with the list it had read before the
#: first landed, so the duplicate never appeared because the first node had
#: been deleted instead. Per-row writes remove the deletion, which leaves the
#: check-then-write exposed, which is what this closes. Reentrant because
#: :func:`register_self` decides between :func:`add_node` and
#: :func:`update_node` while holding it — that decision is itself a
#: look-then-write, and two of them racing is how a cluster ends up with two
#: control-plane records.
_MUTATION_LOCK = threading.RLock()


def _mutation_lock() -> threading.RLock:
    """The lock every registry write holds from its look to its commit and
    leaves after forgetting the registry host's node memory (see
    :func:`_transaction`). Readers of that memory take no lock: a generation
    counter bumped by the forget keeps a read from before a commit from being
    remembered after it."""
    return _MUTATION_LOCK


@contextlib.contextmanager
def _transaction():
    """Serialise a look-then-write. See :data:`_MUTATION_LOCK`.

    Every write (add, update, deny, revoke, remove, address change) runs in one,
    so leaving it is where the registry's host-node memory is dropped: a node
    that was just denied or removed stops being the registry host at once.
    """
    with _MUTATION_LOCK:
        try:
            yield
        finally:
            forget = getattr(
                sys.modules.get("spark_pulse.tools.registry"),
                "_forget_host_nodes",
                None,
            )
            if forget is not None:
                forget()


def _get(db: Session, node_id: str) -> NodeRecord | None:
    """One node by primary key, without loading the registry."""
    row = db.get(_NodeRow, node_id)
    return NodeRecord.from_dict(dict(row.record)) if row is not None else None


def _upsert(db: Session, node: NodeRecord) -> None:
    """Write one node, leaving every other row untouched.

    This is the point of the per-row layer: marking a single peer ``dead`` used
    to rewrite every node in the registry, which on PostgreSQL means taking a
    row lock on each one for a change that concerns exactly one.

    ``get``-then-write rather than ``merge``: see the house rule in
    :mod:`spark_pulse.db` — merge chooses UPDATE from a load it performs
    itself and then matches nothing on PostgreSQL, which surfaces as a
    ``StaleDataError`` out of ``update_node`` instead of the ``KeyError`` a
    caller expects.
    """
    row = db.get(_NodeRow, node.id)
    if row is None:
        db.add(_row_of(node))
    else:
        row.address = node.address
        row.is_control_plane = node.is_control_plane
        row.record = node.to_dict()


def _delete(db: Session, node_id: str) -> bool:
    """Drop one node. ``False`` when there was nothing to drop."""
    row = db.get(_NodeRow, node_id)
    if row is None:
        return False
    db.delete(row)
    return True


def _control_plane_row(db: Session) -> _NodeRow | None:
    """The control-plane row, by its indexed column rather than by scanning."""
    return (
        db.execute(select(_NodeRow).where(_NodeRow.is_control_plane.is_(True)))
        .scalars()
        .first()
    )


def _refuse_duplicate_address(
    db: Session, address: str, *, except_id: str = ""
) -> None:
    """Raise if another node already answers at ``address``.

    Takes the session it is checked in, so the check and the write it guards
    are the same transaction and the check cannot read a registry the write
    then lands on top of. Two *processes* would still need a unique constraint
    to be stopped; one control plane is what this program runs, and
    :data:`_MUTATION_LOCK` covers its threads.

    An empty address is not a collision: the control plane is allowed to exist
    before discovery has found one.
    """
    if not address:
        return
    query = select(_NodeRow.id).where(_NodeRow.address == address)
    if except_id:
        query = query.where(_NodeRow.id != except_id)
    if db.execute(query).first() is not None:
        raise ValueError(f"a node with address {address} is already registered")


def _migrate_from_json() -> None:
    """Import ``nodes.json`` once, if there is one. See §3.3."""
    if is_done(_IMPORT_KEY):
        return
    data = read_state_file(registry_path(), expect=dict)
    if data is None:
        return
    raw = data.get("nodes")
    if not isinstance(raw, list):
        # Checked *before* the marker: a file whose shape we do not understand
        # must not be recorded as imported, or a hand-edited registry is
        # discarded permanently and silently.
        logger.error(
            "%s has no usable 'nodes' list; not importing it, and not "
            "recording it as imported",
            registry_path(),
        )
        return
    # The marker and the rows commit together. Marking first and writing
    # afterwards leaves a window in which the marker says the file was taken
    # while none of it was — and the marker is what stops it being tried
    # again, so the registry would be empty for good.
    try:
        with session_scope() as db:
            if not mark_done_within(db, _IMPORT_KEY, registry_path().name):
                return
            # Through ``NodeRecord.from_dict`` rather than straight off the dict:
            # a hand-edited nodes.json is a supported thing to have, and an entry
            # without an id is given one there.
            for item in raw:
                if not isinstance(item, dict):
                    continue
                _upsert(db, NodeRecord.from_dict(item))
    except IntegrityError:
        # Another reader claimed the import between our check and our insert.
        # This runs from plain reads (`list_nodes`, `self_node`) and outside
        # the mutation mutex, so two concurrent first reads on an upgrade —
        # the lifespan's `register_self` beside reconciliation — really do
        # race. Our whole transaction rolled back; theirs stands.
        return
    logger.info(
        "imported %d node(s) from %s into the state database", len(raw), registry_path()
    )


def list_nodes() -> list[NodeRecord]:
    """Every node in the registry, control plane first, then by name.

    Raises:
        StateFileError: The file exists but could not be read or parsed. A
            registry we cannot read is not an empty cluster.
    """
    _migrate_from_json()
    with session_scope() as db:
        rows = list(db.execute(select(_NodeRow)).scalars())
    nodes = [NodeRecord.from_dict(dict(row.record)) for row in rows]
    return _sorted(nodes)


def _sorted(nodes: Iterable[NodeRecord]) -> list[NodeRecord]:
    return sorted(nodes, key=lambda n: (not n.is_control_plane, n.label.lower()))


def _save(nodes: Iterable[NodeRecord]) -> None:
    """Replace the whole registry with ``nodes``, in one transaction.

    *Replace*: a node absent from ``nodes`` is deleted. That is the contract a
    caller holding a whole registry wants — reconciliation against an external
    source of truth, or a restore — and it is why this is not the path a single
    change takes: :func:`update_node` renaming one peer through here would read
    and rewrite every other one, and would delete any node a concurrent writer
    had added since ``nodes`` was read. Single changes go through
    :func:`_upsert` and :func:`_delete` instead.

    One transaction, so a reader sees the previous registry or the new one and
    never half of either.
    """
    wanted = {node.id: node for node in nodes}
    with _transaction():
        with session_scope() as db:
            for row in list(db.execute(select(_NodeRow)).scalars()):
                if row.id not in wanted:
                    db.delete(row)
            for node in wanted.values():
                _upsert(db, node)


def get_node(node_id: str) -> NodeRecord | None:
    """The node with ``node_id``, or ``None``."""
    _migrate_from_json()
    with session_scope() as db:
        return _get(db, node_id)


def self_node() -> NodeRecord | None:
    """The control-plane record, or ``None`` before :func:`register_self`."""
    _migrate_from_json()
    with session_scope() as db:
        row = _control_plane_row(db)
        return NodeRecord.from_dict(dict(row.record)) if row is not None else None


def add_node(
    *,
    name: str = "",
    address: str = "",
    is_control_plane: bool = False,
    ssh_user: str = "",
    ssh_key_path: str = "",
    ethernet_interface: str = "",
    infiniband_interfaces: Iterable[str] = (),
    fabric_mode: str = "",
    state: str = "unknown",
    machine_id: str = "",
) -> NodeRecord:
    """Add a node and return it, with a freshly minted id.

    The caller does not choose the id. Address is required for a peer — a node
    we cannot name an address for is not a node we can reach — but not for the
    control plane, which may not have discovered its own address yet.
    """
    address = address.strip()
    name = name.strip()
    if not address and not is_control_plane:
        raise ValueError("a node needs an address")
    if state not in NODE_STATES:
        raise ValueError(f"state must be one of {', '.join(NODE_STATES)}")

    node = NodeRecord(
        id=mint_node_id(),
        name=name or address,
        address=address,
        is_control_plane=is_control_plane,
        ssh_user=ssh_user.strip(),
        ssh_key_path=ssh_key_path.strip(),
        ethernet_interface=ethernet_interface.strip(),
        infiniband_interfaces=tuple(infiniband_interfaces),
        fabric_mode=_valid_fabric_mode(fabric_mode),
        state=state,
        last_seen=_now() if is_control_plane else None,
        machine_id=machine_id,
    )
    with _transaction():
        _migrate_from_json()
        with session_scope() as db:
            _refuse_duplicate_address(db, address)
            if is_control_plane and _control_plane_row(db) is not None:
                raise ValueError("the control plane is already registered")
            _upsert(db, node)
    return node


def register_joined(
    *, node_id: str, name: str, address: str, state: str = AWAITING
) -> NodeRecord:
    """Register a node that enrolled with a join token (#282).

    The one exception to "the caller does not choose the id": the enrolment
    ledger minted it at redemption, and the registry row must carry the same
    string (one machine, one identity). ``address`` is where the enrolment
    connection came from. Raises :class:`ValueError` for a taken address or id.
    """
    address = address.strip()
    if not address:
        raise ValueError("a joined node needs the address it connected from")
    node = NodeRecord(
        id=node_id,
        name=name.strip() or address,
        address=address,
        state=state,
    )
    with _transaction():
        _migrate_from_json()
        with session_scope() as db:
            if _get(db, node_id) is not None:
                raise ValueError(f"node {node_id} is already registered")
            _refuse_duplicate_address(db, address)
            _upsert(db, node)
    return node


def restore_node(node: NodeRecord) -> NodeRecord:
    """Put back a record exactly as it was (the rollback of a join that took
    the row over). Refuses a taken id or address like any other write."""
    with _transaction():
        _migrate_from_json()
        with session_scope() as db:
            if _get(db, node.id) is not None:
                raise ValueError(f"node {node.id} is already registered")
            _refuse_duplicate_address(db, node.address)
            _upsert(db, node)
    return node


#: Fields :func:`update_node` will change, ``schedulable`` (a boolean: the taint
#: of a dedicated control node) among them. ``id`` and ``is_control_plane`` are
#: absent on purpose: identity does not move, and which machine we are running
#: on is not an editable opinion.
_UPDATABLE = frozenset(
    {
        "name",
        "address",
        "ssh_user",
        "ssh_key_path",
        "ethernet_interface",
        "infiniband_interfaces",
        "fabric_addresses",
        "fabric_mode",
        "schedulable",
        "state",
        "last_seen",
        "machine_id",
    }
)


def _check_schedulable(changes: dict[str, Any]) -> None:
    """Refuse a ``schedulable`` that is not a boolean (``"false"`` is truthy)."""
    if "schedulable" in changes and not isinstance(changes["schedulable"], bool):
        raise ValueError("schedulable must be true or false")


def is_inert_control(node: Any) -> bool:
    """A control row with no agent behind it: this deployment is control-only.

    The one predicate every site asks (#279). Such a row, left by an earlier
    ``auto`` run, is kept but is no node: nothing is asked of it, nothing is
    placed on it and it is reported as neither schedulable nor connected.
    """
    from spark_pulse.config import config

    return bool(getattr(node, "is_control_plane", False)) and not (
        config.control_agent_enabled
    )


def admitted_of(records: Iterable[NodeRecord]) -> list[NodeRecord]:
    """The records that are real, admitted nodes. Pure: one snapshot, one rule.

    Not an inert control row (#279) and not a node still awaiting approval
    (#282): neither is asked anything, counted, sized or offered. Whether a run
    may land on a node is the narrower :func:`schedulable_of`. A reader of the
    registry either goes through one of the two or says why it may see every
    row (``# registry-all: <why>``; ``tests/test_no_stale_control_consumers.py``).
    """
    return [n for n in records if n.state != AWAITING and not is_inert_control(n)]


def admitted_nodes() -> list[NodeRecord]:
    """The registered nodes that are admitted and real (:func:`admitted_of`)."""
    return admitted_of(list_nodes())


def schedulable_of(records: Iterable[NodeRecord]) -> list[NodeRecord]:
    """The records a run may be placed on. Pure: one snapshot, one rule.

    A node is schedulable unless it is marked not so or is ``dead``; the
    control row counts unless ``schedulable`` is false, its state not consulted,
    because this process is running on it. With ``control_plane.agent: off`` the
    control row (a stale one from an earlier run) is never schedulable: nothing
    runs on this machine. Callers that already hold a listing derive from it
    rather than reading the registry a second time.
    """
    return [
        n
        for n in records
        if n.schedulable
        and n.state != AWAITING
        and not is_inert_control(n)
        and (n.is_control_plane or n.state != "dead")
    ]


def schedulable_nodes() -> list[NodeRecord]:
    """The registered nodes a run may be placed on (:func:`schedulable_of`)."""
    return schedulable_of(list_nodes())


def update_node(node_id: str, **changes: Any) -> NodeRecord:
    """Apply ``changes`` to one node and return the updated record.

    Raises:
        KeyError: No such node.
        ValueError: A field that may not be changed, or an invalid state.
    """
    unknown = set(changes) - _UPDATABLE
    if unknown:
        raise ValueError(f"cannot change: {', '.join(sorted(unknown))}")
    if "state" in changes and changes["state"] not in NODE_STATES:
        raise ValueError(f"state must be one of {', '.join(NODE_STATES)}")
    _check_schedulable(changes)
    if "infiniband_interfaces" in changes:
        changes["infiniband_interfaces"] = tuple(changes["infiniband_interfaces"])
    if "fabric_addresses" in changes:
        changes["fabric_addresses"] = _clean_addresses(changes["fabric_addresses"])
    if "fabric_mode" in changes:
        raw = changes["fabric_mode"]
        changes["fabric_mode"] = _valid_fabric_mode(raw)
        if raw and not changes["fabric_mode"]:
            from spark_pulse.tools.discovery import FABRIC_MODES

            raise ValueError(
                f"fabric_mode must be one of {', '.join(FABRIC_MODES)}, or "
                "empty when it is not known"
            )

    with _transaction():
        _migrate_from_json()
        with session_scope() as db:
            current = _get(db, node_id)
            if current is None:
                raise KeyError(node_id)
            updated = replace(current, **changes)
            _refuse_duplicate_address(db, updated.address, except_id=node_id)
            _upsert(db, updated)
    return updated


def remove_node(node_id: str) -> NodeRecord:
    """Forget a node. Returns the record that was removed.

    This is *forget*, the third of section 8's three removal actions: it drops
    what we know about a node that is already gone. Wiping a node's identity or
    uninstalling its agent are separate actions and arrive with the agent.

    Raises:
        KeyError: No such node.
        ValueError: The node is the control plane, which cannot forget itself.
    """
    with _transaction():
        _migrate_from_json()
        with session_scope() as db:
            node = _get(db, node_id)
            if node is None:
                raise KeyError(node_id)
            # A control row left by an earlier run is inert in control-only
            # mode (no agent, nothing runs on it); that one may be forgotten.
            if node.is_control_plane and not is_inert_control(node):
                raise ValueError(
                    "the control plane cannot be removed from the registry"
                )
            _delete(db, node_id)
    return node


# ── The control node registers itself ────────────────────────────────────────


def read_machine_id() -> str:
    """The host's machine-id, for diagnostics only.

    Never used as identity — see this module's docstring. Returns ``""`` when
    the file is absent, which is every non-systemd host and every macOS
    developer machine.
    """
    for path in _MACHINE_ID_FILES:
        try:
            value = path.read_text().strip()
        except OSError:
            continue
        if value:
            return value
    return ""


def _discovered_self() -> dict[str, Any]:
    """What the existing discovery code knows about this machine.

    ``ibdev2netdev`` is the authority when it answers, because on this
    hardware the RoCE devices ``NCCL_IB_HCA`` names are **not** network
    interfaces at all: ``rocep1s0f1`` lives in ``/sys/class/infiniband`` while
    the netdev it drives is ``enp1s0f1np1``, which a name-prefix scan
    classifies as plain ethernet. Reading the fabric through the generic
    interface list therefore produced an empty ``NCCL_IB_HCA`` on a real Spark
    and picked the management link by scan order. The prefix scan stays as the
    fallback for machines with IPoIB-style ``ib0`` devices and for developer
    machines with no fabric at all.
    """
    from spark_pulse.tools import discovery

    try:
        fabric = discovery.detect_fabric()
    except Exception as exc:  # pragma: no cover — discovery is best effort
        logger.debug("Fabric detection failed: %s", exc)
        fabric = None

    try:
        interfaces = discovery.detect_network_interfaces()
    except Exception as exc:  # pragma: no cover — discovery is best effort
        logger.debug("Interface detection failed: %s", exc)
        interfaces = []

    ethernet = ""
    hcas: tuple[str, ...] = ()
    mode = ""
    if fabric is not None and fabric.ok:
        ethernet = fabric.ethernet
        hcas = fabric.ib_hca
        mode = fabric.mode

    if not ethernet:
        for interface in interfaces:
            if interface.type == "ethernet" and interface.is_up and interface.ip:
                ethernet = interface.name
                break

    if not hcas:
        hcas = tuple(
            interface.name
            for interface in interfaces
            if interface.type == "infiniband" and interface.is_up
        )

    try:
        address = discovery.detect_local_ip() or ""
    except Exception as exc:  # pragma: no cover — discovery is best effort
        logger.debug("Local IP detection failed: %s", exc)
        address = ""

    return {
        "address": address,
        "ethernet_interface": ethernet,
        "infiniband_interfaces": hcas,
        "fabric_mode": mode,
    }


def register_self(*, name: str = "") -> NodeRecord:
    """Ensure the control node is in the registry, and return it.

    Idempotent across restarts, and **fills blanks only**. On the first run the
    record is created from discovery. On every later run the discovered values
    are written into fields that are still empty and nothing else is touched,
    so an address or an interface name an operator corrected by hand survives
    the next restart. ``last_seen`` and ``machine_id`` are refreshed each time
    because they are observations, not settings.

    "Is there a control node already?" and the write that follows are one
    decision, so they are taken under :data:`_MUTATION_LOCK`: two startups
    racing — the lifespan hook and an agent re-enrolling — would otherwise both
    see no control node and one of them would fail on the uniqueness rule
    rather than adopting the record the other had just written.
    """
    import socket

    discovered = _discovered_self()
    default_name = name.strip() or socket.gethostname() or "control"

    with _transaction():
        existing = self_node()
        if existing is None:
            return add_node(
                name=default_name,
                is_control_plane=True,
                state="healthy",
                machine_id=read_machine_id(),
                **discovered,
            )

        changes: dict[str, Any] = {}
        if not existing.name:
            changes["name"] = default_name
        if not existing.address and discovered["address"]:
            changes["address"] = discovered["address"]
        if not existing.ethernet_interface and discovered["ethernet_interface"]:
            changes["ethernet_interface"] = discovered["ethernet_interface"]
        if not existing.infiniband_interfaces and discovered["infiniband_interfaces"]:
            changes["infiniband_interfaces"] = discovered["infiniband_interfaces"]
        if not existing.fabric_mode and discovered["fabric_mode"]:
            changes["fabric_mode"] = discovered["fabric_mode"]
        changes["state"] = "healthy"
        changes["last_seen"] = _now()
        changes["machine_id"] = read_machine_id()
        return update_node(existing.id, **changes)


# ── Diagnostics ──────────────────────────────────────────────────────────────


@dataclass
class _Findings:
    items: list[Finding] = field(default_factory=list)

    def add(
        self,
        code: str,
        severity: str,
        summary: str,
        remedy: str,
        node_ids: Iterable[str] = (),
    ) -> None:
        self.items.append(
            Finding(
                code=code,
                severity=severity,
                summary=summary,
                remedy=remedy,
                node_ids=tuple(node_ids),
            )
        )


def diagnose(nodes: list[NodeRecord] | None = None) -> list[Finding]:
    """Check the things that otherwise cost an afternoon.

    Section 8's diagnostics panel. Each check reports a *finding* carrying its
    remedy, never an exception: every condition here is one the cluster can run
    with, and the cost of each is confusion rather than failure.

    * ``duplicate_machine_id`` — two nodes report the same ``/etc/machine-id``.
      A known defect on this hardware. Our identity is unaffected, but DHCP
      leases and mDNS responders keyed on it will fight.
    * ``mdns_hostname_churn`` — one address has answered under more than one
      mDNS hostname. That is what a duplicate machine-id looks like from the
      outside, and it is why a peer seems to move.
    * ``interface_no_link_local`` — an interface is up with no IPv6 link-local
      address, which silently disables every ``ff02::1`` peer sweep on that
      link. ``spark-vllm-docker``'s networking guide sets ``link-local: []``
      on the fabric interfaces and NVIDIA's playbook does not, so both
      configurations will be met.
    * ``mdns_unavailable`` — informational. Discovery degraded to an empty
      list; manual entry still works and nothing is broken.
    """
    from spark_pulse.tools import discovery

    if nodes is None:
        nodes = list_nodes()
    found = _Findings()

    _check_duplicate_machine_ids(found, nodes)
    _check_mdns_hostname_churn(found, discovery)
    _check_link_local(found, discovery)
    _check_mdns_available(found, discovery)

    return found.items


def _check_duplicate_machine_ids(found: _Findings, nodes: list[NodeRecord]) -> None:
    by_machine_id: dict[str, list[NodeRecord]] = {}
    for node in nodes:
        if node.machine_id:
            by_machine_id.setdefault(node.machine_id, []).append(node)
    for machine_id, sharing in by_machine_id.items():
        if len(sharing) < 2:
            continue
        names = ", ".join(node.label for node in sharing)
        found.add(
            "duplicate_machine_id",
            "warning",
            f"{len(sharing)} nodes report the same machine-id "
            f"{machine_id[:8]}…: {names}.",
            "Nothing in Spark Pulse keys on the machine-id, so enrollment is "
            "unaffected — but DHCP and mDNS do, which is why those peers seem "
            "to swap addresses. Regenerate it on all but one: "
            "sudo rm -f /etc/machine-id /var/lib/dbus/machine-id && "
            "sudo systemd-machine-id-setup && sudo reboot.",
            [node.id for node in sharing],
        )


def _check_mdns_hostname_churn(found: _Findings, discovery: Any) -> None:
    try:
        history = discovery.mdns_hostname_history()
    except Exception as exc:  # pragma: no cover — history is best effort
        logger.debug("mDNS history unavailable: %s", exc)
        return
    for address, hostnames in sorted(history.items()):
        if len(hostnames) < 2:
            continue
        seen = ", ".join(sorted(hostnames))
        found.add(
            "mdns_hostname_churn",
            "warning",
            f"{address} has answered mDNS under more than one hostname: {seen}.",
            "Two responders are claiming one address, or one host keeps "
            "renaming itself. Duplicate machine-ids are the usual cause on "
            "this hardware; check that finding first, then confirm each host's "
            "hostname with hostnamectl.",
        )


def _check_link_local(found: _Findings, discovery: Any) -> None:
    try:
        interfaces = discovery.detect_network_interfaces()
        link_local = discovery.detect_link_local_addresses()
    except Exception as exc:  # pragma: no cover — discovery is best effort
        logger.debug("Link-local detection failed: %s", exc)
        return
    # The fabric's own ports are excluded: NETWORKING.md sets ``link-local: []``
    # on them on purpose, and discovery sweeps run over the management link.
    fabric_ports: set[str] = set()
    try:
        fabric_ports = {port.netdev for port in discovery.detect_fabric().ports}
    except Exception as exc:  # pragma: no cover — discovery is best effort
        logger.debug("Fabric detection failed: %s", exc)
    missing = [
        interface.name
        for interface in interfaces
        if interface.is_up
        and interface.type in ("ethernet", "infiniband")
        and interface.name not in fabric_ports
        and not link_local.get(interface.name)
    ]
    if not missing:
        return
    found.add(
        "interface_no_link_local",
        "warning",
        f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} up with "
        "no IPv6 link-local address.",
        "A peer sweep to ff02::1 goes nowhere on such a link, so nodes on it "
        "will never be discovered and must be added by address. This is what "
        "link-local: [] in a netplan profile does; remove it and run "
        "sudo netplan apply.",
    )


def _check_mdns_available(found: _Findings, discovery: Any) -> None:
    try:
        available = discovery.mdns_available()
    except Exception as exc:  # pragma: no cover — probing is best effort
        logger.debug("mDNS availability probe failed: %s", exc)
        return
    if available:
        return
    found.add(
        "mdns_unavailable",
        "info",
        "mDNS is not available, so peer discovery returns an empty list.",
        "Nothing is broken and adding a node by address always works. To get "
        "discovery back, install the zeroconf package and make sure UDP 5353 "
        "is not blocked on the management link.",
    )
