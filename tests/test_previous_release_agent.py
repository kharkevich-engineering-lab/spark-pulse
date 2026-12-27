"""An agent from the previous release, against this branch's control plane.

Every other agent test runs the binary built from the same commit, so the one
combination that exists in every real upgrade, a control plane newer than some
of its agents, is never exercised. Control planes are upgraded first, and the
agents on the nodes follow later (or never, until someone presses update).

``SPARK_PULSE_PREVIOUS_AGENT`` names the x86_64 musl agent taken from the
previous release's wheel (``.github/workflows/upgrade.yml`` extracts it); the
tests skip without it, or fail with ``SPARK_PULSE_REQUIRE_PREVIOUS_AGENT=1``.
They check what an operator depends on:

* the old agent enrols and holds a session against this control plane;
* the basic operations answer;
* an operation it predates is *classified* as an outdated agent (the words
  ``diagnosis.words_of`` looks for), never as a crash, a hang or an
  unreachable node, so the pre-flight and the doctor say "update the agent";
* it can be updated over the stream with this branch's bundle, and the new
  agent connects and reports the new version. There is no systemd unit in the
  test, so the restart is the test's own: what is checked is the staging, the
  repointed ``current`` and the handover, not ``systemctl``.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.asyncio

from tests.agent_fixtures import enroll_with_rust  # noqa: E402


def _previous() -> Path:
    path = os.environ.get("SPARK_PULSE_PREVIOUS_AGENT", "")
    if path and Path(path).is_file():
        return Path(path)
    if os.environ.get("SPARK_PULSE_REQUIRE_PREVIOUS_AGENT"):
        pytest.fail("SPARK_PULSE_REQUIRE_PREVIOUS_AGENT is set but there is no agent")
    pytest.skip("SPARK_PULSE_PREVIOUS_AGENT names no previous release's agent")


@pytest.fixture
def old_agent_install(tmp_path):
    """The old binary laid out like a unit-managed install: ``current`` -> version."""
    source = _previous()
    root = tmp_path / "agent-root"
    version_dir = root / "previous"
    (version_dir / "bin").mkdir(parents=True)
    binary = version_dir / "bin" / "spark-pulse-agent"
    binary.write_bytes(source.read_bytes())
    binary.chmod(0o755)
    (root / "current").symlink_to("previous")
    return root


def _agent_in(root: Path) -> Path:
    return root / "current" / "bin" / "spark-pulse-agent"


async def _version_of(binary: Path) -> str:
    done = await asyncio.to_thread(
        subprocess.run, [str(binary), "--version"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


async def _run(binary: Path, server, identity: Path):
    process = await asyncio.create_subprocess_exec(
        str(binary),
        "--control",
        server.session_target(),
        "--dir",
        str(identity),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    return process


async def _wait_connected(server, node_id: str, process, seconds: float = 20.0):
    for _ in range(int(seconds / 0.05)):
        if server.hub.is_connected(node_id):
            return
        if process.returncode is not None:
            _, err = await process.communicate()
            pytest.fail(f"the agent exited early:\n{err.decode()[-3000:]}")
        await asyncio.sleep(0.05)
    pytest.fail(f"{node_id} never connected")


async def _stop(process):
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


async def test_the_previous_agent_enrols_connects_and_answers_basic_ops(
    old_agent_install, agent_server, tmp_path
):
    from spark_pulse.agent.errors import NodeOperationError
    from spark_pulse.agent.operations import NodeOperations

    binary = _agent_in(old_agent_install)
    enrolled = await enroll_with_rust(binary, agent_server, tmp_path, name="previous")
    assert enrolled.returncode == 0, enrolled.stderr
    node_id = enrolled.stdout.strip()

    process = await _run(binary, agent_server, tmp_path / "identity")
    try:
        await _wait_connected(agent_server, node_id, process)
        ops = NodeOperations(agent_server.hub, node_id, timeout=30)

        facts = await ops.get_facts()
        assert facts.hostname and facts.agent_version and facts.hardware_fingerprint

        made = tmp_path / "made" / "deeper"
        await ops.ensure_directories([str(made)])
        assert made.is_dir()

        # A definite failure from a reachable node, as the current agent gives.
        with pytest.raises(NodeOperationError):
            await ops.exec_in_container("no-such-container-anywhere", ["true"])
        assert agent_server.hub.is_connected(node_id)
    finally:
        await _stop(process)


async def test_an_operation_the_previous_agent_lacks_is_classed_as_outdated(
    old_agent_install, agent_server, tmp_path
):
    """Whatever the old agent does not know must read as "update the agent".

    Every operation this control plane can send is tried; each either answers
    or fails with the words ``diagnosis.words_of`` turns into the outdated
    flag. Anything else (a different error, a timeout, a lost session) is a
    control plane that mistakes an old agent for a broken node.
    """
    from spark_pulse.agent import agent_pb2 as pb
    from spark_pulse.agent.diagnosis import words_of
    from spark_pulse.agent.errors import NodeOperationError
    from spark_pulse.agent.operations import NodeOperations

    binary = _agent_in(old_agent_install)
    enrolled = await enroll_with_rust(binary, agent_server, tmp_path, name="previous")
    node_id = enrolled.stdout.strip()
    process = await _run(binary, agent_server, tmp_path / "identity")
    try:
        await _wait_connected(agent_server, node_id, process)
        ops = NodeOperations(agent_server.hub, node_id, timeout=30)
        attempts = {
            "list_images": lambda: ops.list_images(),
            "list_snapshot": lambda: ops.list_snapshot("nobody/nothing"),
            "scan_cache": lambda: ops.scan_cache([str(tmp_path)]),
            "get_node_stats": lambda: ops.get_node_stats(),
            "get_host_events": lambda: ops.get_host_events(),
            "get_helper_status": lambda: ops.get_helper_status(),
            "check_node": lambda: ops.check_node(pb.CheckNode(checks=["runtime"])),
            "probe_outbound": lambda: ops.probe_outbound([]),
        }
        answered, outdated, other = [], [], {}
        # Reasons an op may fail for other than being unknown to the agent,
        # by op. Empty: each op above is asked something it can answer.
        permitted: dict[str, tuple[str, ...]] = {}
        for name, attempt in attempts.items():
            try:
                await attempt()
                answered.append(name)
            except NodeOperationError as exc:
                reason, is_outdated = words_of(exc)
                if is_outdated:
                    outdated.append(name)
                elif any(word in reason for word in permitted.get(name, ())):
                    answered.append(name)
                else:
                    other.setdefault(name, []).append(reason)
            except TypeError as exc:  # a signature of ours moved: fix the test
                pytest.fail(f"{name}: {exc}")
        print(f"answered: {answered}; outdated: {outdated}")
        # An op that fails for a reason of its own (a path that is not there)
        # is a definite answer too; what must never happen is a lost node.
        assert agent_server.hub.is_connected(node_id)
        assert answered or outdated
        assert not other, (
            "an old agent failed an op for a reason that is not 'update the "
            f"agent': {other}"
        )
    finally:
        await _stop(process)


async def test_the_previous_agent_updates_itself_over_the_stream_and_reconnects(
    old_agent_install, agent_server, rust_agent, tmp_path
):
    from spark_pulse.agent.bundle import build_bundle
    from spark_pulse.agent.operations import NodeOperations

    old = _agent_in(old_agent_install)
    old_version = await _version_of(old)
    enrolled = await enroll_with_rust(old, agent_server, tmp_path, name="previous")
    node_id = enrolled.stdout.strip()
    process = await _run(old, agent_server, tmp_path / "identity")
    try:
        await _wait_connected(agent_server, node_id, process)
        bundle = build_bundle(binary=rust_agent)
        result = await NodeOperations(
            agent_server.hub, node_id, timeout=60
        ).install_bundle(bundle.data, bundle.name, bundle.version)
        assert result.path.endswith(bundle.name)
        assert (old_agent_install / "current").resolve().name == bundle.name

        # The unit would restart it; there is none here, so do what it does.
        await _stop(process)
        for _ in range(200):
            if not agent_server.hub.is_connected(node_id):
                break
            await asyncio.sleep(0.05)
        process = await _run(
            _agent_in(old_agent_install), agent_server, tmp_path / "identity"
        )
        await _wait_connected(agent_server, node_id, process)

        facts = await NodeOperations(agent_server.hub, node_id, timeout=30).get_facts()
        assert facts.agent_version == (await _version_of(rust_agent)).split()[-1]
        assert await _version_of(_agent_in(old_agent_install)) == await _version_of(
            rust_agent
        )
        assert old_version  # the old one reported something before
    finally:
        await _stop(process)
