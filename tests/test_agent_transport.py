"""The **control plane's** half of the agent protocol, against a stub node.

What is under test here is the hub, the session servicer and the enrolment
ledger: the code that decides which node a certificate entitles you to be,
what happens to a command whose answer never arrives, and whether a revoked
node gets back in. The counterparty is `tests/agent_stub.py` — a fake node
that can misbehave on purpose.

**The agent itself is not tested here, and that is deliberate.** The agent is
one static Rust binary; `tests/test_agent_rust_interop.py` drives *that*,
as a binary, against a real control plane and a real Docker daemon. Everything
this file used to assert about containers, images, copies and pulls moved
there, where it runs against the implementation that actually ships instead of
against a Python one that did not.

The distinction is worth stating because it is exactly the one
`docs/design/transport-reexamined.md` §5.1 was written about. A second *agent* would
be a second implementation of the thing we install, and the two would drift.
A stub counterparty is not that: it is a fake for the far side of a protocol,
used to test the near side, and it is never installed anywhere. It also does
things no correct agent can — claim a neighbour's identity, accept a command
and never answer, vanish halfway through one — which is precisely what the
control plane's hardest paths need in order to be tested at all.
"""

from __future__ import annotations

import asyncio

import grpc
import pytest

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import agent_pb2_grpc as pb_grpc
from spark_pulse.agent import control_state
from spark_pulse.agent import identity as ident
from spark_pulse.agent.errors import (
    NodeOperationError,
    NodeUnreachable,
    UnreachableReason,
)
from spark_pulse.agent.hub import Liveness
from spark_pulse.agent.operations import NODE_OPERATIONS, NodeOperations
from spark_pulse.version import __version__
from spark_pulse.mock import agent_node as agent_stub

pytestmark = pytest.mark.asyncio


def ops(server, node, timeout: float = 10) -> NodeOperations:
    return NodeOperations(server.hub, node.node_id, timeout=timeout)


def never_answers(_command: pb.Command) -> None:
    """Accept the command and go quiet. The node is 'still working on it'."""
    return None


def fails_with(kind: str, message: str):
    def handler(command: pb.Command) -> pb.CommandResult:
        result = pb.CommandResult(command_id=command.command_id)
        result.failure.CopyFrom(pb.CommandFailure(type=kind, message=message))
        return result

    return handler


# ── The happy path ──────────────────────────────────────────────────────────


async def test_a_connected_node_is_healthy_and_carries_its_facts(
    agent_server, agent_node
):
    assert agent_server.hub.connected() == [agent_node.node_id]
    assert agent_server.hub.liveness(agent_node.node_id) is Liveness.HEALTHY

    snapshot = agent_server.hub.nodes()[0]
    assert snapshot.node_id == agent_node.node_id
    # Facts arrive on the Hello, before any command is sent — which is what
    # lets the control plane describe a node it has never asked anything.
    assert snapshot.facts.hostname == "stub-node"
    assert snapshot.agent_version == __version__


async def test_the_welcome_carries_the_cluster_and_the_epoch(agent_server, agent_node):
    assert agent_node.welcome is not None
    assert agent_node.welcome.cluster_id == agent_server.hub.cluster_id
    assert agent_node.welcome.epoch == agent_server.hub.epoch


async def test_a_command_reaches_the_node_and_its_answer_comes_back(
    agent_server, agent_node
):
    facts = await ops(agent_server, agent_node).get_facts()
    assert facts.hostname == "stub-node"
    assert [c.WhichOneof("op") for c in agent_node.commands] == ["get_facts"]


async def test_every_operation_the_protocol_carries_has_a_method(agent_server):
    """The surface, checked by name, so adding one to the proto and not to
    ``NodeOperations`` fails here rather than at a call site."""
    for name in NODE_OPERATIONS:
        assert callable(getattr(NodeOperations, name))


async def test_configure_fabric_round_trips_through_the_agent(agent_server, join_agent):
    """The op carries the per-port config and the peers, and the FabricResult
    comes back with the port states and pings."""

    def answers_fabric(command: pb.Command) -> pb.CommandResult:
        assert command.WhichOneof("op") == "configure_fabric"
        req = command.configure_fabric
        ports = [
            pb.FabricPortState(
                netdev=i.netdev, cidr=i.cidr, address_ok=True, mtu=i.mtu, mtu_ok=True
            )
            for i in req.interfaces
        ]
        pings = [
            pb.FabricPing(netdev=p.netdev, address=p.address, reachable=True)
            for p in req.peers
        ]
        return pb.CommandResult(
            command_id=command.command_id,
            fabric=pb.FabricResult(ports=ports, pings=pings, steps=["applied"]),
        )

    node = await join_agent("spark-fabric", handler=answers_fabric)
    result = await ops(agent_server, node).configure_fabric(
        [("enp1s0f1np1", "spark-pulse-enp1s0f1np1", "192.168.177.11/24", 9000)],
        [("enp1s0f1np1", "192.168.177.12")],
    )
    assert [p.netdev for p in result.ports] == ["enp1s0f1np1"]
    assert result.ports[0].cidr == "192.168.177.11/24"
    assert result.ports[0].address_ok and result.ports[0].mtu_ok
    assert [(p.address, p.reachable) for p in result.pings] == [
        ("192.168.177.12", True)
    ]
    assert list(result.steps) == ["applied"]


async def test_install_bundle_round_trips_through_the_agent(agent_server, join_agent):
    """The op carries the tarball and dir name; the agent answers with the
    version it staged and that it is restarting."""

    def answers_install(command: pb.Command) -> pb.CommandResult:
        assert command.WhichOneof("op") == "install_bundle"
        req = command.install_bundle
        assert (
            req.tarball == b"BUNDLE"
            and req.dir_name == "1.26.0-abc"
            and req.version == "1.26.0"
        )
        return pb.CommandResult(
            command_id=command.command_id,
            bundle_installed=pb.BundleInstalled(
                version=req.version, path="/x/" + req.dir_name, restarting=True
            ),
        )

    node = await join_agent("spark-update", handler=answers_install)
    result = await ops(agent_server, node).install_bundle(
        b"BUNDLE", "1.26.0-abc", "1.26.0"
    )
    assert result.version == "1.26.0"
    assert result.restarting is True
    assert result.path.endswith("1.26.0-abc")


async def test_diagnose_round_trips_typed_reads_through_the_agent(
    agent_server, join_agent
):
    """The op names the reads and what they need; the agent answers with typed
    findings and reason codes, never a command line or its output."""

    def answers(command: pb.Command) -> pb.CommandResult:
        assert command.WhichOneof("op") == "diagnose"
        req = command.diagnose
        assert list(req.checks) == ["agent_disk", "clock"]
        assert req.tier == "full"
        finding = pb.CheckFinding(
            check="clock", kind="clock", status="ok", reason_code="read"
        )
        finding.readings.add(name="epoch_seconds", integer=1_700_000_000)
        return pb.CommandResult(
            command_id=command.command_id,
            diagnosis=pb.Diagnosis(findings=[finding]),
        )

    node = await join_agent("spark-diagnose", handler=answers)
    result = await ops(agent_server, node).diagnose(
        pb.Diagnose(tier="full", checks=["agent_disk", "clock"])
    )
    assert [f.check for f in result.findings] == ["clock"]
    assert result.findings[0].readings[0].integer == 1_700_000_000


# ── The three outcomes ──────────────────────────────────────────────────────


async def test_a_failure_on_the_node_is_definite_and_reachable(
    agent_server, join_agent
):
    """The node ran it and it failed. That is not the same as silence."""
    node = await join_agent(
        "spark-broken",
        handler=fails_with("RuntimeError", "docker daemon is not running"),
    )
    with pytest.raises(NodeOperationError) as caught:
        await ops(agent_server, node).list_images()

    assert caught.value.error_type == "RuntimeError"
    assert "daemon is not running" in caught.value.error_message
    # And the node is still there. A failed command is not a lost node.
    assert agent_server.hub.is_connected(node.node_id)


async def test_a_node_that_never_connects_is_unreachable(agent_server):
    """Not enrolled, or enrolled and never dialled: both are *unknown*."""
    service = NodeOperations(agent_server.hub, "a-node-that-never-showed-up", timeout=1)
    with pytest.raises(NodeUnreachable) as caught:
        await service.get_container_status("c1")
    assert caught.value.reason is UnreachableReason.NOT_CONNECTED
    assert agent_server.hub.liveness("a-node-that-never-showed-up") is Liveness.DEAD


async def test_an_enrolled_node_whose_agent_never_starts_is_unreachable(
    agent_server, join_agent
):
    node = await join_agent("spark-quiet", connect=False)
    # Enrolled — the ledger accepts it — but nothing is holding a stream.
    assert agent_server.ledger.authorize(node.node_id)
    with pytest.raises(NodeUnreachable):
        await NodeOperations(agent_server.hub, node.node_id, timeout=1).list_images()


async def test_a_disconnect_mid_operation_is_unknown_never_a_failure(
    agent_server, join_agent
):
    """The property the whole package exists for.

    The node is executing a command when its stream dies. The caller must
    learn that the outcome is *unknown* — the container may be running, may be
    half-created, may be nothing at all. Reporting a failure here is what
    releases a GPU that is still in use.
    """
    node = await join_agent("spark-slow", handler=never_answers)
    call = asyncio.ensure_future(
        NodeOperations(agent_server.hub, node.node_id, timeout=30).get_container_status(
            "c1"
        )
    )
    while not node.commands:
        await asyncio.sleep(0.01)

    await node.close()  # the node goes away mid-command

    with pytest.raises(NodeUnreachable) as caught:
        await call
    assert caught.value.reason is UnreachableReason.DISCONNECTED
    assert caught.value.node_id == node.node_id


async def test_a_deadline_makes_the_outcome_unknown_not_failed(
    agent_server, join_agent
):
    """A deadline bounds our waiting, not the node's working."""
    node = await join_agent("spark-late", handler=never_answers)
    with pytest.raises(NodeUnreachable) as caught:
        await NodeOperations(
            agent_server.hub, node.node_id, timeout=0.4
        ).get_container_status("c1")

    assert caught.value.reason is UnreachableReason.TIMED_OUT
    # Still connected: the node is busy, not gone.
    assert agent_server.hub.is_connected(node.node_id)


async def test_a_cancelled_command_is_sent_to_the_node(agent_server, join_agent):
    """A deadline cancels on the node too, or it goes on working for nobody."""
    node = await join_agent("spark-cancel", handler=never_answers)
    with pytest.raises(NodeUnreachable):
        await NodeOperations(
            agent_server.hub, node.node_id, timeout=0.3
        ).get_container_status("c1")

    for _ in range(100):
        if node.cancels:
            break
        await asyncio.sleep(0.01)
    assert node.cancels == [node.commands[0].command_id]


async def test_a_shutting_down_control_plane_reports_unknown_not_unavailable(
    agent_server, join_agent
):
    """A gracefully stopping gRPC server returns UNAVAILABLE, like a dead node.

    Which is why the hub resolves every waiter itself, explicitly, before the
    transport is touched — and why nothing anywhere reads a status to decide
    what happened to a command.
    """
    node = await join_agent("spark-bye", handler=never_answers)
    call = asyncio.ensure_future(
        NodeOperations(agent_server.hub, node.node_id, timeout=30).get_container_status(
            "c"
        )
    )
    while not node.commands:
        await asyncio.sleep(0.01)

    await agent_server.hub.shutdown()

    with pytest.raises(NodeUnreachable) as caught:
        await call
    assert caught.value.reason is UnreachableReason.SHUTTING_DOWN


async def test_no_result_ever_becomes_a_failure():
    """Stated once, directly: unreachable and failed are different types.

    A caller cannot accidentally handle one as the other, because catching
    NodeOperationError does not catch NodeUnreachable and neither is a
    subclass of the other.
    """
    assert not issubclass(NodeUnreachable, NodeOperationError)
    assert not issubclass(NodeOperationError, NodeUnreachable)


async def test_progress_is_delivered_but_is_never_an_outcome(agent_server, join_agent):
    """A pull reports as it goes; the command is finished only by its result."""
    seen: list[dict] = []
    finished = asyncio.Event()

    node = await join_agent("spark-pull", handler=never_answers)
    call = asyncio.ensure_future(
        NodeOperations(agent_server.hub, node.node_id, timeout=30).pull_image(
            "img:1", progress=lambda event: (seen.append(event), finished.set())[0]
        )
    )
    while not node.commands:
        await asyncio.sleep(0.01)
    command_id = node.commands[0].command_id
    node.report_progress(command_id, ref="img:1", status="Downloading", percent=42.0)
    await asyncio.wait_for(finished.wait(), 5)

    assert seen[0]["percent"] == 42.0
    assert not call.done(), "a progress event must not complete the command"

    result = pb.CommandResult(command_id=command_id)
    result.pull.CopyFrom(pb.PullOutcome(ref="img:1", percent=100.0))
    node.send(pb.AgentMessage(result=result))
    assert (await call)["percent"] == 100.0


# ── Identity ────────────────────────────────────────────────────────────────


async def test_a_certificate_is_entitled_to_exactly_one_node_id(
    agent_server, agent_node, join_agent
):
    """A valid certificate plus a different claimed id is refused.

    The heart of it: a compromised node must not be able to answer for its
    neighbour. Only a stub can attempt this — the agent claims the id in its
    own certificate because it has no other one to claim.
    """
    impostor = await join_agent(
        "spark-liar", claim_node_id=agent_node.node_id, connect=False
    )
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await impostor.connect(timeout=10)

    assert caught.value.code() is grpc.StatusCode.PERMISSION_DENIED
    assert impostor.node_id in caught.value.details()
    # And the node it tried to impersonate is untouched.
    assert agent_server.hub.connected() == [agent_node.node_id]


async def test_a_session_without_a_certificate_cannot_be_opened(agent_server):
    """The session listener requires mTLS at the transport, not in a handler."""
    credentials = grpc.ssl_channel_credentials(
        root_certificates=agent_server.trust_bundle_pem
    )
    async with grpc.aio.secure_channel(
        agent_server.session_target(), credentials
    ) as channel:
        call = pb_grpc.NodeSessionStub(channel).Session()
        # The TLS handshake itself fails — PEER_DID_NOT_RETURN_A_CERTIFICATE —
        # so this never reaches a handler and the failure surfaces on whichever
        # of write or read touches the socket first.
        with pytest.raises(grpc.aio.AioRpcError):
            await call.write(pb.AgentMessage(hello=pb.Hello(node_id="anyone")))
            await call.read()


async def test_a_denied_node_is_refused_on_its_next_connection(
    agent_server, join_agent
):
    """Revocation with no CRL and no OCSP: a row in the ledger."""
    node = await join_agent("spark-revoked")
    await node.close()
    agent_server.ledger.deny(node.node_id, "operator removed this node")

    again = agent_stub.AgentStub(node.identity, agent_server.session_target())
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await again.connect(timeout=10)
    assert caught.value.code() is grpc.StatusCode.PERMISSION_DENIED
    assert "operator removed" in caught.value.details()
    await again.close()


async def test_the_ledger_is_consulted_on_every_connection_not_just_the_first(
    agent_server, join_agent
):
    node = await join_agent("spark-later")
    assert agent_server.hub.is_connected(node.node_id)
    await node.close()

    agent_server.ledger.deny(node.node_id, "removed between sessions")
    again = agent_stub.AgentStub(node.identity, agent_server.session_target())
    with pytest.raises(grpc.aio.AioRpcError):
        await again.connect(timeout=10)
    await again.close()


# ── Enrolment ───────────────────────────────────────────────────────────────


async def test_token_reuse_is_refused_over_the_wire(agent_server, tmp_path):
    token = agent_server.mint_token("spark-twice")
    await agent_stub.enroll(
        agent_server, "spark-twice", tmp_path / "first", token=token
    )
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await agent_stub.enroll(
            agent_server, "spark-twice", tmp_path / "second", token=token
        )
    assert caught.value.code() is grpc.StatusCode.PERMISSION_DENIED
    assert "already used" in caught.value.details()


async def test_an_expired_token_is_refused_over_the_wire(agent_server, tmp_path):
    token = agent_server.ledger.mint_token("spark-late", ttl=-1)
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await agent_stub.enroll(
            agent_server, "spark-late", tmp_path / "late", token=token
        )
    assert caught.value.code() is grpc.StatusCode.PERMISSION_DENIED
    assert "expired" in caught.value.details()


async def test_a_token_is_scoped_to_one_node_and_mints_its_uuid(agent_server, tmp_path):
    a = await agent_stub.enroll(agent_server, "spark-a", tmp_path / "a")
    b = await agent_stub.enroll(agent_server, "spark-a", tmp_path / "b")
    # Same requested name, two identities. The name is a label; the uuid is
    # the identity, and the server minted it.
    assert a.node_id != b.node_id
    assert a.spiffe_id == f"spiffe://spark-pulse/node/{a.node_id}"


async def test_enrolling_against_a_mismatched_pin_is_refused(agent_server, tmp_path):
    with pytest.raises(RuntimeError, match="does not match the pin"):
        await agent_stub.enroll(
            agent_server, "spark-a", tmp_path / "a", pin="not-the-pin"
        )


async def test_renewal_happens_over_the_authenticated_channel(agent_server, agent_node):
    """A node with a certificate needs no token to get another."""
    identity = agent_node.identity
    before = identity.certificate_pem
    credentials = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    pair = ident.build_csr()
    async with grpc.aio.secure_channel(
        agent_server.session_target(), credentials
    ) as channel:
        issued = await pb_grpc.EnrollmentStub(channel).Renew(
            pb.RenewRequest(csr_pem=pair.csr_pem)
        )
    assert issued.node_id == agent_node.node_id
    assert issued.certificate_pem != before
    assert issued.trust_bundle_spki == agent_server.trust_bundle_pin


async def test_renewal_without_a_certificate_is_refused(agent_server):
    pair = ident.build_csr()
    credentials = grpc.ssl_channel_credentials(
        root_certificates=agent_server.trust_bundle_pem
    )
    async with grpc.aio.secure_channel(
        agent_server.enrollment_target(), credentials
    ) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=pair.csr_pem)
            )
    assert caught.value.code() is grpc.StatusCode.UNAUTHENTICATED


# ── Reconnection ────────────────────────────────────────────────────────────


async def test_a_node_that_reconnects_replaces_its_own_connection(
    agent_server, join_agent
):
    """A network blip must not leave two connections claiming one node."""
    node = await join_agent("spark-flappy")
    first = agent_server.hub.get(node.node_id)
    await node.close()

    again = agent_stub.AgentStub(node.identity, agent_server.session_target())
    await again.connect(timeout=10)
    try:
        assert agent_server.hub.connected() == [node.node_id]
        assert agent_server.hub.get(node.node_id) is not first
        # And it serves again.
        assert (await ops(agent_server, again).get_facts()).hostname == "stub-node"
    finally:
        await again.close()


# ── Fencing, as the stub mirrors the agent's rules ──────────────────────────


async def test_a_node_that_knows_a_newer_epoch_raises_the_term_and_attaches(
    agent_server, join_agent
):
    """A fresh or restored database converges on what an accepted node holds."""
    hub = agent_server.hub
    higher = hub.epoch + 10
    node = await join_agent("ahead", known_epoch=higher, connect=False)
    await node.connect()
    assert hub.epoch == higher + 1
    assert hub.is_connected(node.node_id)
    # The Welcome carries the raised term, so the node accepts it and commands
    # sent now carry it too.
    assert node.epoch == hub.epoch
    assert control_state.current_term() >= hub.epoch
    assert (await ops(agent_server, node).get_facts()).hostname == "stub-node"


async def test_a_floor_above_the_cap_is_refused_and_logged(
    agent_server, join_agent, caplog
):
    hub = agent_server.hub
    before = hub.epoch
    node = await join_agent(
        "hostile", known_epoch=before + control_state.MAX_TERM_JUMP + 1, connect=False
    )
    with caplog.at_level("ERROR"):
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await node.connect()
    assert refused.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "spark-pulse-agent --reset-epoch" in refused.value.details()
    assert hub.epoch == before
    assert not hub.is_connected(node.node_id)
    assert node.node_id in hub.epoch_refusals
    assert "refusing agent" in caplog.text


async def test_a_floor_from_a_node_the_ledger_has_not_accepted_is_ignored(
    agent_server, join_agent
):
    hub = agent_server.hub
    before = hub.epoch
    node = await join_agent("denied-ahead", connect=False)
    agent_server.ledger.deny(node.node_id, "operator removed this node")
    node.epoch = before + 50
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        await node.connect()
    assert refused.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert hub.epoch == before


async def test_a_non_accepted_node_ahead_of_the_hub_is_refused_up_front(
    agent_server, join_agent, monkeypatch
):
    """Even if authorisation let it through, it is never attached nor a floor."""
    from spark_pulse.agent.enrollment import IdentityVerdict

    hub = agent_server.hub
    before = hub.epoch
    node = await join_agent("unaccepted", connect=False)
    agent_server.ledger.deny(node.node_id, "operator removed this node")
    monkeypatch.setattr(
        agent_server.ledger, "authorize", lambda *a, **k: IdentityVerdict(True)
    )
    node.epoch = before + 5
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        await node.connect()
    assert refused.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "spark-pulse-agent --reset-epoch" in refused.value.details()
    assert hub.epoch == before
    assert not hub.is_connected(node.node_id)


async def test_repeated_dials_do_not_ratchet_the_term(agent_server, join_agent):
    hub = agent_server.hub
    node = await join_agent("ratchet", known_epoch=hub.epoch + 3, connect=False)
    await node.connect()
    raised = hub.epoch
    await node.close()
    # The same node claims a still higher epoch: the term is not raised again.
    node.epoch = raised + 7
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        await node.connect()
    assert refused.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert hub.epoch == raised


async def test_the_term_is_raised_while_it_is_held(agent_server, join_agent):
    """A higher known_epoch after the term was chosen moves it, live."""
    hub = agent_server.hub
    first = await join_agent("first")
    assert first.epoch == hub.epoch
    before = hub.epoch
    second = await join_agent("second", known_epoch=before + 5, connect=False)
    await second.connect()
    assert hub.epoch == before + 6
    assert second.epoch == hub.epoch
    # Commands to the first node now carry the new term, which it accepts.
    assert (await ops(agent_server, first).get_facts()).hostname == "stub-node"
    assert first.epoch == hub.epoch


async def test_a_command_with_the_older_epoch_is_refused_by_the_node(
    agent_server, join_agent
):
    node = await join_agent("stale")
    older = agent_server.hub.epoch - 1
    result = await agent_server.hub.call(
        node.node_id,
        pb.Command(command_id="old-1", epoch=older, get_facts=pb.GetFacts()),
        timeout=10,
    )
    assert result.failure.type == "StaleEpochError"


async def test_epoch_zero_is_refused_once_an_epoch_is_known(agent_server, join_agent):
    node = await join_agent("zero")
    assert node.epoch == agent_server.hub.epoch
    result = await agent_server.hub.call(
        node.node_id,
        pb.Command(command_id="zero-1", epoch=0, get_facts=pb.GetFacts()),
        timeout=10,
    )
    assert result.WhichOneof("outcome") == "failure"
    assert result.failure.type == "StaleEpochError"


async def test_a_hub_epoch_below_one_is_refused():
    from spark_pulse.agent.hub import AgentHub

    with pytest.raises(ValueError):
        AgentHub(cluster_id="t", epoch=0)


async def test_a_cancel_carries_the_epoch_and_a_stale_one_is_ignored(
    agent_server, agent_node
):
    hub = agent_server.hub
    hub.cancel_command(agent_node.node_id, "current")
    hub._connections[agent_node.node_id].cancel_command("stale", hub.epoch - 1)
    for _ in range(100):
        if agent_node.cancels:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    assert agent_node.cancels == ["current"]


# ── The persisted term and cluster id ───────────────────────────────────────


def test_the_term_persists_across_hubs_and_never_goes_down():
    from spark_pulse.agent.hub import AgentHub

    seen = [AgentHub(cluster_id="t").epoch for _ in range(10)]
    assert seen == sorted(set(seen)), "strictly increasing across 10 starts"
    assert seen[0] >= 1
    assert control_state.current_term() == seen[-1]


def test_the_cluster_id_follows_the_ca_not_the_database(tmp_path):
    from spark_pulse import db

    ca = ident.CertificateAuthority.load_or_create(tmp_path / "ca")
    first = ca.cluster_id
    assert first == ident.cluster_id_of(ca.trust_bundle_pem)
    # A database reset changes nothing about it, nor does reloading the CA.
    with db.session_scope() as session:
        session.query(db.Meta).delete()
    again = ident.CertificateAuthority.load_or_create(tmp_path / "ca")
    assert again.cluster_id == first
    # A new CA is a new cluster.
    other = ident.CertificateAuthority.load_or_create(tmp_path / "other-ca")
    assert other.cluster_id != first


def test_a_damaged_term_is_an_error_not_a_reset(caplog):
    from spark_pulse import db

    for bad in ("garbage", "-3"):
        with db.session_scope() as session:
            session.query(db.Meta).filter_by(key=control_state.TERM_KEY).delete()
            session.add(db.Meta(key=control_state.TERM_KEY, value=bad))
        with pytest.raises(control_state.TermCorrupt):
            control_state.next_term()
        with pytest.raises(control_state.TermCorrupt):
            control_state.current_term()
    assert "not a term" in caplog.text


def test_only_a_busy_database_is_retried_and_the_cause_is_chained(monkeypatch):
    from sqlalchemy.exc import OperationalError

    calls = []

    def scope():
        calls.append(1)
        raise OperationalError("stmt", {}, Exception("no such table: meta"))

    monkeypatch.setattr(control_state.db, "session_scope", scope)
    with pytest.raises(OperationalError):
        control_state.next_term()
    assert len(calls) == 1, "not a lock or busy condition: no retry"

    calls.clear()
    monkeypatch.setattr(control_state, "_pause", lambda attempt: None)

    def busy():
        calls.append(1)
        raise OperationalError("stmt", {}, Exception("database is locked"))

    monkeypatch.setattr(control_state.db, "session_scope", busy)
    with pytest.raises(RuntimeError) as failed:
        control_state.next_term()
    assert len(calls) == control_state._ATTEMPTS
    assert isinstance(failed.value.__cause__, OperationalError)


def test_concurrent_construction_yields_distinct_terms():
    import threading

    from spark_pulse.agent.hub import AgentHub

    AgentHub(cluster_id="t")  # settle the row so the race is over the update
    terms: list[int] = []
    errors: list[BaseException] = []

    def build():
        try:
            terms.append(AgentHub(cluster_id="t").epoch)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=build) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len(set(terms)) == len(terms) == 8


def test_the_floor_lifts_the_next_term_and_the_cap_refuses():
    first = control_state.next_term()
    assert control_state.next_term(first + 100) == first + 101
    # A floor below the stored term changes nothing about monotonicity.
    assert control_state.next_term(1) == first + 102
    current = control_state.current_term()
    with pytest.raises(control_state.TermFloorRefused):
        control_state.next_term(current + control_state.MAX_TERM_JUMP + 1)
    assert control_state.current_term() == current
    # Exactly at the cap is allowed.
    assert (
        control_state.next_term(current + control_state.MAX_TERM_JUMP)
        == current + control_state.MAX_TERM_JUMP + 1
    )


async def test_a_term_that_cannot_be_written_asks_the_node_to_retry(
    agent_server, join_agent, monkeypatch
):
    def broken(floor=0, base=0):
        raise RuntimeError("the database is gone")

    monkeypatch.setattr(control_state, "next_term", broken)
    hub = agent_server.hub
    node = await join_agent("unwritable", known_epoch=hub.epoch + 2, connect=False)
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        await node.connect()
    assert refused.value.code() == grpc.StatusCode.UNAVAILABLE
    assert not hub.is_connected(node.node_id)


def test_the_cluster_id_matches_the_shared_fixture_the_agent_checks():
    """The Rust agent derives the same id from the same CA (its own test)."""
    from pathlib import Path

    fixtures = Path(__file__).parent / "fixtures"
    pem = (fixtures / "cluster_ca.pem").read_bytes()
    expected = (fixtures / "cluster_ca.id").read_text().strip()
    assert ident.cluster_id_of(pem) == expected


def test_a_damaged_term_is_logged_at_a_throttled_rate(caplog, monkeypatch):
    monkeypatch.setattr(control_state, "_last_corrupt_log", float("-inf"))
    with caplog.at_level("ERROR"):
        for _ in range(3):
            with pytest.raises(control_state.TermCorrupt):
                control_state._parse("nonsense")
    assert caplog.text.count("not a term") == 1


def test_an_added_certificate_does_not_change_the_cluster_id():
    from pathlib import Path

    fixtures = Path(__file__).parent / "fixtures"
    bundle = (fixtures / "cluster_ca_bundle.pem").read_bytes()
    assert len(bundle.split(b"BEGIN CERTIFICATE")) == 3, "a two-certificate bundle"
    expected = (fixtures / "cluster_ca.id").read_text().strip()
    assert ident.cluster_id_of(bundle) == expected


def test_a_hub_for_another_cluster_is_refused_by_the_server(tmp_path):
    from spark_pulse.agent.hub import AgentHub
    from spark_pulse.agent.server import ControlPlaneServer

    with pytest.raises(ValueError) as refused:
        ControlPlaneServer(
            directory=tmp_path, hub=AgentHub(cluster_id="elsewhere", epoch=1)
        )
    assert "elsewhere" in str(refused.value)


def test_the_cap_is_measured_from_the_term_the_hub_holds():
    from spark_pulse.agent.hub import AgentHub

    hub = AgentHub(cluster_id="t", epoch=control_state.MAX_TERM_JUMP * 3)
    # Stored term is 0; relative to it this floor is over the cap, but relative
    # to the held term it is a small step.
    raised = hub.raise_term(hub.epoch + 5, "n1")
    assert raised == control_state.MAX_TERM_JUMP * 3 + 6


async def test_a_successful_raise_clears_the_write_failure(agent_server, join_agent):
    hub = agent_server.hub
    node = await join_agent("recovers", known_epoch=hub.epoch + 2, connect=False)
    hub.term_write_failures.add(node.node_id)
    await node.connect()
    assert node.node_id not in hub.term_write_failures


async def test_a_damaged_term_disables_the_agent_layer_but_the_app_starts(
    monkeypatch,
):
    from fastapi.testclient import TestClient

    from spark_pulse import db
    from spark_pulse.app import create_app

    with db.session_scope() as session:
        session.add(db.Meta(key=control_state.TERM_KEY, value="garbage"))
    with TestClient(create_app()) as client:
        body = client.get("/api/config").json()
    assert body["agent_layer"]["available"] is False
    assert "control.term" in body["agent_layer"]["error"]


# ── Several control planes (#281) ───────────────────────────────────────────


async def _standby(agent_server, tmp_path, leader_check):
    """A second control plane on the same CA and ledger, answering as a standby."""
    from spark_pulse.agent.hub import AgentHub
    from spark_pulse.agent.server import ControlPlaneServer

    server = ControlPlaneServer(
        ca=agent_server.ca,
        ledger=agent_server.ledger,
        directory=tmp_path / "standby",
        host="127.0.0.1",
        session_port=0,
        enrollment_port=0,
        hub=AgentHub(cluster_id=agent_server.ca.cluster_id, epoch=3),
        leader_check=leader_check,
    )
    await server.start()
    return server


async def test_the_welcome_carries_every_replicas_address(agent_server, join_agent):
    agent_server.endpoints = lambda: ["a:8110", "b:8110"]
    node = await join_agent("spark-a")
    assert list(node.welcome.endpoints) == ["a:8110", "b:8110"]


async def test_a_single_control_plane_sends_no_not_leader(agent_node):
    assert agent_node.hints == []
    assert list(agent_node.welcome.endpoints) == []


async def test_a_standby_answers_the_session_with_not_leader_and_the_term(
    agent_server, join_agent, tmp_path
):
    from spark_pulse.agent.leadership import NotLeaderInfo

    node = await join_agent("spark-a", connect=False)
    info = NotLeaderInfo(leader="", endpoints=("x:1",), term=7)
    standby = await _standby(agent_server, tmp_path, lambda: info)
    try:
        node.endpoints = [standby.session_target()]
        node.target = node.endpoints[0]
        with pytest.raises(agent_stub.NotLeaderError) as caught:
            await node.connect()
        hint = caught.value.hint
        assert hint.leader == ""
        assert list(hint.endpoints) == ["x:1"]
        assert hint.term == 7
        assert standby.hub.liveness(node.node_id) is not Liveness.HEALTHY
    finally:
        await standby.stop(grace=0)


async def test_a_node_dials_the_hinted_leader_after_a_standby(
    agent_server, join_agent, tmp_path
):
    from spark_pulse.agent.leadership import NotLeaderInfo

    node = await join_agent("spark-a", connect=False)
    info = NotLeaderInfo(leader=agent_server.session_target(), term=3)
    standby = await _standby(agent_server, tmp_path, lambda: info)
    try:
        node.endpoints = [standby.session_target()]
        await node.connect()
        # The leader was reached by the hint, and is listed only now.
        assert node.last_good == agent_server.session_target()
        assert agent_server.session_target() in node.endpoints
        assert len(node.hints) == 1
        assert agent_server.hub.liveness(node.node_id) is Liveness.HEALTHY
    finally:
        await standby.stop(grace=0)


async def test_a_hint_older_than_the_term_the_node_holds_is_dropped(
    agent_server, join_agent, tmp_path
):
    from spark_pulse.agent.leadership import NotLeaderInfo

    node = await join_agent("spark-a", connect=False)
    node.epoch = 9
    info = NotLeaderInfo(leader=agent_server.session_target(), term=2)
    standby = await _standby(agent_server, tmp_path, lambda: info)
    try:
        node.endpoints = [standby.session_target(), "127.0.0.1:1"]
        with pytest.raises((agent_stub.NotLeaderError, grpc.aio.AioRpcError, OSError)):
            await node.connect(timeout=2)
        assert node.last_good is None
        assert agent_server.session_target() not in node.endpoints
    finally:
        await standby.stop(grace=0)


async def test_enroll_and_renew_against_a_standby_answer_not_leader(
    agent_server, agent_node, tmp_path
):
    from spark_pulse.agent.leadership import (
        ENDPOINTS_METADATA,
        LEADER_METADATA,
        NOT_LEADER_DETAIL,
        TERM_METADATA,
        NotLeaderInfo,
    )

    info = NotLeaderInfo(leader="leader:8110", endpoints=("a:1", "b:2"), term=4)
    standby = await _standby(agent_server, tmp_path, lambda: info)
    try:
        # Enroll: no certificate, the bootstrap listener.
        pair = ident.build_csr()
        token = agent_server.mint_token("spark-new")
        creds = grpc.ssl_channel_credentials(
            root_certificates=agent_server.trust_bundle_pem
        )
        async with grpc.aio.secure_channel(
            standby.enrollment_target(), creds
        ) as channel:
            with pytest.raises(grpc.aio.AioRpcError) as caught:
                await pb_grpc.EnrollmentStub(channel).Enroll(
                    pb.EnrollRequest(token=token, csr_pem=pair.csr_pem)
                )
        error = caught.value
        assert error.code() is grpc.StatusCode.FAILED_PRECONDITION
        assert error.details() == NOT_LEADER_DETAIL
        trailers = dict(error.trailing_metadata())
        assert trailers[LEADER_METADATA] == "leader:8110"
        assert trailers[ENDPOINTS_METADATA] == "a:1,b:2"
        assert trailers[TERM_METADATA] == "4"
        # The token was not spent by the refusal.
        assert agent_server.ledger.redeem_token(token)

        # Renew: the authenticated listener.
        identity = agent_node.identity
        creds = grpc.ssl_channel_credentials(
            root_certificates=identity.trust_bundle_pem,
            private_key=identity.key_pem,
            certificate_chain=identity.certificate_pem,
        )
        async with grpc.aio.secure_channel(standby.session_target(), creds) as channel:
            with pytest.raises(grpc.aio.AioRpcError) as caught:
                await pb_grpc.EnrollmentStub(channel).Renew(
                    pb.RenewRequest(csr_pem=pair.csr_pem)
                )
        assert caught.value.details() == NOT_LEADER_DETAIL
    finally:
        await standby.stop(grace=0)


async def test_a_standby_authenticates_the_hello_before_saying_not_leader(
    agent_server, join_agent, tmp_path
):
    from spark_pulse.agent.leadership import NotLeaderInfo

    node = await join_agent("spark-a", connect=False, claim_node_id="someone-else")
    standby = await _standby(
        agent_server, tmp_path, lambda: NotLeaderInfo(leader="x:1", term=1)
    )
    try:
        node.endpoints = [standby.session_target()]
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await node.connect()
        assert caught.value.code() is grpc.StatusCode.PERMISSION_DENIED
        assert node.hints == []
    finally:
        await standby.stop(grace=0)


async def test_a_standby_refuses_a_denied_node_instead_of_hinting(
    agent_server, join_agent, tmp_path
):
    from spark_pulse.agent.leadership import NotLeaderInfo

    node = await join_agent("spark-a", connect=False)
    agent_server.ledger.deny(node.node_id, "test")
    standby = await _standby(
        agent_server, tmp_path, lambda: NotLeaderInfo(leader="x:1", term=1)
    )
    try:
        node.endpoints = [standby.session_target()]
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await node.connect()
        assert caught.value.code() is grpc.StatusCode.PERMISSION_DENIED
    finally:
        await standby.stop(grace=0)


async def test_a_database_failure_recording_an_issuance_is_not_a_bad_csr(
    agent_server, agent_node, monkeypatch
):
    from spark_pulse.agent import servicer

    monkeypatch.setattr(servicer, "RECORD_BACKOFF", 0)

    def broken(issued, node_id):
        raise RuntimeError("database is down")

    agent_server.ca.recorder = broken
    identity = agent_node.identity
    creds = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    pair = ident.build_csr()
    async with grpc.aio.secure_channel(agent_server.session_target(), creds) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=pair.csr_pem)
            )
    assert caught.value.code() is grpc.StatusCode.UNAVAILABLE
    assert "bad CSR" not in caught.value.details()

    # Enrolment: the same refusal, and the node stays in the ledger.
    node_id = "enrol-me"
    token = agent_server.mint_token("spark-new", node_id=node_id)
    creds = grpc.ssl_channel_credentials(
        root_certificates=agent_server.trust_bundle_pem
    )
    async with grpc.aio.secure_channel(
        agent_server.enrollment_target(), creds
    ) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await pb_grpc.EnrollmentStub(channel).Enroll(
                pb.EnrollRequest(token=token, csr_pem=pair.csr_pem)
            )
    assert caught.value.code() is grpc.StatusCode.UNAVAILABLE
    assert "bad CSR" not in caught.value.details()

    # The token was not spent by the failure: the same one enrols once the
    # database is back.
    agent_server.ca.recorder = None
    async with grpc.aio.secure_channel(
        agent_server.enrollment_target(), creds
    ) as channel:
        issued = await pb_grpc.EnrollmentStub(channel).Enroll(
            pb.EnrollRequest(token=token, csr_pem=pair.csr_pem)
        )
    assert issued.node_id == node_id
    assert agent_server.ledger.get(node_id) is not None


async def test_an_internal_failure_is_not_reported_as_a_bad_csr(
    agent_server, agent_node, monkeypatch
):
    def broken(*args, **kwargs):
        raise RuntimeError("the signer fell over")

    monkeypatch.setattr(agent_server.ca, "issue_node_certificate", broken)
    identity = agent_node.identity
    creds = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    pair = ident.build_csr()
    async with grpc.aio.secure_channel(agent_server.session_target(), creds) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=pair.csr_pem)
            )
        assert caught.value.code() is grpc.StatusCode.UNAVAILABLE
        assert "bad CSR" not in caught.value.details()


async def test_an_unparseable_csr_is_a_bad_csr(agent_server, agent_node):
    identity = agent_node.identity
    creds = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    async with grpc.aio.secure_channel(agent_server.session_target(), creds) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=b"not a csr")
            )
    assert caught.value.code() is grpc.StatusCode.INVALID_ARGUMENT
    assert "bad CSR" in caught.value.details()


async def test_a_csr_with_an_unsupported_key_is_invalid_not_internal(
    agent_server, agent_node, monkeypatch
):
    from cryptography.exceptions import UnsupportedAlgorithm

    def unsupported(*args, **kwargs):
        raise UnsupportedAlgorithm("no such key type")

    monkeypatch.setattr(agent_server.ca, "issue_node_certificate", unsupported)
    identity = agent_node.identity
    creds = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    pair = ident.build_csr()
    async with grpc.aio.secure_channel(agent_server.session_target(), creds) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=pair.csr_pem)
            )
    assert caught.value.code() is grpc.StatusCode.INVALID_ARGUMENT


async def test_recording_does_not_sleep_after_the_last_attempt(monkeypatch):
    from spark_pulse.agent import servicer

    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    class Ca:
        def record(self, issued, node_id):
            raise RuntimeError("down")

    class Context:
        def set_trailing_metadata(self, metadata):
            pass

        async def abort(self, code, details):
            raise grpc.RpcError()

    monkeypatch.setattr(servicer.asyncio, "sleep", fake_sleep)
    instance = servicer.EnrollmentServicer.__new__(servicer.EnrollmentServicer)
    instance.ca = Ca()
    with pytest.raises(grpc.RpcError):
        await instance._record(None, "n", Context())
    assert len(sleeps) == servicer.RECORD_ATTEMPTS - 1


async def test_a_ca_failure_on_enrol_refunds_the_token_with_unavailable(
    agent_server, monkeypatch
):
    real = agent_server.ca.issue_node_certificate
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the signer fell over")
        return real(*args, **kwargs)

    monkeypatch.setattr(agent_server.ca, "issue_node_certificate", flaky)
    pair = ident.build_csr()
    node_id = "refund-me"
    token = agent_server.mint_token("spark-new", node_id=node_id)
    creds = grpc.ssl_channel_credentials(
        root_certificates=agent_server.trust_bundle_pem
    )
    async with grpc.aio.secure_channel(
        agent_server.enrollment_target(), creds
    ) as channel:
        stub = pb_grpc.EnrollmentStub(channel)
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await stub.Enroll(pb.EnrollRequest(token=token, csr_pem=pair.csr_pem))
        assert caught.value.code() is grpc.StatusCode.UNAVAILABLE
        issued = await stub.Enroll(pb.EnrollRequest(token=token, csr_pem=pair.csr_pem))
    assert issued.node_id == node_id


async def test_a_refunded_failure_is_marked_in_the_trailing_metadata(
    agent_server, monkeypatch
):
    from spark_pulse.agent.leadership import REFUNDED_METADATA

    monkeypatch.setattr(
        agent_server.ca,
        "issue_node_certificate",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("signer down")),
    )
    token = agent_server.mint_token("spark-new")
    creds = grpc.ssl_channel_credentials(
        root_certificates=agent_server.trust_bundle_pem
    )
    async with grpc.aio.secure_channel(
        agent_server.enrollment_target(), creds
    ) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await pb_grpc.EnrollmentStub(channel).Enroll(
                pb.EnrollRequest(token=token, csr_pem=ident.build_csr().csr_pem)
            )
    assert caught.value.code() is grpc.StatusCode.UNAVAILABLE
    assert dict(caught.value.trailing_metadata())[REFUNDED_METADATA] == "1"


async def test_a_lease_that_cannot_answer_is_unavailable_not_a_verdict(
    agent_server, join_agent, tmp_path
):
    node = await join_agent("spark-a", connect=False)

    def broken():
        raise RuntimeError("the lease row is unreadable")

    standby = await _standby(agent_server, tmp_path, broken)
    try:
        node.endpoints = [standby.session_target()]
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await node.connect()
        assert caught.value.code() is grpc.StatusCode.UNAVAILABLE
        assert "leadership unknown" in caught.value.details()
    finally:
        await standby.stop(grace=0)


async def _raising_term_server(agent_server, tmp_path, source, leader_check=None):
    from spark_pulse.agent.hub import AgentHub
    from spark_pulse.agent.server import ControlPlaneServer

    server = ControlPlaneServer(
        ca=agent_server.ca,
        ledger=agent_server.ledger,
        directory=tmp_path / "raising",
        host="127.0.0.1",
        session_port=0,
        enrollment_port=0,
        hub=AgentHub(
            cluster_id=agent_server.ca.cluster_id, epoch=3, term_source=source
        ),
        leader_check=leader_check,
    )
    await server.start()
    return server


async def test_a_raise_refused_by_a_lost_lease_answers_the_standby_hint(
    agent_server, join_agent, tmp_path
):
    from spark_pulse.agent.leadership import NotLeaderInfo
    from spark_pulse.tools.leadership import NotLeader

    node = await join_agent("lost-lease", known_epoch=9, connect=False)
    answers = iter([None, NotLeaderInfo(leader="x:1", endpoints=("x:1",), term=4)])

    def source(floor):
        raise NotLeader("the lease was lost while raising the term")

    server = await _raising_term_server(
        agent_server, tmp_path, source, lambda: next(answers, None)
    )
    try:
        node.endpoints = [server.session_target()]
        with pytest.raises(agent_stub.NotLeaderError):
            await node.connect()
        assert node.hints and node.hints[0].leader == "x:1"
        assert server.hub.epoch == 3
    finally:
        await server.stop(grace=0)


async def test_a_database_error_while_raising_is_a_retryable_refusal(
    agent_server, join_agent, tmp_path
):
    import grpc
    from sqlalchemy.exc import OperationalError

    node = await join_agent("db-down", known_epoch=9, connect=False)

    def source(floor):
        raise OperationalError("UPDATE", {}, Exception("connection reset"))

    server = await _raising_term_server(agent_server, tmp_path, source)
    try:
        node.endpoints = [server.session_target()]
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await node.connect()
        assert refused.value.code() == grpc.StatusCode.UNAVAILABLE
        assert server.hub.epoch == 3
    finally:
        await server.stop(grace=0)


async def test_a_probe_on_a_standby_gets_the_not_leader_answer(
    agent_server, join_agent, tmp_path
):
    from spark_pulse.agent.leadership import NotLeaderInfo

    node = await join_agent("spark-a", connect=False)
    node.probe = True
    info = NotLeaderInfo(leader="", endpoints=("x:1",), term=7)
    standby = await _standby(agent_server, tmp_path, lambda: info)
    try:
        node.endpoints = [standby.session_target()]
        node.target = node.endpoints[0]
        with pytest.raises(agent_stub.NotLeaderError):
            await node.connect()
    finally:
        await standby.stop(grace=0)


async def test_a_probe_leaves_the_live_session_attached(agent_server, join_agent):
    node = await join_agent("spark-a")
    held = agent_server.hub.get(node.node_id)
    probe = agent_stub.AgentStub(
        node.identity, agent_server.session_target(), probe=True
    )
    try:
        await probe.connect()
        assert probe.welcome is not None
    finally:
        await probe.close()
    assert agent_server.hub.is_connected(node.node_id)
    assert agent_server.hub.get(node.node_id) is held
