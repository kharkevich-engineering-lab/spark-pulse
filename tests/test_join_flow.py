"""Joining a node without SSH: tokens, the awaiting state and the routes (#282).

The wire half runs the real servicer against the stub counterparty; the router
half runs the real routes against the simulated registry. Both read the one
rule the issue states: a join token is a credential (hashed, single use, short
lived, shown once), and enrolling with one is not being admitted.
"""

from __future__ import annotations

import asyncio
import subprocess
import os
import shlex
import time

import grpc
import httpx
import pytest

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import agent_pb2_grpc as pb_grpc
from spark_pulse.agent import join
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.enrollment import NodeState
from spark_pulse.agent.runtime import ControlPlaneRuntime
from spark_pulse.app import create_app
from spark_pulse.mock import agent_node as stub
from spark_pulse.mock import node_registry as mock_registry

pytestmark = pytest.mark.asyncio

CONTROL_ID = "c0ntr01plane00000000000000000001"
SEEDED = {CONTROL_ID, "9f3c1a2b4d5e6f708192a3b4c5d6e7f8"}


@pytest.fixture(autouse=True)
def clean_registry():
    mock_registry.reset()
    yield
    mock_registry.reset()


@pytest.fixture
async def running(agent_server, monkeypatch):
    from spark_pulse.agent.server import ControlPlaneServer

    monkeypatch.setattr(
        join, "bundle_hashes", lambda: {"aarch64-unknown-linux-musl": "ab" * 32}
    )
    monkeypatch.setattr(
        join, "binary_hashes", lambda: {"aarch64-unknown-linux-musl": "cd" * 32}
    )
    real_names = ControlPlaneServer.names
    monkeypatch.setattr(
        ControlPlaneServer,
        "names",
        property(lambda self: [*real_names.fget(self), "10.9.8.7", "fd00::5"]),
    )
    mock_registry.update_node(CONTROL_ID, address="10.9.8.7")
    runtime = ControlPlaneRuntime(agent_server, asyncio.get_running_loop())
    with agent_runtime.use(runtime):
        yield runtime


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def join_token(server, name="lab-1", **kwargs) -> str:
    secret = server.mint_token(name, join=True, **kwargs)
    return join.format_token(server.trust_bundle_pin, secret)


async def join_node(server, tmp_path, token, name="lab-1"):
    return await stub.enroll_at(
        server.enrollment_target(),
        token,
        trust_bundle_pem=server.trust_bundle_pem,
        trust_bundle_pin=server.trust_bundle_pin,
        directory=tmp_path / f"identity-{name}",
        name=name,
    )


# ── The token ────────────────────────────────────────────────────────────────


def test_a_token_carries_its_pin_and_parses_back():
    token = join.format_token("abc+/=", "s3cret_-x")
    assert token == "sp-join-v1.abc+/=.s3cret_-x"
    assert join.parse_token(token) == ("abc+/=", "s3cret_-x")
    # A legacy token (the SSH installer's) is not a join token.
    assert join.parse_token("plainsecret") is None
    assert join.parse_token("sp-join-v1..x") is None
    assert join.parse_token("sp-join-v2.a.b") is None


def test_a_peer_string_gives_an_address():
    assert join.peer_address("ipv4:10.0.0.5:4242") == "10.0.0.5"
    assert join.peer_address("ipv6:[fe80::1]:4242") == "fe80::1"
    assert join.peer_address("ipv6:%5Bfe80::1%5D:4242") == "fe80::1"
    assert join.peer_address("unix:/x") == ""
    assert join.peer_address("") == ""


# ── The wire ─────────────────────────────────────────────────────────────────


async def test_a_join_token_lands_awaiting_and_the_session_is_refused_until_admitted(
    agent_server, tmp_path
):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    entry = agent_server.ledger.get(identity.node_id)
    assert entry.state == NodeState.AWAITING_APPROVAL.value
    # The identity exists (the ledger binds a fingerprint to it) ...
    assert entry.public_key_fingerprint
    # ... and the registry row was made at redemption, awaiting.
    row = mock_registry.get_node(identity.node_id)
    assert row is not None and row.state == "awaiting_approval"

    node = stub.AgentStub(identity, agent_server.session_target())
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        await node.connect()
    assert refused.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "awaiting approval" in refused.value.details()
    assert agent_server.hub.get(identity.node_id) is None

    agent_server.ledger.admit(identity.node_id)
    try:
        await node.connect()
        assert agent_server.hub.get(identity.node_id) is not None
    finally:
        await node.close()


async def test_a_preapproved_token_lands_accepted(agent_server, tmp_path):
    token = join_token(agent_server, preapproved=True)
    identity = await join_node(agent_server, tmp_path, token)
    assert agent_server.ledger.get(identity.node_id).state == NodeState.ACCEPTED.value
    node = stub.AgentStub(identity, agent_server.session_target())
    try:
        await node.connect()
    finally:
        await node.close()


async def test_a_token_is_single_use(agent_server, tmp_path):
    token = join_token(agent_server)
    await join_node(agent_server, tmp_path, token)
    with pytest.raises(grpc.aio.AioRpcError) as again:
        await join_node(agent_server, tmp_path, token, name="lab-2")
    assert "already used" in again.value.details()


async def test_an_expired_token_is_refused(agent_server, tmp_path):
    secret = agent_server.mint_token("late", join=True, ttl=1)
    token = join.format_token(agent_server.trust_bundle_pin, secret)
    await asyncio.sleep(1.2)
    with pytest.raises(grpc.aio.AioRpcError) as late:
        await join_node(agent_server, tmp_path, token)
    assert "expired" in late.value.details()


async def test_a_token_for_another_cluster_is_refused_by_name(agent_server, tmp_path):
    secret = agent_server.mint_token("elsewhere", join=True)
    token = join.format_token("not-this-clusters-pin", secret)
    with pytest.raises(grpc.aio.AioRpcError) as other:
        await join_node(agent_server, tmp_path, token)
    assert "different cluster" in other.value.details()
    # And the secret was not spent by being presented with the wrong pin.
    assert agent_server.ledger.live_tokens() == 1


async def test_renewal_does_not_extend_an_awaiting_nodes_certificate(
    agent_server, tmp_path
):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    credentials = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    async with grpc.aio.secure_channel(
        agent_server.session_target(), credentials
    ) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=b"unused", facts=stub.facts())
            )
    assert refused.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert agent_server.ledger.get(identity.node_id).issued == 1


async def test_renewal_checks_the_presented_key_against_the_recorded_one(
    agent_server, tmp_path
):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    agent_server.ledger.admit(identity.node_id)
    # The record holds another key than the one the channel authenticates with.
    agent_server.ledger.get(identity.node_id).public_key_fingerprint = "ab" * 32
    credentials = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    async with grpc.aio.secure_channel(
        agent_server.session_target(), credentials
    ) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=b"unused", facts=stub.facts())
            )
    assert refused.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "different key" in refused.value.details()
    # A refused renewal changes nothing: the node is not denied by it.
    assert agent_server.ledger.get(identity.node_id).state == NodeState.ACCEPTED.value


async def _renew(agent_server, identity):
    from spark_pulse.agent import identity as ident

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
            pb.RenewRequest(csr_pem=pair.csr_pem, facts=stub.facts())
        )
    return issued


async def test_a_lost_renewal_reply_does_not_lock_the_node_out(agent_server, tmp_path):
    """The agent keeps its old key when the reply is lost; it must be able to
    renew again and to connect, and the old key goes only once the new one has
    been seen on a session."""
    from spark_pulse.agent import identity as ident

    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    node_id = identity.node_id
    agent_server.ledger.admit(node_id)
    old = ident.public_key_fingerprint(identity.certificate_pem)

    first = await _renew(agent_server, identity)  # the reply is "lost"
    entry = agent_server.ledger.get(node_id)
    new = ident.public_key_fingerprint(first.certificate_pem)
    assert entry.public_key_fingerprint == new != old
    assert entry.previous_public_key_fingerprint == old

    # The old key renews again, and connects, without being denied.
    second = await _renew(agent_server, identity)
    assert agent_server.ledger.authorize(node_id, public_key_fingerprint=old)
    assert agent_server.ledger.get(node_id).state == NodeState.ACCEPTED.value
    assert agent_server.ledger.get(node_id).previous_public_key_fingerprint == old
    newest = ident.public_key_fingerprint(second.certificate_pem)

    # The newest certificate on a session retires the old key for good.
    assert agent_server.ledger.authorize(node_id, public_key_fingerprint=newest)
    assert agent_server.ledger.get(node_id).previous_public_key_fingerprint == ""
    refused = agent_server.ledger.authorize(node_id, public_key_fingerprint=old)
    assert not refused and refused.standing == "denied"


async def test_the_previous_key_is_accepted_only_until_its_certificate_expires(
    agent_server,
):
    import time

    ledger = agent_server.ledger
    ledger.record_issue("n-2", public_key_fingerprint="aa", not_after=time.time() + 60)
    ledger.record_issue("n-2", public_key_fingerprint="bb", not_after=time.time() + 90)
    assert ledger.authorize("n-2", public_key_fingerprint="aa", renewal=True)
    ledger.get("n-2").previous_not_after = time.time() - 1
    assert not ledger.authorize("n-2", public_key_fingerprint="aa", renewal=True)


async def test_deleting_after_the_loop_closed_is_not_an_error(
    client, running, agent_server, tmp_path, monkeypatch
):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    node_id = identity.node_id
    assert (await client.post(f"/api/nodes/{node_id}/admit")).status_code == 200

    class ClosedLoop:
        def call_soon_threadsafe(self, _callback):
            raise RuntimeError("Event loop is closed")

    monkeypatch.setattr(running, "loop", ClosedLoop())
    assert (await client.delete(f"/api/nodes/{node_id}")).status_code == 200
    assert agent_server.ledger.get(node_id) is None


async def test_a_renewal_with_a_wrong_key_never_denies_by_itself(agent_server):
    ledger = agent_server.ledger
    node = ledger.record_issue("n-1", public_key_fingerprint="aa", not_after=1.0)
    assert node.state == NodeState.ACCEPTED.value
    verdict = ledger.authorize("n-1", public_key_fingerprint="bb", renewal=True)
    assert not verdict and verdict.standing == ""
    assert ledger.get("n-1").state == NodeState.ACCEPTED.value


async def test_deleting_an_accepted_node_ends_its_identity_and_its_session(
    client, running, agent_server, tmp_path
):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    node_id = identity.node_id
    assert (await client.post(f"/api/nodes/{node_id}/admit")).status_code == 200
    assert mock_registry.get_node(node_id).state != "awaiting_approval"
    assert (await client.delete(f"/api/nodes/{node_id}")).status_code == 200
    assert agent_server.ledger.get(node_id) is None
    credentials = grpc.ssl_channel_credentials(
        root_certificates=identity.trust_bundle_pem,
        private_key=identity.key_pem,
        certificate_chain=identity.certificate_pem,
    )
    async with grpc.aio.secure_channel(
        agent_server.session_target(), credentials
    ) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await pb_grpc.EnrollmentStub(channel).Renew(
                pb.RenewRequest(csr_pem=b"unused", facts=stub.facts())
            )
    assert refused.value.code() == grpc.StatusCode.PERMISSION_DENIED


async def test_the_trust_bundle_is_served_without_a_certificate_or_a_token(
    agent_server,
):
    """The rpc an agent calls before it trusts anything: public, no token."""
    credentials = grpc.ssl_channel_credentials(
        root_certificates=agent_server.trust_bundle_pem
    )
    async with grpc.aio.secure_channel(
        agent_server.enrollment_target(), credentials
    ) as channel:
        reply = await pb_grpc.EnrollmentStub(channel).GetTrustBundle(
            pb.TrustBundleRequest()
        )
    assert reply.trust_bundle_pem == agent_server.trust_bundle_pem
    assert agent_server.ledger.nodes() == []


async def test_a_reimaged_awaiting_node_is_still_denied(agent_server, tmp_path):
    token = join_token(agent_server, preapproved=True)
    identity = await join_node(agent_server, tmp_path, token)
    node = stub.AgentStub(identity, agent_server.session_target())
    try:
        await node.connect()
    finally:
        await node.close()
    # Same identity, different hardware: the fingerprint rule is unchanged.
    moved = stub.facts(fingerprint_v2="another-machine")
    verdict = agent_server.ledger.authorize(
        identity.node_id, facts={"fingerprint_v2": moved.fingerprint_v2}
    )
    assert not verdict
    assert agent_server.ledger.get(identity.node_id).state == NodeState.DENIED.value


def test_an_awaiting_node_is_not_schedulable():
    nodes = [
        mock_registry.NodeRecord(id="a", address="10.0.0.1", state="healthy"),
        mock_registry.NodeRecord(id="b", address="10.0.0.2", state="awaiting_approval"),
    ]
    assert [n.id for n in mock_registry.schedulable_of(nodes)] == ["a"]


# ── The routes ───────────────────────────────────────────────────────────────


async def mint(client, **body):
    payload = {"name": "lab-1", "ttl_seconds": 600, "preapproved": False, **body}
    return await client.post("/api/nodes/join-tokens", json=payload)


async def test_minting_returns_the_token_once_with_its_pin_and_command(client, running):
    response = await mint(client)
    assert response.status_code == 200, response.text
    body = response.json()
    pin = running.server.trust_bundle_pin
    assert body["ca_pin"] == pin
    assert body["token"].startswith(f"sp-join-v1.{pin}.")
    assert body["preapproved"] is False
    assert body["expires_at"]
    # The token is in the environment of the command, never in a URL or an
    # argument; the binary and its hash are in the command, and there is no
    # script: the binary installs itself.
    command = body["command"]
    assert body["token"] not in command  # an argument is readable through ps
    assert body["token"].rsplit(".", 1)[1] not in command
    assert "SPARK_PULSE_JOIN_TOKEN" not in command
    assert command.rstrip("'").endswith(" --token-stdin")
    assert "--token " not in command
    assert "install.sh" not in command and "sh spark-pulse-join" not in command
    assert "/agent/bin?platform=$T" in command
    assert "cd" * 32 in command  # the binary's hash, checked before it runs
    assert "| $S -c -" in command
    assert "aarch64-unknown-linux-musl=" + "ab" * 32 in command  # the bundle's
    assert "./spark-pulse-agent install --join" in command
    # The hash check comes before the binary runs.
    assert command.index("| $S -c -") < command.index("./spark-pulse-agent")
    # A machine the command carries no hash for is refused by the command.
    assert "no agent is shipped for" in command
    # And the listener a join needs is open for it.
    assert running.server.enrollment_open


@pytest.mark.parametrize(
    ("system", "machine", "target"),
    [
        ("Linux", "aarch64", "aarch64-unknown-linux-musl"),
        ("Linux", "arm64", "aarch64-unknown-linux-musl"),
        ("Linux", "x86_64", "x86_64-unknown-linux-musl"),
        ("Darwin", "arm64", "aarch64-apple-darwin"),
        ("Darwin", "x86_64", ""),
    ],
)
def test_the_command_picks_the_binary_by_system_and_architecture(
    tmp_path, system, machine, target
):
    """Run by a real shell, with ``uname`` answering for the machine."""
    command = join.join_command(
        web_url="http://10.0.0.1:8100",
        control="10.0.0.1:7443",
        enroll_targets="10.0.0.1:7444",
        ca_pin="p" * 16,
        bundles={},
        binaries={t: t for t in agent_bundle_targets()},
    )
    # Only the choice: what follows it downloads.
    script = shlex.split(command)[2].split(" && ")[0]
    uname = tmp_path / "uname"
    uname.write_text(f'#!/bin/sh\n[ "$1" = -s ] && echo {system} || echo {machine}\n')
    uname.chmod(0o755)
    result = subprocess.run(
        ["sh", "-c", f'{script} && printf %s "$T"'],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert result.stdout == target
    assert (result.returncode == 0) is bool(target)
    if not target:
        assert f"no agent is shipped for {system}/{machine}" in result.stderr


def agent_bundle_targets():
    from spark_pulse.agent.bundle import ALL_TARGETS

    return ALL_TARGETS


async def test_the_secret_is_not_kept_or_listed(client, running):
    body = (await mint(client)).json()
    secret = body["token"].rsplit(".", 1)[1]
    assert running.server.ledger.token_for(secret).token_hash != secret
    listing = await client.get("/api/nodes")
    assert secret not in listing.text
    assert body["token"] not in listing.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"name": "two\nlines"},
        {"ttl_seconds": 5},
        {"ttl_seconds": 999999},
        {"ttl_seconds": "soon"},
        {"preapproved": "yes"},
    ],
)
async def test_a_bad_mint_is_a_400(client, running, overrides):
    assert (await mint(client, **overrides)).status_code == 400


async def test_minting_without_a_transport_is_a_503(client):
    assert (await mint(client)).status_code == 503


async def test_join_admit_and_deny_end_to_end(client, running, tmp_path):
    server = running.server
    first = (await mint(client, name="lab-1")).json()["token"]
    identity = await join_node(server, tmp_path, first, name="lab-1")

    listed = {n["id"]: n for n in (await client.get("/api/nodes")).json()}
    node = listed[identity.node_id]
    assert node["state"] == "awaiting_approval"
    assert node["schedulable"] is False
    assert node["agent"] == {"enrolled": True, "connected": False}
    assert node["awaiting"]["fingerprint"]
    assert node["awaiting"]["facts"]["hostname"] == "stub-node"

    admitted = await client.post(f"/api/nodes/{identity.node_id}/admit")
    assert admitted.status_code == 200
    assert admitted.json()["state"] != "awaiting_approval"
    assert "awaiting" not in admitted.json()
    assert server.ledger.get(identity.node_id).state == NodeState.ACCEPTED.value
    assert (
        await client.post(f"/api/nodes/{identity.node_id}/admit")
    ).status_code == 409

    second = (await mint(client, name="lab-2")).json()["token"]
    other = await join_node(server, tmp_path, second, name="lab-2")
    denied = await client.post(f"/api/nodes/{other.node_id}/deny")
    assert denied.status_code == 200 and denied.json()["denied"] is True
    assert server.ledger.get(other.node_id).state == NodeState.DENIED.value
    assert tools.node_registry.get_node(other.node_id) is None
    assert (await client.post(f"/api/nodes/{other.node_id}/deny")).status_code in (
        404,
        409,
    )


async def test_admit_and_deny_an_unknown_node_is_a_404(client, running):
    assert (await client.post("/api/nodes/nope/admit")).status_code == 404
    assert (await client.post("/api/nodes/nope/deny")).status_code == 404


async def test_the_public_binary_and_bundle_routes_need_no_token(
    client, tmp_path, monkeypatch
):
    binary = tmp_path / "spark-pulse-agent-aarch64-unknown-linux-musl"
    binary.write_bytes(b"\x7fELF-agent")
    from spark_pulse.agent import bundle as agent_bundle

    monkeypatch.setattr(agent_bundle, "agent_binary", lambda target="": binary)
    served = await client.get(
        "/agent/bin", params={"platform": "aarch64-unknown-linux-musl"}
    )
    assert served.status_code == 200
    assert served.content == b"\x7fELF-agent"
    import hashlib

    assert (
        served.headers["x-binary-sha256"] == hashlib.sha256(served.content).hexdigest()
    )
    assert (
        await client.get("/agent/bin", params={"platform": "plan9"})
    ).status_code == 400
    refused = await client.get("/agent/bundle", params={"platform": "plan9"})
    assert refused.status_code == 400
    assert (await client.get("/agent/bundle")).status_code == 422


async def test_the_bundle_route_answers_the_architecture_with_its_sha256(
    client, monkeypatch, agent_bundle
):
    join._bundle.cache_clear()
    monkeypatch.setattr(join, "bundle_for", lambda target: agent_bundle)
    from spark_pulse.routers import agent_public

    monkeypatch.setattr(agent_public.join, "bundle_for", lambda t: agent_bundle)
    response = await client.get(
        "/agent/bundle", params={"platform": "x86_64-unknown-linux-musl"}
    )
    assert response.status_code == 200
    assert response.headers["x-bundle-sha256"] == agent_bundle.digest
    assert response.content == agent_bundle.data


async def test_a_missing_binary_is_a_404_not_another_architectures(client, monkeypatch):
    from spark_pulse.agent import bundle as agent_bundle_module
    from spark_pulse.routers import agent_public

    def refuse(target):
        raise agent_bundle_module.MissingAgentBinary(target)

    monkeypatch.setattr(agent_public.join, "bundle_for", refuse)
    response = await client.get(
        "/agent/bundle", params={"platform": "aarch64-unknown-linux-musl"}
    )
    assert response.status_code == 404


async def test_the_dialog_offers_no_lifetime_the_server_refuses():
    import re
    from pathlib import Path

    from spark_pulse.routers import nodes as nodes_router

    source = (
        Path(__file__).parent.parent / "web/src/components/JoinNodeDialog.tsx"
    ).read_text()
    offered = [int(n) for n in re.findall(r"seconds: (\d+)", source)]
    assert offered
    assert all(
        nodes_router.JOIN_TTL_MIN <= n <= nodes_router.JOIN_TTL_MAX for n in offered
    )


async def test_the_options_reach_the_command(client, running):
    plain = (await mint(client)).json()["command"]
    assert "--sudoers" not in plain and "--helper" not in plain
    both = (await mint(client, sudoers=True, helper=True)).json()["command"]
    assert "--sudoers" in both and "--helper" in both
    assert (await mint(client, helper="yes")).status_code == 400


async def test_a_failed_preparation_leaves_no_live_token(client, running, monkeypatch):
    def boom(**_kw):
        raise RuntimeError("no")

    monkeypatch.setattr(join, "join_command", boom)
    before = running.server.ledger.live_tokens()
    response = await mint(client)
    assert response.status_code == 503
    assert running.server.ledger.live_tokens() == before


async def test_live_tokens_give_the_listener_a_hold_length(tmp_path):
    from spark_pulse.agent.enrollment import EnrollmentLedger

    ledger = EnrollmentLedger(tmp_path / "enrollment.json")
    assert ledger.longest_live_ttl() == 0
    ledger.mint_token("a", ttl=120, join=True)
    ledger.mint_token("b", ttl=600, join=True)
    assert 590 < ledger.longest_live_ttl() <= 600


async def test_awaiting_nodes_are_not_admitted_nodes():
    nodes = [
        mock_registry.NodeRecord(id="a", address="10.0.0.1", state="healthy"),
        mock_registry.NodeRecord(id="b", address="10.0.0.2", state="awaiting_approval"),
    ]
    assert [n.id for n in mock_registry.admitted_of(nodes)] == ["a"]


# ── Review: the options, the host and the rollbacks ──────────────────────────


async def test_a_preapproved_token_is_refused_while_sign_in_is_off(client, running):
    response = await mint(client, preapproved=True)
    assert response.status_code == 400
    assert "auth_enabled" in response.json()["detail"]
    assert running.server.ledger.live_tokens() == 0


@pytest.mark.parametrize("address", ["127.0.0.1", "localhost", "::1"])
async def test_the_join_host_never_falls_back_to_loopback(client, running, address):
    mock_registry.update_node(CONTROL_ID, address=address)
    response = await mint(client)
    assert response.status_code == 400
    assert "control node" in response.json()["detail"]
    assert running.server.ledger.live_tokens() == 0


async def test_no_control_address_at_all_is_refused_too(client, running, monkeypatch):
    from spark_pulse.routers import nodes as nodes_router

    monkeypatch.setattr(nodes_router, "_control_address", lambda peer="": "")
    response = await mint(client)
    assert response.status_code == 400
    assert running.server.ledger.live_tokens() == 0


def test_a_host_port_brackets_an_ipv6_literal():
    assert join.host_port("10.0.0.5", 8100) == "10.0.0.5:8100"
    assert join.host_port("fd00::5", 8100) == "[fd00::5]:8100"
    assert join.host_port("[fd00::5]", 8100) == "[fd00::5]:8100"


async def test_every_host_port_in_the_command_brackets_an_ipv6_control(client, running):
    mock_registry.update_node(CONTROL_ID, address="fd00::5")
    response = await mint(client)
    assert response.status_code == 200, response.text
    command = response.json()["command"]
    assert "http://[fd00::5]:" in command
    assert "[fd00::5]:" in command.split("--control")[1].split("--enroll-target")[0]
    assert "[fd00::5]:" in command.split("--enroll-target")[1].split("--pin")[0]


async def enroll_raw(server, token, csr=None):
    if csr is None:
        from spark_pulse.agent import identity as ident

        csr = ident.build_csr().csr_pem
    credentials = grpc.ssl_channel_credentials(
        root_certificates=server.trust_bundle_pem
    )
    async with grpc.aio.secure_channel(
        server.enrollment_target(), credentials
    ) as channel:
        return await pb_grpc.EnrollmentStub(channel).Enroll(
            pb.EnrollRequest(
                token=token, csr_pem=csr, requested_name="lab-1", facts=stub.facts()
            )
        )


def registered_ids():
    return [n.id for n in mock_registry.list_nodes() if n.id not in SEEDED]


async def test_a_bad_csr_takes_back_the_row_it_made(agent_server, running):
    token = join_token(agent_server, preapproved=True)
    with pytest.raises(grpc.aio.AioRpcError) as bad:
        await enroll_raw(agent_server, token, csr=b"not a csr")
    assert bad.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert registered_ids() == []


async def test_a_failed_certificate_takes_back_a_preapproved_row_and_the_retry_works(
    agent_server, running, monkeypatch
):
    token = join_token(agent_server, preapproved=True)
    real = agent_server.ca.issue_node_certificate
    calls = []

    def flaky(csr, node_id):
        calls.append(node_id)
        if len(calls) == 1:
            raise RuntimeError("disk full")
        return real(csr, node_id)

    monkeypatch.setattr(agent_server.ca, "issue_node_certificate", flaky)
    with pytest.raises(grpc.aio.AioRpcError) as first:
        await enroll_raw(agent_server, token)
    assert first.value.code() == grpc.StatusCode.UNAVAILABLE
    # A pre-approved row is not awaiting, and it is gone all the same.
    assert registered_ids() == []
    identity = await enroll_raw(agent_server, token)
    assert identity.node_id
    assert registered_ids() == [identity.node_id]


async def test_a_failed_record_takes_back_the_row(agent_server, running, monkeypatch):
    from spark_pulse.agent import servicer

    def refuse(*_a, **_k):
        raise OSError("x")

    monkeypatch.setattr(servicer, "RECORD_BACKOFF", 0)
    monkeypatch.setattr(agent_server.ca, "record", refuse)
    token = join_token(agent_server, preapproved=True)
    with pytest.raises(grpc.aio.AioRpcError):
        await enroll_raw(agent_server, token)
    assert registered_ids() == []


# ── Review three: admit consistency and mint refusals ────────────────────────


async def awaiting_node(agent_server, tmp_path):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    return identity.node_id


async def test_a_failure_between_the_two_admit_steps_is_undone_and_retried(
    client, running, agent_server, tmp_path, monkeypatch
):
    node_id = await awaiting_node(agent_server, tmp_path)
    real = agent_server.ledger.admit
    calls = []

    def flaky(node):
        calls.append(node)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return real(node)

    monkeypatch.setattr(agent_server.ledger, "admit", flaky)
    with pytest.raises(RuntimeError):
        await client.post(f"/api/nodes/{node_id}/admit")
    # The row went back to awaiting, the ledger never moved: still decidable.
    assert mock_registry.get_node(node_id).state == "awaiting_approval"
    assert agent_server.ledger.get(node_id).state == NodeState.AWAITING_APPROVAL.value
    again = await client.post(f"/api/nodes/{node_id}/admit")
    assert again.status_code == 200, again.text
    assert mock_registry.get_node(node_id).state != "awaiting_approval"
    assert agent_server.ledger.get(node_id).state == NodeState.ACCEPTED.value


async def test_a_half_admitted_node_is_finished_by_a_retry(
    client, running, agent_server, tmp_path
):
    node_id = await awaiting_node(agent_server, tmp_path)
    # The ledger step landed and the row step did not (a crash in between).
    agent_server.ledger.admit(node_id)
    assert mock_registry.get_node(node_id).state == "awaiting_approval"
    response = await client.post(f"/api/nodes/{node_id}/admit")
    assert response.status_code == 200, response.text
    assert mock_registry.get_node(node_id).state != "awaiting_approval"


async def test_an_already_admitted_node_is_still_a_conflict(
    client, running, agent_server, tmp_path
):
    node_id = await awaiting_node(agent_server, tmp_path)
    assert (await client.post(f"/api/nodes/{node_id}/admit")).status_code == 200
    assert (await client.post(f"/api/nodes/{node_id}/admit")).status_code == 409


async def test_minting_is_refused_when_no_agent_is_packaged(
    client, running, monkeypatch
):
    monkeypatch.setattr(join, "bundle_hashes", lambda: {})
    monkeypatch.setattr("spark_pulse.tools.is_simulation", lambda: False)
    response = await mint(client)
    assert response.status_code == 503
    assert "agent binary" in response.json()["detail"]
    assert running.server.ledger.live_tokens() == 0


async def test_minting_is_refused_for_a_host_the_certificate_does_not_cover(
    client, running
):
    mock_registry.update_node(CONTROL_ID, address="203.0.113.77")
    response = await mint(client)
    assert response.status_code == 400
    assert "certificate" in response.json()["detail"]
    assert running.server.ledger.live_tokens() == 0


# ── Review four ──────────────────────────────────────────────────────────────


async def test_a_patch_cannot_move_a_node_into_or_out_of_awaiting(
    client, running, agent_server, tmp_path
):
    node_id = await awaiting_node(agent_server, tmp_path)
    # Out of awaiting: any state on an awaiting node.
    out = await client.patch(f"/api/nodes/{node_id}", json={"state": "healthy"})
    assert out.status_code == 400
    assert mock_registry.get_node(node_id).state == "awaiting_approval"
    # Into awaiting: another node, and the control row.
    for target in (CONTROL_ID, "9f3c1a2b4d5e6f708192a3b4c5d6e7f8"):
        before = mock_registry.get_node(target).state
        into = await client.patch(
            f"/api/nodes/{target}", json={"state": "awaiting_approval"}
        )
        assert into.status_code == 400, target
        assert mock_registry.get_node(target).state == before
    # Other fields of an awaiting node are still editable.
    renamed = await client.patch(f"/api/nodes/{node_id}", json={"name": "lab-9"})
    assert renamed.status_code == 200


async def test_deleting_an_awaiting_node_forgets_its_identity_too(
    client, running, agent_server, tmp_path
):
    node_id = await awaiting_node(agent_server, tmp_path)
    assert agent_server.ledger.get(node_id) is not None
    response = await client.delete(f"/api/nodes/{node_id}")
    assert response.status_code == 200, response.text
    assert mock_registry.get_node(node_id) is None
    assert agent_server.ledger.get(node_id) is None


async def test_deleting_a_connected_node_closes_its_session_on_the_loop(
    client, running, agent_server, tmp_path
):
    from spark_pulse.agent.hub import AgentConnection

    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    node_id = identity.node_id
    assert (await client.post(f"/api/nodes/{node_id}/admit")).status_code == 200
    connection = AgentConnection(node_id)
    agent_server.hub.attach(connection)
    assert (await client.delete(f"/api/nodes/{node_id}")).status_code == 200
    await asyncio.wait_for(connection.closed.wait(), timeout=2)


async def test_a_failed_removal_restores_the_whole_record(
    client, running, agent_server, tmp_path, monkeypatch
):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    node_id = identity.node_id
    assert (await client.post(f"/api/nodes/{node_id}/admit")).status_code == 200
    mock_registry.update_node(node_id, ssh_user="ops", fabric_mode="direct")
    before = mock_registry.get_node(node_id)

    def broken(_node):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(agent_server.ledger, "remove", broken)
    with pytest.raises(RuntimeError):
        await client.delete(f"/api/nodes/{node_id}")
    assert mock_registry.get_node(node_id) == before


async def test_a_restore_that_fails_still_reports_the_original_error(
    client, running, agent_server, tmp_path, monkeypatch
):
    node_id = await awaiting_node(agent_server, tmp_path)

    def broken(_node):
        raise RuntimeError("database is locked")

    def also_broken(_node):
        raise ValueError("address taken")

    monkeypatch.setattr(agent_server.ledger, "remove", broken)
    monkeypatch.setattr(mock_registry, "restore_node", also_broken)
    with pytest.raises(RuntimeError, match="database is locked"):
        await client.delete(f"/api/nodes/{node_id}")


async def test_a_failed_ledger_removal_puts_the_row_back(
    client, running, agent_server, tmp_path, monkeypatch
):
    node_id = await awaiting_node(agent_server, tmp_path)

    def broken(_node):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(agent_server.ledger, "remove", broken)
    with pytest.raises(RuntimeError):
        await client.delete(f"/api/nodes/{node_id}")
    assert mock_registry.get_node(node_id).state == "awaiting_approval"
    assert agent_server.ledger.get(node_id) is not None


async def test_the_enrolment_window_closes_when_nothing_holds_it_any_more(
    agent_server,
):
    from spark_pulse.agent import bootstrap

    await agent_server.hold_enrollment(0.3)
    assert agent_server.enrollment_open
    async with bootstrap.enrollment_window(agent_server):
        await asyncio.sleep(0.5)  # the hold runs out while the install uses it
    assert not agent_server.enrollment_open


async def test_a_released_hold_is_checked_again_for_a_longer_token(agent_server):
    agent_server.mint_token("late", join=True, ttl=2)
    await agent_server.hold_enrollment(0.2)
    await asyncio.sleep(1.5)
    assert agent_server.enrollment_open, "a live token still wants the listener"
    await asyncio.sleep(2.5)
    assert not agent_server.enrollment_open


# ── Review five ──────────────────────────────────────────────────────────────


async def test_only_join_tokens_keep_the_listener_open(agent_server):
    agent_server.mint_token("ssh")  # an SSH install's token
    assert agent_server.ledger.live_tokens() == 1
    assert not agent_server.enrollment_wanted
    agent_server.mint_token("join", join=True)
    assert agent_server.enrollment_wanted


async def test_a_failed_ssh_install_leaves_the_listener_closed(agent_server):
    from spark_pulse.agent import bootstrap

    class Session:
        async def upload(self, *_a, **_k):
            return None

        async def run(self, *_a, **_k):
            raise RuntimeError("the node went away")

    class Paths:
        staging = "/tmp/x"
        identity_dir = "/tmp/id"

    await agent_server.stop_enrollment(grace=0)
    with pytest.raises(RuntimeError):
        await bootstrap._run_enrolling_install(
            agent_server,
            Session(),
            paths=Paths(),
            argv=["/tmp/x/spark-pulse-agent", "install"],
            sudo_stdin=None,
            control_host="127.0.0.1",
            name="n",
            node_id="",
        )
    assert not agent_server.enrollment_open
    assert agent_server.ledger.live_tokens() == 0


async def test_a_bare_secret_is_refused_for_a_join_grant(agent_server, tmp_path):
    secret = agent_server.mint_token("lab", join=True)
    with pytest.raises(grpc.aio.AioRpcError) as bare:
        await join_node(agent_server, tmp_path, secret)
    assert bare.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "with its pin" in bare.value.details()
    # Not spent by being refused.
    assert agent_server.ledger.live_tokens(join_only=True) == 1


async def test_an_unredeemed_join_token_can_be_revoked(client, running):
    body = (await mint(client)).json()
    assert body["id"] and body["id"] not in body["command"]
    gone = await client.delete(f"/api/nodes/join-tokens/{body['id']}")
    assert gone.status_code == 200
    assert running.server.ledger.live_tokens(join_only=True) == 0
    assert (
        await client.delete(f"/api/nodes/join-tokens/{body['id']}")
    ).status_code == 409
    assert (
        await client.delete("/api/nodes/join-tokens/nonexistent0000")
    ).status_code == 404


# ── Review six ───────────────────────────────────────────────────────────────


async def test_minting_works_in_simulation_with_no_packaged_agent(
    client, running, monkeypatch
):
    monkeypatch.setattr(join, "bundle_hashes", lambda: {})
    response = await mint(client)
    assert response.status_code == 200, response.text
    assert response.json()["bundles"]


async def test_the_command_carries_the_scheme_host_and_port_the_operator_used(
    running,
):
    transport = httpx.ASGITransport(app=create_app())
    for base, expected in (
        ("http://10.9.8.7:9123", "http://10.9.8.7:9123"),
        ("https://10.9.8.7", "https://10.9.8.7:443"),
        # Any name the listener certificate covers, not only the control address.
        ("http://[fd00::5]:9123", "http://[fd00::5]:9123"),
    ):
        async with httpx.AsyncClient(transport=transport, base_url=base) as probe:
            body = (await mint(probe)).json()
        assert f"{expected}/agent/bin" in body["command"], base


async def test_another_name_in_the_browser_falls_back_to_the_configured_port(
    client, running
):
    from spark_pulse.config import config

    body = (await mint(client)).json()  # reached as http://test
    assert f"http://10.9.8.7:{config.webui_port}/agent/bin" in body["command"]


async def test_a_refusal_carries_the_standing_only_where_the_ledger_decided(
    agent_server, tmp_path
):
    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    verdict = agent_server.ledger.authorize(identity.node_id)
    assert (verdict.ok, verdict.standing) == (False, "awaiting")
    agent_server.ledger.admit(identity.node_id)
    assert agent_server.ledger.authorize(identity.node_id).ok
    agent_server.ledger.deny(identity.node_id, "no")
    assert agent_server.ledger.authorize(identity.node_id).standing == "denied"
    agent_server.ledger.remove(identity.node_id)
    assert agent_server.ledger.authorize(identity.node_id).standing == "not-enrolled"


async def test_revoking_the_last_join_token_closes_the_listener(client, running):
    body = (await mint(client)).json()
    assert running.server.enrollment_open
    response = await client.delete(f"/api/nodes/join-tokens/{body['id']}")
    assert response.status_code == 200, response.text
    assert not running.server.enrollment_open


async def test_a_redeemed_join_closes_the_listener_when_nothing_else_wants_it(
    agent_server, tmp_path
):
    await agent_server.stop_enrollment()
    token = join_token(agent_server)
    await agent_server.hold_enrollment(600)
    await join_node(agent_server, tmp_path, token)
    for _ in range(60):
        if not agent_server.enrollment_open:
            break
        await asyncio.sleep(0.1)
    assert not agent_server.enrollment_open


async def test_a_hold_that_runs_out_under_an_install_is_closed_by_the_install(
    agent_server,
):
    from spark_pulse.agent import bootstrap

    await agent_server.stop_enrollment()
    await agent_server.hold_enrollment(0.2)
    async with bootstrap.enrollment_window(agent_server):
        async with bootstrap.enrollment_window(agent_server):
            await asyncio.sleep(1.5)  # the hold's timer fires here and skips
        assert agent_server.enrollment_open, "the outer install still uses it"
    assert not agent_server.enrollment_open


async def test_a_failed_deny_puts_the_row_back_and_a_retry_finishes(
    client, running, agent_server, tmp_path, monkeypatch
):
    node_id = await awaiting_node(agent_server, tmp_path)
    real = agent_server.ledger.deny
    calls = []

    def flaky(node, reason):
        calls.append(node)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return real(node, reason)

    monkeypatch.setattr(agent_server.ledger, "deny", flaky)
    with pytest.raises(RuntimeError):
        await client.post(f"/api/nodes/{node_id}/deny")
    assert mock_registry.get_node(node_id).state == "awaiting_approval"
    assert agent_server.ledger.get(node_id).state == "awaiting_approval"
    response = await client.post(f"/api/nodes/{node_id}/deny")
    assert response.status_code == 200, response.text
    assert mock_registry.get_node(node_id) is None
    assert agent_server.ledger.get(node_id).state == "denied"


async def test_a_denied_identity_with_an_awaiting_row_is_repaired_by_a_deny(
    client, running, agent_server, tmp_path
):
    node_id = await awaiting_node(agent_server, tmp_path)
    agent_server.ledger.deny(node_id, "denied by an operator")  # the half
    response = await client.post(f"/api/nodes/{node_id}/deny")
    assert response.status_code == 200, response.text
    assert mock_registry.get_node(node_id) is None


def test_an_ipv4_mapped_peer_is_the_dotted_address():
    assert join.peer_address("ipv6:[::ffff:10.0.0.5]:4242") == "10.0.0.5"
    assert join.peer_address("ipv6:%5B::ffff:10.0.0.5%5D:4242") == "10.0.0.5"
    assert join.peer_address("ipv6:[::1]:4242") == "::1"


async def test_a_join_adopts_a_row_that_has_no_agent_yet(agent_server):
    old = mock_registry.add_node(
        name="by-hand", address="10.9.8.20", ssh_user="alex", state="unknown"
    )
    created = join.register_joined(agent_server.ledger, "n" * 32, "10.9.8.20")
    assert created
    assert mock_registry.get_node(old.id) is None
    row = mock_registry.get_node("n" * 32)
    assert row.address == "10.9.8.20"
    assert row.ssh_user == "alex"


async def test_a_join_does_not_take_over_a_row_with_an_enrolled_identity(
    agent_server,
):
    secret = agent_server.mint_token("other")
    enrolled = agent_server.ledger.redeem_token(secret)
    mock_registry.register_joined(
        node_id=enrolled, name="other", address="10.9.8.21", state="unknown"
    )
    with pytest.raises(ValueError):
        join.register_joined(agent_server.ledger, "m" * 32, "10.9.8.21")
    assert mock_registry.get_node(enrolled) is not None


# ── Review seven ─────────────────────────────────────────────────────────────


async def test_a_machine_back_after_a_reimage_takes_over_its_denied_row(agent_server):
    secret = agent_server.mint_token("old", join=True)
    old_id = agent_server.ledger.redeem_token(secret)
    agent_server.ledger.deny(old_id, "hardware fingerprint changed")
    mock_registry.register_joined(
        node_id=old_id, name="old", address="10.9.8.30", state="unknown"
    )
    mock_registry.update_node(
        old_id, ssh_user="alex", schedulable=False, fabric_mode="direct"
    )
    created = join.register_joined(agent_server.ledger, "r" * 32, "10.9.8.30")
    assert created
    assert mock_registry.get_node(old_id) is None
    row = mock_registry.get_node("r" * 32)
    assert (row.ssh_user, row.schedulable, row.fabric_mode) == (
        "alex",
        False,
        "direct",
    )


async def test_a_rolled_back_join_puts_the_old_row_back_as_it_was(agent_server):
    mock_registry.add_node(
        name="by-hand", address="10.9.8.31", ssh_user="alex", state="unknown"
    )
    before = [n for n in mock_registry.list_nodes() if n.address == "10.9.8.31"][0]
    registration = join.register_joined(agent_server.ledger, "q" * 32, "10.9.8.31")
    join.forget_registered("q" * 32, registration)
    assert mock_registry.get_node("q" * 32) is None
    assert mock_registry.get_node(before.id) == before


async def test_a_failure_after_the_row_was_taken_restores_it(agent_server, monkeypatch):
    mock_registry.add_node(
        name="by-hand", address="10.9.8.32", ssh_user="alex", state="unknown"
    )
    before = [n for n in mock_registry.list_nodes() if n.address == "10.9.8.32"][0]

    def broken(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(mock_registry, "update_node", broken)
    with pytest.raises(RuntimeError):
        join.register_joined(agent_server.ledger, "p" * 32, "10.9.8.32")
    assert mock_registry.get_node("p" * 32) is None
    assert mock_registry.get_node(before.id) == before


async def test_simulated_joins_get_distinct_addresses(agent_server, tmp_path):
    one = await join_node(agent_server, tmp_path, join_token(agent_server), "a")
    two = await join_node(agent_server, tmp_path, join_token(agent_server), "b")
    addresses = {
        mock_registry.get_node(one.node_id).address,
        mock_registry.get_node(two.node_id).address,
    }
    assert len(addresses) == 2


async def test_every_action_on_an_awaiting_node_is_refused_until_it_is_decided(
    client, running, agent_server, tmp_path
):
    node_id = await awaiting_node(agent_server, tmp_path)
    for method, path, body in (
        ("post", f"/api/nodes/{node_id}/install", {"ssh_user": "a"}),
        ("post", f"/api/nodes/{node_id}/update", None),
        ("post", f"/api/nodes/{node_id}/outbound-probe", None),
        ("get", f"/api/nodes/{node_id}/doctor", None),
        ("post", f"/api/nodes/{node_id}/doctor", {}),
        ("get", f"/api/nodes/{node_id}/host-key", None),
    ):
        response = await getattr(client, method)(
            path, **({"json": body} if body is not None else {})
        )
        assert response.status_code == 409, (path, response.text)
        assert "awaiting approval" in response.json()["detail"]
    assert agent_server.ledger.get(node_id).state == "awaiting_approval"
    assert mock_registry.get_node(node_id).state == "awaiting_approval"


async def test_a_token_cannot_overwrite_an_awaiting_identity(agent_server, tmp_path):
    from spark_pulse.agent.errors import EnrollmentRejected

    identity = await join_node(agent_server, tmp_path, join_token(agent_server))
    node_id = identity.node_id
    secret = agent_server.mint_token("again", node_id=node_id)
    with pytest.raises(EnrollmentRejected):
        agent_server.ledger.redeem_token(secret)
    assert agent_server.ledger.get(node_id).state == "awaiting_approval"
    assert agent_server.ledger.live_tokens() == 1


async def test_re_arming_the_hold_keeps_one_timer(agent_server):
    await agent_server.hold_enrollment(30)
    first = agent_server._release_timer
    await agent_server.hold_enrollment(60)
    assert first.cancelled()
    assert agent_server._release_timer is not first


async def test_an_accepted_row_whose_certificate_has_lapsed_is_taken_over(
    agent_server,
):
    secret = agent_server.mint_token("old", join=True, preapproved=True)
    old_id = agent_server.ledger.redeem_token(secret)
    agent_server.ledger.record_issue(
        old_id, public_key_fingerprint="f", not_after=time.time() - 3600, facts={}
    )
    mock_registry.register_joined(
        node_id=old_id, name="old", address="10.9.8.40", state="unknown"
    )
    taken = join.register_joined(agent_server.ledger, "e" * 32, "10.9.8.40")
    assert taken and taken.adopted.id == old_id
    assert mock_registry.get_node(old_id) is None
    # An accepted identity whose certificate is still good is not taken.
    secret = agent_server.mint_token("live", join=True, preapproved=True)
    live_id = agent_server.ledger.redeem_token(secret)
    agent_server.ledger.record_issue(
        live_id, public_key_fingerprint="g", not_after=time.time() + 3600, facts={}
    )
    mock_registry.register_joined(
        node_id=live_id, name="live", address="10.9.8.41", state="unknown"
    )
    with pytest.raises(ValueError):
        join.register_joined(agent_server.ledger, "d" * 32, "10.9.8.41")


async def test_the_snapshot_travels_with_the_enrolment_not_a_global(agent_server):
    assert not hasattr(join, "_ADOPTED")


async def test_the_bundle_is_rebuilt_when_a_template_changes(monkeypatch, tmp_path):
    from spark_pulse.agent import bootstrap
    from spark_pulse.agent import bundle as agent_bundle

    binary = tmp_path / "agent"
    binary.write_bytes(b"x")
    monkeypatch.setattr(agent_bundle, "agent_binary", lambda target="": binary)
    first = join._bundle_stamp("t")
    assert join._bundle_stamp("t") == first
    monkeypatch.setattr(bootstrap, "render_helper_templates", lambda: {"x": "changed"})
    assert join._bundle_stamp("t") != first


async def test_the_bundle_is_rationed_per_address_and_sized(client, monkeypatch):
    from types import SimpleNamespace

    from spark_pulse.agent import bundle as agent_bundle
    from spark_pulse.routers import agent_public

    agent_public._recent.clear()
    monkeypatch.setattr(agent_public, "BUNDLE_LIMIT", 2)
    monkeypatch.setattr(
        join, "bundle_for", lambda target: SimpleNamespace(data=b"x" * 100, digest="d")
    )
    target = sorted(agent_bundle.TARGETS.values())[0]
    first = await client.get(f"/agent/bundle?platform={target}")
    assert first.status_code == 200
    assert first.headers["content-length"] == "100"
    await client.get(f"/agent/bundle?platform={target}")
    third = await client.get(f"/agent/bundle?platform={target}")
    assert third.status_code == 429
    assert int(third.headers["retry-after"]) >= 1
    agent_public._recent.clear()


async def test_forwarding_headers_alone_do_not_choose_the_url(running):
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://10.9.8.7:9123",
        headers={"x-forwarded-proto": "https", "x-forwarded-port": "8443"},
    ) as client:
        body = (await mint(client)).json()
    assert "http://10.9.8.7:9123/agent/bin" in body["command"]


async def test_only_served_bundles_count_against_the_rate_limit(client, monkeypatch):
    from types import SimpleNamespace

    from spark_pulse.agent import bundle as agent_bundle
    from spark_pulse.routers import agent_public

    agent_public._recent.clear()
    monkeypatch.setattr(agent_public, "BUNDLE_LIMIT", 2)
    monkeypatch.setattr(
        join, "bundle_for", lambda target: SimpleNamespace(data=b"x", digest="d")
    )
    for _ in range(5):
        assert (await client.get("/agent/bundle?platform=nope")).status_code == 400
    target = sorted(agent_bundle.TARGETS.values())[0]
    assert (await client.get(f"/agent/bundle?platform={target}")).status_code == 200
    agent_public._recent.clear()


async def test_a_failed_prepare_releases_the_listener(client, running, monkeypatch):
    await running.server.stop_enrollment()

    def broken(**_kwargs):
        raise RuntimeError("no command today")

    monkeypatch.setattr(join, "join_command", broken)
    response = await mint(client)
    assert response.status_code == 503
    assert running.server.ledger.live_tokens() == 0
    assert not running.server.enrollment_open


def _command(web_url="http://10.0.0.1:8100"):
    return join.join_command(
        web_url=web_url,
        control="10.0.0.1:8110",
        enroll_targets="10.0.0.1:8111",
        ca_pin="cGlu",
        bundles={"aarch64-unknown-linux-musl": "ab" * 32},
        binaries={"aarch64-unknown-linux-musl": "cd" * 32},
    )


def test_the_pasted_command_never_exits_the_operators_shell():
    command = _command()
    # The only ``exit`` is the signal trap inside the ``sh -c``; the pasted
    # line itself never ends the operator's own shell.
    assert command.startswith("sh -c ") and command.count("exit") == 1
    assert "trap 'exit 1' INT TERM HUP" in shlex.split(command)[2]
    assert "false;; esac" in command  # the chain stops, the shell stays
    assert "--retry 5 --retry-delay 2" in command
    assert "--retry-all-errors" not in command  # curl 7.68 lacks it


def _boot_command(boot: bool):
    return join.join_command(
        web_url="http://10.0.0.1:8100",
        control="10.0.0.1:8110",
        enroll_targets="10.0.0.1:8111",
        ca_pin="cGlu",
        bundles={"aarch64-unknown-linux-musl": "ab" * 32},
        binaries={"aarch64-unknown-linux-musl": "cd" * 32},
        boot=boot,
    )


def test_a_command_with_no_boot_choice_carries_no_boot_flag():
    assert "--boot" not in _boot_command(False)
    assert "$F" not in _boot_command(False)


def test_the_boot_flag_reaches_a_mac_and_only_a_mac(tmp_path):
    """The agent refuses ``--boot`` on Linux, so the command asks the shell."""
    import subprocess

    inner = shlex.split(_boot_command(True))[2]
    install = next(p for p in inner.split(" && ") if "install --join" in p)
    assert install.endswith("$F --token-stdin")
    choose = next(p for p in inner.split(" && ") if "Darwin" in p)

    def flag_on(system: str) -> str:
        fake = tmp_path / system
        fake.mkdir()
        uname = fake / "uname"
        uname.write_text(f"#!/bin/sh\necho {system}\n")
        uname.chmod(0o755)
        out = subprocess.run(
            ["/bin/sh", "-c", f'{choose}; echo "[$F]"'],
            capture_output=True,
            text=True,
            env={"PATH": f"{fake}:/usr/bin:/bin"},
            check=True,
        )
        return out.stdout.strip()

    assert flag_on("Darwin") == "[--boot]"
    assert flag_on("Linux") == "[]"


async def test_minting_takes_the_boot_choice_and_refuses_a_word(client, running):
    response = await mint(client, boot=True)
    assert response.status_code == 200, response.text
    assert "$F --token-stdin" in response.json()["command"]

    assert (await mint(client)).json()["command"].count("--boot") == 0
    assert (await mint(client, boot="yes")).status_code == 400


def test_a_control_plane_url_with_shell_characters_is_refused():
    for bad in ("http://h:1/$(x)", "http://h:1/;rm", "http://h:1/a b", "http://h`x`"):
        with pytest.raises(ValueError):
            _command(bad)


async def test_the_binary_has_its_own_rate_budget(client, monkeypatch, tmp_path):
    from spark_pulse.agent import bundle as agent_bundle
    from spark_pulse.routers import agent_public

    agent_public._recent.clear()
    monkeypatch.setattr(agent_public, "BUNDLE_LIMIT", 1)
    binary = tmp_path / "a"
    binary.write_bytes(b"x")
    monkeypatch.setattr(agent_bundle, "agent_binary", lambda target="": binary)
    target = sorted(agent_bundle.TARGETS.values())[0]
    for _ in range(3):
        assert (await client.get(f"/agent/bin?platform={target}")).status_code == 200


def test_the_pasted_command_is_one_sh_c_that_parses():
    """Pasted into fish or csh it is one ``sh`` and one quoted word."""
    import shlex
    import subprocess

    command = _command()
    words = shlex.split(command)
    assert words[:2] == ["sh", "-c"] and len(words) == 3
    assert words[2].startswith("case ")
    # The whole line is valid POSIX sh, and so is what is inside the quotes.
    for source in (command, words[2]):
        checked = subprocess.run(["sh", "-n", "-c", source], capture_output=True)
        assert checked.returncode == 0, checked.stderr
    # A value that needs quoting survives both layers.
    odd = join.join_command(
        web_url="http://10.0.0.1:8100",
        control="10.0.0.1:8110",
        enroll_targets="10.0.0.1:8111",
        ca_pin="cGlu",
        bundles={},
        binaries={},
    )
    assert subprocess.run(["sh", "-n", "-c", odd], capture_output=True).returncode == 0


def _run_command_with_fake_curl(root, env_extra):
    """Run the printed command with a ``curl`` that records where it ran and
    fails, so nothing is fetched."""
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    record = root / "where"
    fake = bin_dir / "curl"
    fake.write_text(f'#!/bin/sh\npwd > "{record}"\nexit 22\n')
    fake.chmod(0o755)
    command = join.join_command(
        web_url="http://10.0.0.1:8100",
        control="10.0.0.1:8110",
        enroll_targets="10.0.0.1:8111",
        ca_pin="cGlu",
        bundles={t: "ab" * 32 for t in join._PLATFORMS_OF},
        binaries={t: "cd" * 32 for t in join._PLATFORMS_OF},
    )
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(root / "home"), **env_extra}
    done = subprocess.run(
        ["sh", "-c", command], env=env, capture_output=True, text=True, timeout=60
    )
    return done, record


def test_the_command_works_in_a_temporary_directory_it_removes(tmp_path):
    (tmp_path / "home").mkdir()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    done, record = _run_command_with_fake_curl(tmp_path, {"TMPDIR": str(scratch)})
    assert done.returncode != 0  # the fake curl failed
    ran_in = record.read_text().strip()
    assert os.path.realpath(ran_in).startswith(os.path.realpath(scratch))
    assert "spark-pulse-join." in ran_in
    assert list(scratch.iterdir()) == [], "removed on exit"


def test_a_temporary_directory_that_will_not_run_a_file_is_passed_over(tmp_path):
    (tmp_path / "home").mkdir()
    runtime = tmp_path / "run"
    runtime.mkdir()
    # A missing temporary directory stands in for a noexec one: the command
    # moves on to $XDG_RUNTIME_DIR, then ~/.cache.
    gone = str(tmp_path / "gone")
    done, record = _run_command_with_fake_curl(
        tmp_path, {"TMPDIR": gone, "XDG_RUNTIME_DIR": str(runtime)}
    )
    assert os.path.realpath(record.read_text().strip()).startswith(
        os.path.realpath(runtime)
    )
    assert list(runtime.iterdir()) == []
    cache = tmp_path / "home" / ".cache"
    cache.mkdir()
    done, record = _run_command_with_fake_curl(
        tmp_path, {"TMPDIR": gone, "XDG_RUNTIME_DIR": gone}
    )
    assert os.path.realpath(record.read_text().strip()).startswith(
        os.path.realpath(cache)
    )
    assert list(cache.iterdir()) == []
    # Nowhere to run from: the command says so and goes no further.
    (tmp_path / "home" / ".cache").rmdir()
    record.unlink()
    done, record = _run_command_with_fake_curl(
        tmp_path, {"TMPDIR": gone, "XDG_RUNTIME_DIR": gone}
    )
    assert done.returncode != 0 and not record.exists()
