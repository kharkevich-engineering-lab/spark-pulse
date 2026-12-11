"""The control plane sends a node no shell.

A node's own agent takes every reading and every action itself; the control
plane names *what* it wants (a typed request) and words the typed answer.
``RunHostProbe`` was the last operation that carried a command line the control
plane chose and the agent ran, and it is gone. These tests read the source and
the protocol, because the property is which operations exist and what they
carry, and a runtime assertion would only fire on the paths a test covers.

The language rule behind it: Rust on the node, Python on the control plane, and
no shell sent to a node. SSH remains only for what the agent cannot answer
(reachability, identity, the agent service's own state when it is down) and for
the repairs, which this does not change.
"""

from __future__ import annotations

import re
from pathlib import Path

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import diagnosis
from spark_pulse.agent import doctor_checks as dc
from spark_pulse.agent.operations import NodeOperations

ROOT = Path(__file__).resolve().parents[1]

#: The two operations that carry a command, and why each is not a shell: both are
#: an argv for a *container* the agent starts or enters, never a line for the
#: node's own shell.
CONTAINER_COMMANDS = {"run_container", "exec_in_container"}

REMOVED = re.compile(r"run_host_probe|RunHostProbe|HostProbe|host_probe")


def _sources(*roots: str, suffixes=(".py", ".rs")):
    for root in roots:
        for path in sorted((ROOT / root).rglob("*")):
            if (
                path.suffix in suffixes
                and "target" not in path.parts
                and "__pycache__" not in path.parts
                and "_pb2" not in path.name
            ):
                yield path


def test_run_host_probe_is_gone_from_the_control_plane_and_the_agent():
    found = [
        f"{path.relative_to(ROOT)}: {match.group(0)}"
        for path in _sources("spark_pulse", "agent/src")
        if (match := REMOVED.search(path.read_text()))
    ]
    # The one place the name may appear is a comment saying why it is removed.
    found = [line for line in found if "agent/src/executor/checks/mod.rs" not in line]
    assert found == []


def test_the_protocol_has_no_operation_that_carries_a_shell_line():
    ops = pb.Command.DESCRIPTOR.oneofs_by_name["op"].fields
    names = {f.name for f in ops}
    assert "run_host_probe" not in names
    carrying = {
        f.name
        for f in ops
        for g in f.message_type.fields
        if g.name in {"command", "command_line", "script", "shell"}
    }
    assert carrying == CONTAINER_COMMANDS


def test_the_removed_field_numbers_are_reserved_so_they_cannot_come_back():
    text = (ROOT / "spark_pulse/agent/agent.proto").read_text()
    assert 'reserved "run_host_probe";' in text
    assert 'reserved "host_probe";' in text


def test_no_node_operation_takes_a_command_line():
    for name in dir(NodeOperations):
        if name.startswith("_"):
            continue
        member = getattr(NodeOperations, name)
        if not callable(member):
            continue
        params = member.__code__.co_varnames[: member.__code__.co_argcount]
        assert not {"command_line", "shell", "script"} & set(params), name


def test_the_doctors_checks_name_reads_the_agent_takes_itself():
    for check in dc.CHECKS:
        assert check.read in diagnosis.READS, check.id
    for check in [*dc.CHECKS, *dc.FLEET_CHECKS]:
        assert not hasattr(check, "commands"), check.id


def test_the_doctor_builds_no_command_for_a_node_except_its_ssh_and_repairs():
    """``doctor.py`` still holds SSH reads (reachability, identity, the agent
    service's state) and the repairs. Every read of a node *through the agent*
    is a typed ``Diagnose``/``CheckNode`` request: the module never hands a
    string to the agent."""
    source = (ROOT / "spark_pulse/agent/doctor.py").read_text()
    for forbidden in ("run_host_probe", "AgentHostProbe", "_agent_run", "_agent_probe"):
        assert forbidden not in source, forbidden
    assert "ops.diagnose(" in source or ".diagnose(" in source
