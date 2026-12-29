"""Installing an agent from the browser: ``/host-key`` then ``/install``.

Through the real installer against the simulated fleet — the same node the
installer's own suite uses — with the app served in-process on the test's
event loop, so the control plane, the simulated node and its in-process agent
all share one loop and one hub.

What is asserted is the contract the Cluster page relies on: the host key is
shown before any secret moves, a secret is used once and kept nowhere, the
registry ends up saying what the hub says, and every refusal names its cause
with a status a form can act on.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from spark_pulse.agent import onboarding
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.bootstrap import UNIT_NAME
from spark_pulse.agent.bootstrap_transport import generate_keypair
from spark_pulse.agent.runtime import ControlPlaneRuntime
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry as mock_registry
from tests.agent_bootstrap_fixtures import (
    PASSWORD,
    SUDO_PASSWORD,
    USER,
    make_mac,
    make_node,
)

pytestmark = pytest.mark.asyncio

PEER_ID = "9f3c1a2b4d5e6f708192a3b4c5d6e7f8"  # the mock registry's seeded peer
CONTROL_ID = "c0ntr01plane00000000000000000001"


@pytest.fixture(autouse=True)
def clean_registry():
    mock_registry.reset()
    yield
    mock_registry.reset()


@pytest.fixture
async def fleet_hooks(agent_fleet, agent_bundle, monkeypatch):
    """Route the router's connector and bundle to the simulated fleet."""
    monkeypatch.setattr(onboarding, "connector_factory", lambda: agent_fleet)
    monkeypatch.setattr(onboarding, "bundle_factory", lambda: agent_bundle)
    return agent_fleet


@pytest.fixture
async def running(agent_server):
    """The app with a control-plane runtime installed, on this loop.

    The control node's registry address is set to loopback, which is what
    the test server's listener certificate is issued for: a peer dials the
    control node by that address, and the install refuses one the
    certificate does not cover.
    """
    mock_registry.update_node(CONTROL_ID, address="127.0.0.1")
    runtime = ControlPlaneRuntime(agent_server, asyncio.get_running_loop())
    with agent_runtime.use(runtime):
        yield runtime


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def peer_node(tmp_path, **kwargs):
    """A simulated node at the seeded peer's address."""
    peer = mock_registry.get_node(PEER_ID)
    return make_node(tmp_path, host=peer.address, **kwargs)


async def host_key(client) -> str:
    response = await client.get(f"/api/nodes/{PEER_ID}/host-key")
    assert response.status_code == 200, response.text
    return response.json()["fingerprint"]


# ── The host key ─────────────────────────────────────────────────────────────


async def test_the_host_key_is_shown_before_anything_is_sent(
    client, running, fleet_hooks, tmp_path
):
    node = fleet_hooks.add(peer_node(tmp_path))
    response = await client.get(f"/api/nodes/{PEER_ID}/host-key")
    assert response.status_code == 200
    body = response.json()
    assert body["fingerprint"] == node.host_key.fingerprint
    assert body["fingerprint"].startswith("SHA256:")
    assert body["host"] == node.host
    assert body["port"] == 22
    # Asking for the key is not a login: nothing ran on the node.
    assert node.commands == []


async def test_an_unreachable_node_is_a_502_from_the_host_key_on(
    client, running, fleet_hooks
):
    response = await client.get(f"/api/nodes/{PEER_ID}/host-key")
    assert response.status_code == 502
    assert "cannot reach" in response.json()["detail"]


async def test_the_control_node_has_no_agent_to_install(client, running, fleet_hooks):
    response = await client.post(f"/api/nodes/{CONTROL_ID}/install", json={})
    assert response.status_code == 400
    assert "its own agent" in response.json()["detail"]


async def test_an_unknown_node_is_a_404(client, running, fleet_hooks):
    assert (await client.get("/api/nodes/nope/host-key")).status_code == 404
    assert (await client.post("/api/nodes/nope/install", json={})).status_code == 404


# ── Installing ───────────────────────────────────────────────────────────────


async def test_a_password_install_leaves_a_connected_node_and_no_secret(
    client, running, fleet_hooks, tmp_path
):
    node = fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    fingerprint = await host_key(client)

    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": PASSWORD,
            "sudo_password": SUDO_PASSWORD,
            "host_key_fingerprint": fingerprint,
            "control_host": "127.0.0.1",
        },
    )
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["connected"] is True
    assert report["used_password"] is True
    assert report["node_id"] == PEER_ID, "the agent enrolled as the registry's node"
    assert report["steps"], "the report says what happened"

    # The secrets were used and are nowhere in what came back.
    text = json.dumps(report)
    assert PASSWORD not in text
    assert SUDO_PASSWORD not in text

    # The registry now says what the hub says: healthy, with the SSH user kept.
    assert report["node"]["state"] == "healthy"
    assert report["node"]["ssh_user"] == USER
    assert report["node"]["agent"]["enrolled"] is True
    assert report["node"]["agent"]["connected"] is True
    assert report["node"]["agent"]["current"] is True, "it runs the binary we ship"
    listed = (await client.get("/api/nodes")).json()
    peer = next(n for n in listed if n["id"] == PEER_ID)
    assert peer["state"] == "healthy"
    assert peer["agent"]["connected"] is True

    # The node holds the control plane's public key for every SSH after this.
    authorized = node.read(f"/home/{USER}/.ssh/authorized_keys", USER).decode()
    assert "spark-pulse-control-plane" in authorized


async def test_an_operator_key_with_a_passphrase_is_unlocked_here(
    client, running, fleet_hooks, tmp_path
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    private = ed25519.Ed25519PrivateKey.generate()
    locked = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.BestAvailableEncryption(b"open sesame"),
    )
    public = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )

    node = peer_node(tmp_path, password=None)
    node.users[USER].authorized_keys.add(public)
    fleet_hooks.add(node)
    fingerprint = await host_key(client)

    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "key",
            "private_key": locked.decode(),
            "passphrase": "open sesame",
            "host_key_fingerprint": fingerprint,
            "control_host": "127.0.0.1",
        },
    )
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["connected"] is True
    assert report["used_password"] is False
    assert "open sesame" not in json.dumps(report)
    # The operator's key opened the door; the control plane's key was left
    # behind so the next SSH does not need the operator's key again.
    authorized = node.read(f"/home/{USER}/.ssh/authorized_keys", USER).decode()
    assert "spark-pulse-control-plane" in authorized


async def test_the_control_planes_own_key_works_once_it_is_authorized(
    client, running, fleet_hooks, tmp_path
):
    from spark_pulse.agent.bootstrap import control_plane_keypair

    node = peer_node(tmp_path, password=None)
    node.users[USER].authorized_keys.add(
        control_plane_keypair(running.server).public_openssh
    )
    fleet_hooks.add(node)
    fingerprint = await host_key(client)

    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "control_plane_key",
            "host_key_fingerprint": fingerprint,
            "control_host": "127.0.0.1",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["connected"] is True


async def test_the_control_host_defaults_to_the_control_nodes_address(
    client, running, fleet_hooks, tmp_path
):
    """No ``control_host`` in the body: the control plane's own entry is it."""
    fleet_hooks.add(peer_node(tmp_path))
    fingerprint = await host_key(client)
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": PASSWORD,
            "host_key_fingerprint": fingerprint,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["connected"] is True


async def test_an_address_the_certificate_does_not_cover_is_refused_before_install(
    client, running, fleet_hooks, tmp_path
):
    """What the first peer in the field hit — at enrolment, with the agent
    already installed. Now it is refused here, naming the names that work."""
    node = fleet_hooks.add(peer_node(tmp_path))
    fingerprint = await host_key(client)
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": PASSWORD,
            "host_key_fingerprint": fingerprint,
            "control_host": "192.168.29.60",
        },
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "192.168.29.60" in detail
    assert "127.0.0.1" in detail and "localhost" in detail
    assert node.commands == [], "nothing was put on the node"


async def test_a_control_node_without_an_address_cannot_be_dialled(
    client, running, fleet_hooks, tmp_path
):
    mock_registry.update_node(CONTROL_ID, address="")
    fleet_hooks.add(peer_node(tmp_path))
    fingerprint = await host_key(client)
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": PASSWORD,
            "host_key_fingerprint": fingerprint,
        },
    )
    assert response.status_code == 400
    assert "control_host" in response.json()["detail"]


# ── Refusals ─────────────────────────────────────────────────────────────────


async def test_a_host_key_that_changed_is_refused_before_any_secret_moves(
    client, running, fleet_hooks, tmp_path
):
    node = fleet_hooks.add(peer_node(tmp_path))
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": PASSWORD,
            "host_key_fingerprint": "SHA256:not-what-the-node-offers",
        },
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert node.host_key.fingerprint in detail
    assert "nothing was sent" in detail
    assert node.commands == [] and node.uploads == []


async def test_a_wrong_password_is_a_422_and_nothing_ran(
    client, running, fleet_hooks, tmp_path
):
    node = fleet_hooks.add(peer_node(tmp_path))
    fingerprint = await host_key(client)
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": "not-the-password",
            "host_key_fingerprint": fingerprint,
        },
    )
    assert response.status_code == 422
    assert "refused the credentials" in response.json()["detail"]
    assert node.commands == []


async def test_a_key_that_cannot_be_read_is_a_400_that_says_why(
    client, running, fleet_hooks, tmp_path
):
    fleet_hooks.add(peer_node(tmp_path))
    fingerprint = await host_key(client)
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "key",
            "private_key": "ssh-ed25519 AAAA this is a public key, not a private one",
            "host_key_fingerprint": fingerprint,
        },
    )
    assert response.status_code == 400
    assert "not an OpenSSH or PEM private key" in response.json()["detail"]


async def test_a_key_the_node_does_not_know_is_a_422(
    client, running, fleet_hooks, tmp_path
):
    fleet_hooks.add(peer_node(tmp_path))
    fingerprint = await host_key(client)
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "key",
            "private_key": generate_keypair("stranger").private_openssh.decode(),
            "host_key_fingerprint": fingerprint,
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "body,missing",
    [
        (
            {"auth": "password", "password": "x", "host_key_fingerprint": "f"},
            "username",
        ),
        ({"username": "a", "password": "x", "host_key_fingerprint": "f"}, "auth"),
        (
            {"username": "a", "auth": "password", "password": "x"},
            "host_key_fingerprint",
        ),
        (
            {"username": "a", "auth": "password", "host_key_fingerprint": "f"},
            "password",
        ),
        ({"username": "a", "auth": "key", "host_key_fingerprint": "f"}, "private key"),
        (
            {"username": "a", "auth": "telepathy", "host_key_fingerprint": "f"},
            "auth must be one of",
        ),
        (
            {
                "username": "a",
                "auth": "control_plane_key",
                "host_key_fingerprint": "f",
                "port": 0,
            },
            "port",
        ),
        (
            {
                "username": "a",
                "auth": "control_plane_key",
                "host_key_fingerprint": "f",
                "scope": "root",
            },
            "scope",
        ),
    ],
)
async def test_an_incomplete_request_names_the_field(
    client, running, fleet_hooks, tmp_path, body, missing
):
    fleet_hooks.add(peer_node(tmp_path))
    response = await client.post(f"/api/nodes/{PEER_ID}/install", json=body)
    assert response.status_code == 400, response.text
    assert missing in response.json()["detail"]


async def test_without_the_transport_nothing_can_enrol(client, fleet_hooks, tmp_path):
    """No runtime installed: the answer is 503, not a traceback."""
    fleet_hooks.add(peer_node(tmp_path))
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": PASSWORD,
            "host_key_fingerprint": "SHA256:whatever",
        },
    )
    assert response.status_code == 503
    assert "transport is not running" in response.json()["detail"]


async def test_a_node_that_went_away_between_the_two_calls_is_a_502(
    client, running, fleet_hooks, tmp_path
):
    node = fleet_hooks.add(peer_node(tmp_path))
    fingerprint = await host_key(client)
    node.reachable = False
    response = await client.post(
        f"/api/nodes/{PEER_ID}/install",
        json={
            "username": USER,
            "auth": "password",
            "password": PASSWORD,
            "host_key_fingerprint": fingerprint,
        },
    )
    assert response.status_code == 502


async def test_the_listing_reads_agent_state_from_the_hub(client, running):
    """Without an agent the seeded peer is not enrolled, and says so."""
    listed = {n["id"]: n for n in (await client.get("/api/nodes")).json()}
    assert listed[PEER_ID]["agent"]["enrolled"] is False
    assert listed[PEER_ID]["agent"]["connected"] is False
    assert listed[PEER_ID]["state"] == "unknown", "what the registry last wrote"


async def test_the_listing_without_a_transport_reports_no_agent(client):
    listed = (await client.get("/api/nodes")).json()
    assert all(
        not n["agent"]["enrolled"] and not n["agent"]["connected"] for n in listed
    )


class TestAgentCurrency:
    """Whether a node runs what this control plane ships."""

    async def test_without_a_connection_nothing_is_claimed(self, client, running):
        listed = {n["id"]: n for n in (await client.get("/api/nodes")).json()}
        agent = listed[PEER_ID]["agent"]
        assert agent["version"] == ""
        assert agent["current"] is None
        assert agent["control_plane_version"]

    async def test_a_digest_we_ship_is_current_whatever_the_version_says(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent import bundle
        from spark_pulse.agent.hub import AgentConnection

        monkeypatch.setattr(
            bundle, "packaged_digests", lambda: {"aarch64-unknown-linux-musl": "abc123"}
        )
        _enrol(running, PEER_ID)
        running.hub.attach(
            AgentConnection(
                PEER_ID,
                agent_version="1.2.3",
                facts=pb.NodeFacts(agent_version="1.2.3", binary_sha256="abc123"),
            )
        )
        agent = {n["id"]: n for n in (await client.get("/api/nodes")).json()}[PEER_ID][
            "agent"
        ]
        assert agent == {
            "enrolled": True,
            "connected": True,
            "version": "1.2.3",
            "current": True,
            "control_plane_version": agent["control_plane_version"],
            "rolled_back": "",
            "updating": False,
            "runtime": {
                "name": "",
                "version": "",
                "rootless": False,
                "unknown": "",
                "cdi_devices": [],
            },
        }

    async def test_a_digest_we_do_not_ship_is_stale(self, client, running, monkeypatch):
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent import bundle
        from spark_pulse.agent.hub import AgentConnection
        from spark_pulse.version import __version__

        monkeypatch.setattr(
            bundle, "packaged_digests", lambda: {"aarch64-unknown-linux-musl": "abc123"}
        )
        _enrol(running, PEER_ID)
        running.hub.attach(
            AgentConnection(
                PEER_ID,
                agent_version=__version__,
                facts=pb.NodeFacts(agent_version=__version__, binary_sha256="0ther"),
            )
        )
        agent = {n["id"]: n for n in (await client.get("/api/nodes")).json()}[PEER_ID][
            "agent"
        ]
        assert agent["current"] is False, "the version matches and the bytes do not"

    async def test_an_agent_without_a_digest_is_judged_by_version(
        self, client, running
    ):
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.hub import AgentConnection
        from spark_pulse.version import __version__

        _enrol(running, PEER_ID)
        running.hub.attach(
            AgentConnection(
                PEER_ID,
                agent_version="0.9.0",
                facts=pb.NodeFacts(agent_version="0.9.0"),
            )
        )
        agent = {n["id"]: n for n in (await client.get("/api/nodes")).json()}[PEER_ID][
            "agent"
        ]
        assert agent["current"] is False
        running.hub.attach(
            AgentConnection(
                PEER_ID,
                agent_version=__version__,
                facts=pb.NodeFacts(agent_version=__version__),
            )
        )
        agent = {n["id"]: n for n in (await client.get("/api/nodes")).json()}[PEER_ID][
            "agent"
        ]
        assert agent["current"] is True


class TestContainerRuntime:
    """Which container runtime a node's agent reports (#166)."""

    async def test_without_a_connection_there_is_nothing_to_report(
        self, client, running
    ):
        listed = {n["id"]: n for n in (await client.get("/api/nodes")).json()}
        assert listed[PEER_ID]["agent"]["runtime"] is None

    async def test_a_rootless_podman_node_says_so(self, client, running):
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.hub import AgentConnection

        _enrol(running, PEER_ID)
        running.hub.attach(
            AgentConnection(
                PEER_ID,
                facts=pb.NodeFacts(
                    docker_version="4.9.3",
                    container_runtime="podman",
                    runtime_version="4.9.3",
                    rootless=True,
                    cdi_devices=["nvidia.com/gpu=0", "nvidia.com/gpu=all"],
                ),
            )
        )
        agent = {n["id"]: n for n in (await client.get("/api/nodes")).json()}[PEER_ID][
            "agent"
        ]
        assert agent["runtime"] == {
            "name": "podman",
            "version": "4.9.3",
            "rootless": True,
            "unknown": "",
            "cdi_devices": ["nvidia.com/gpu=0", "nvidia.com/gpu=all"],
        }

    async def test_an_older_agents_facts_parse_with_the_runtime_unknown(
        self, client, running
    ):
        """Bytes from before the fields existed: unknown, never Docker."""
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.hub import AgentConnection

        old = pb.NodeFacts(agent_version="1.35.2", docker_version="29.2.1")
        _enrol(running, PEER_ID)
        running.hub.attach(
            AgentConnection(
                PEER_ID, facts=pb.NodeFacts.FromString(old.SerializeToString())
            )
        )
        agent = {n["id"]: n for n in (await client.get("/api/nodes")).json()}[PEER_ID][
            "agent"
        ]
        assert agent["runtime"]["name"] == ""
        assert agent["runtime"]["rootless"] is False


def _enrol(runtime, node_id: str) -> None:
    """Put an accepted row in the ledger so the node counts as enrolled."""
    import time

    runtime.server.ledger.record_issue(
        node_id, public_key_fingerprint="fp", not_after=time.time() + 3600
    )


class TestDoctor:
    """The doctor, exposed on the node routes."""

    async def test_diagnose_is_read_only_and_returns_the_report(
        self, client, running, fleet_hooks, tmp_path, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor

        captured = {}

        async def fake_diagnose(
            server,
            node_id,
            *,
            access=None,
            connector=None,
            tunings=(),
            auth_enabled=False,
        ):
            captured["node_id"] = node_id
            captured["access"] = access
            report = node_doctor.DoctorReport(
                node_id=node_id, channels=["ssh", "agent"]
            )
            report.add(node_doctor.Finding("unit", "ok", "active", "ssh"))
            report.add(
                node_doctor.Finding(
                    "docker-socket",
                    "broken",
                    "not in the docker group",
                    channel="ssh",
                    verdict=node_doctor.FIXABLE,
                    remedy="usermod -aG docker",
                )
            )
            return report

        monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
        response = await client.get(f"/api/nodes/{PEER_ID}/doctor")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["node_id"] == PEER_ID
        assert body["healthy"] is False
        assert {f["check"] for f in body["findings"]} == {"unit", "docker-socket"}
        assert captured["node_id"] == PEER_ID
        assert captured["access"].username == "spark", "the registry's SSH user"

    async def test_diagnose_a_node_without_an_ssh_user_runs_agent_only(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor

        mock_registry.update_node(PEER_ID, ssh_user="")
        seen = {}

        async def fake_diagnose(
            server,
            node_id,
            *,
            access=None,
            connector=None,
            tunings=(),
            auth_enabled=False,
        ):
            seen["access"] = access
            return node_doctor.DoctorReport(node_id=node_id)

        monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
        response = await client.get(f"/api/nodes/{PEER_ID}/doctor")
        assert response.status_code == 200
        assert seen["access"] is None, "no SSH user, so the agent channel alone"

    async def test_diagnose_the_control_node_reports_the_registry_id(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor

        async def fake_diagnose(
            server,
            node_id,
            *,
            access=None,
            connector=None,
            tunings=(),
            auth_enabled=False,
        ):
            # The report carries the internal target id, which for the control
            # node is not the registry id the caller clicked.
            return node_doctor.DoctorReport(node_id=node_id or "internal-cp-id")

        monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
        body = (await client.get(f"/api/nodes/{CONTROL_ID}/doctor")).json()
        assert body["node_id"] == CONTROL_ID, "the id the row is keyed on"

    async def test_diagnose_an_unknown_node_is_a_404(self, client, running):
        assert (await client.get("/api/nodes/nope/doctor")).status_code == 404

    async def test_diagnose_without_a_transport_is_a_503(self, client):
        assert (await client.get(f"/api/nodes/{PEER_ID}/doctor")).status_code == 503

    async def test_treat_repairs_and_passes_the_sudo_password(
        self, client, running, fleet_hooks, tmp_path, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor

        seen = {}

        async def fake_treat(
            server,
            node_id,
            *,
            access,
            connector=None,
            sudo_password_prompt=None,
            tunings=(),
            apply=(),
            restore=(),
            fixes=(),
            unfixes=(),
            install_helper=False,
            auth_enabled=False,
            force=(),
            progress=None,
        ):
            seen["node_id"] = node_id
            seen["named"] = (list(apply), list(restore))
            seen["sudo"] = (
                await sudo_password_prompt("?") if sudo_password_prompt else None
            )
            report = node_doctor.DoctorReport(node_id=node_id)
            report.add(node_doctor.Finding("docker-socket", "ok", "reachable", "ssh"))
            report.repairs.append(
                node_doctor.Repair(
                    "docker-socket", "usermod -aG docker", True, "added and applied"
                )
            )
            return report

        monkeypatch.setattr(node_doctor, "treat", fake_treat)
        response = await client.post(
            f"/api/nodes/{PEER_ID}/doctor", json={"sudo_password": "s3cret"}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["healthy"] is True
        assert body["repairs"][0]["applied"] is True
        assert seen["sudo"] == "s3cret"
        assert "s3cret" not in response.text

    async def test_treat_names_the_clean_ups_to_apply_and_restore(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor
        from spark_pulse.config import config

        seen = {}

        async def fake_treat(server, node_id, *, access, **kwargs):
            seen.update(kwargs)
            return node_doctor.DoctorReport(node_id=node_id)

        monkeypatch.setattr(node_doctor, "treat", fake_treat)
        monkeypatch.setitem(config._data, "memory", {"node_tuning": ["desktop"]})
        response = await client.post(
            f"/api/nodes/{PEER_ID}/doctor",
            json={"apply": ["desktop"], "restore": ["bluetooth"]},
        )
        assert response.status_code == 200, response.text
        assert seen["apply"] == ["desktop"]
        assert seen["restore"] == ["bluetooth"]
        assert seen["tunings"] == ["desktop"]

    async def test_treat_installs_the_helper_only_when_apply_names_it(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor

        seen = {}

        async def fake_treat(server, node_id, *, access, **kwargs):
            seen.update(kwargs)
            return node_doctor.DoctorReport(node_id=node_id)

        monkeypatch.setattr(node_doctor, "treat", fake_treat)
        await client.post(f"/api/nodes/{PEER_ID}/doctor", json={})
        assert seen["install_helper"] is False
        # `force` names the checks the operator decides about, none by default.
        assert seen["force"] == []
        await client.post(
            f"/api/nodes/{PEER_ID}/doctor", json={"force": ["docker-socket"]}
        )
        assert seen["force"] == ["docker-socket"]
        bad = await client.post(f"/api/nodes/{PEER_ID}/doctor", json={"force": True})
        assert bad.status_code == 400
        response = await client.post(
            f"/api/nodes/{PEER_ID}/doctor", json={"apply": ["helper"]}
        )
        assert response.status_code == 200, response.text
        assert seen["install_helper"] is True
        # It is the helper, not a clean-up: no tuning is applied by naming it.
        assert seen["apply"] == []

    async def test_treat_refuses_a_clean_up_it_does_not_know(self, client, running):
        response = await client.post(
            f"/api/nodes/{PEER_ID}/doctor", json={"apply": ["avahi"]}
        )
        assert response.status_code == 400
        assert "avahi" in response.json()["detail"]
        response = await client.post(
            f"/api/nodes/{PEER_ID}/doctor", json={"restore": "desktop"}
        )
        assert response.status_code == 400

    async def test_diagnose_looks_only_at_the_selected_clean_ups(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor
        from spark_pulse.config import config

        seen = {}

        async def fake_diagnose(server, node_id, *, tunings=(), **kwargs):
            seen["tunings"] = list(tunings)
            return node_doctor.DoctorReport(node_id=node_id)

        monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
        await client.get(f"/api/nodes/{PEER_ID}/doctor")
        assert seen["tunings"] == [], "nothing selected, nothing looked at"
        monkeypatch.setitem(
            config._data, "memory", {"node_tuning": ["snapd", "desktop"]}
        )
        await client.get(f"/api/nodes/{PEER_ID}/doctor")
        assert seen["tunings"] == ["desktop", "snapd"]

    async def test_treat_a_node_without_an_ssh_user_is_not_refused(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor

        seen = {}

        async def fake_treat(server, node_id, *, access, **kwargs):
            seen["access"] = access
            return node_doctor.DoctorReport(node_id=node_id)

        monkeypatch.setattr(node_doctor, "treat", fake_treat)
        mock_registry.update_node(PEER_ID, ssh_user="")
        response = await client.post(f"/api/nodes/{PEER_ID}/doctor", json={})
        assert response.status_code == 200, response.text
        assert seen["access"] is None, "the helper needs no SSH user"

    async def test_the_control_node_is_treated_like_a_peer(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent import doctor as node_doctor

        seen = {}

        async def fake_treat(server, node_id, *, access, **kwargs):
            seen["node_id"] = node_id
            seen["access"] = access
            return node_doctor.DoctorReport(node_id=node_id)

        monkeypatch.setattr(node_doctor, "treat", fake_treat)
        response = await client.post(f"/api/nodes/{CONTROL_ID}/doctor", json={})
        assert response.status_code == 200, response.text
        assert seen["access"] is None


# ── The helper rides along with the browser onboarding (#250) ───────────────


async def _install_body(client):
    return {
        "username": USER,
        "auth": "password",
        "password": PASSWORD,
        "sudo_password": SUDO_PASSWORD,
        "host_key_fingerprint": await host_key(client),
        "control_host": "127.0.0.1",
    }


async def test_the_browser_onboarding_installs_the_helper_when_one_is_shipped(
    client, running, fleet_hooks, tmp_path, monkeypatch
):
    from spark_pulse.agent import bootstrap

    built = tmp_path / "helper"
    built.write_bytes(b"fake helper")
    monkeypatch.setattr(bootstrap, "helper_binary", lambda _target: built)
    # The bundle is what carries the helper to the node now (#361).
    from spark_pulse.agent.bundle import build_bundle, host_target

    stand_in = tmp_path / "agent"
    stand_in.write_bytes(b"#!/bin/sh\nexit 0\n")
    shipped = build_bundle(target=host_target(), binary=stand_in, helper=built)
    monkeypatch.setattr(onboarding, "bundle_factory", lambda: shipped)
    node = fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))

    response = await client.post(
        f"/api/nodes/{PEER_ID}/install", json=await _install_body(client)
    )
    assert response.status_code == 200, response.text
    assert response.json()["helper"]["status"] == "installed"
    assert node.exists("/etc/systemd/system/spark-pulse-helper.socket")
    assert node.exists("/etc/systemd/system/spark-pulse-actions.socket")


async def test_the_browser_onboarding_reports_a_skipped_helper_with_its_reason(
    client, running, fleet_hooks, tmp_path, monkeypatch
):
    from spark_pulse.agent import bootstrap

    monkeypatch.setattr(bootstrap, "helper_binary", lambda _target: None)
    fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))

    response = await client.post(
        f"/api/nodes/{PEER_ID}/install", json=await _install_body(client)
    )
    assert response.status_code == 200, response.text
    helper = response.json()["helper"]
    assert helper["status"] == "skipped" and helper["reason"]


async def test_force_helper_is_read_from_the_request_and_passed_to_the_installer(
    client, running, fleet_hooks, tmp_path, monkeypatch
):
    seen = {}

    async def fake_install(server, **kwargs):
        seen.update(kwargs)
        from spark_pulse.agent.bootstrap import InstallReport

        return InstallReport(host=kwargs["host"], username=kwargs["username"])

    monkeypatch.setattr(onboarding, "install_agent", fake_install)
    fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    body = await _install_body(client)

    await client.post(f"/api/nodes/{PEER_ID}/install", json=body)
    assert seen["force_helper"] is False and seen["install_helper"] is True

    await client.post(
        f"/api/nodes/{PEER_ID}/install", json={**body, "force_helper": True}
    )
    assert seen["force_helper"] is True


async def test_a_control_only_install_dials_the_advertised_address(
    client, agent_server, fleet_hooks, tmp_path, monkeypatch
):
    """With no control row (#279) the node dials the address this machine advertises."""
    from spark_pulse import tools

    monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
    mock_registry.reset()
    assert mock_registry.self_node() is None
    monkeypatch.setattr(tools.discovery, "detect_local_ip", lambda: "127.0.0.1")

    seen = {}
    real = onboarding.onboard

    async def spy(*args, **kwargs):
        seen["control_host"] = kwargs.get("control_host")
        return await real(*args, **kwargs)

    monkeypatch.setattr(onboarding, "onboard", spy)
    runtime = ControlPlaneRuntime(agent_server, asyncio.get_running_loop())
    with agent_runtime.use(runtime):
        fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
        fingerprint = await host_key(client)
        response = await client.post(
            f"/api/nodes/{PEER_ID}/install",
            json={
                "username": USER,
                "auth": "password",
                "password": PASSWORD,
                "sudo_password": SUDO_PASSWORD,
                "host_key_fingerprint": fingerprint,
            },
        )
    assert response.status_code == 200, response.text
    assert seen["control_host"] == "127.0.0.1"


async def test_a_control_only_install_with_no_address_at_all_is_a_400(
    client, agent_server, fleet_hooks, tmp_path, monkeypatch
):
    from spark_pulse import tools

    monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
    mock_registry.reset()
    monkeypatch.setattr(tools.discovery, "detect_local_ip", lambda: None)
    runtime = ControlPlaneRuntime(agent_server, asyncio.get_running_loop())
    with agent_runtime.use(runtime):
        fleet_hooks.add(peer_node(tmp_path))
        fingerprint = await host_key(client)
        response = await client.post(
            f"/api/nodes/{PEER_ID}/install",
            json={
                "username": USER,
                "auth": "password",
                "password": PASSWORD,
                "host_key_fingerprint": fingerprint,
            },
        )
    assert response.status_code == 400
    assert "no address" in response.json()["detail"]


# ── The doctor's history (#272) ──────────────────────────────────────────────


def _fake_report(node_id, status="broken"):
    from spark_pulse.agent import doctor as node_doctor

    report = node_doctor.DoctorReport(node_id=node_id)
    report.add(node_doctor.Finding("linger", status, "linger is " + status, "ssh"))
    return report


async def test_a_treat_and_a_read_leave_history_that_the_route_serves(
    client, running, monkeypatch
):
    from spark_pulse.agent import doctor as node_doctor

    async def fake_diagnose(server, node_id, **kwargs):
        return _fake_report(node_id)

    async def fake_treat(server, node_id, *, sudo_password_prompt=None, **kwargs):
        password = await sudo_password_prompt("?")
        report = _fake_report(node_id, "ok")
        report.repairs.append(
            node_doctor.Repair(
                "linger", "enable-linger", True, f"via {password}", "helper"
            )
        )
        return report

    monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
    monkeypatch.setattr(node_doctor, "treat", fake_treat)
    await client.get(f"/api/nodes/{PEER_ID}/doctor")
    await client.post(f"/api/nodes/{PEER_ID}/doctor", json={"sudo_password": "s3cret"})

    response = await client.get(f"/api/nodes/{PEER_ID}/doctor/history")
    assert response.status_code == 200, response.text
    body = response.json()
    assert [e["kind"] for e in body["events"]] == ["repair", "treat", "diagnose"]
    repair = body["events"][0]
    assert (repair["via"], repair["applied"], repair["trigger"]) == (
        "helper",
        True,
        "manual",
    )
    assert "s3cret" not in response.text
    assert body["max_per_node"] == 500 and body["retention_days"] == 90

    limited = (await client.get(f"/api/nodes/{PEER_ID}/doctor/history?limit=1")).json()
    assert len(limited["events"]) == 1 and limited["total"] == 3
    assert (await client.get("/api/nodes/nope/doctor/history")).status_code == 404


async def test_a_failing_history_write_does_not_fail_the_doctor(
    client, running, monkeypatch
):
    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.tools import doctor_history

    async def fake_diagnose(server, node_id, **kwargs):
        return _fake_report(node_id)

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
    monkeypatch.setattr(doctor_history, "session_scope", boom)
    assert (await client.get(f"/api/nodes/{PEER_ID}/doctor")).status_code == 200


async def test_removing_a_node_removes_its_doctor_history(client, running):
    from spark_pulse.tools import doctor_history

    doctor_history.record_transition(PEER_ID, "c", "ok", "broken")
    assert doctor_history.history(PEER_ID)["total"] == 1
    assert (await client.delete(f"/api/nodes/{PEER_ID}")).status_code == 200
    assert doctor_history.history(PEER_ID)["total"] == 0


async def test_a_treat_that_raises_is_still_recorded(client, running, monkeypatch):
    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.agent.bootstrap import BootstrapError
    from spark_pulse.tools import doctor_history

    async def fake_treat(server, node_id, **kwargs):
        raise BootstrapError("the node dropped mid-repair")

    monkeypatch.setattr(node_doctor, "treat", fake_treat)
    response = await client.post(f"/api/nodes/{PEER_ID}/doctor", json={})
    assert response.status_code == 502
    row = doctor_history.history(PEER_ID)["events"][0]
    assert row["kind"] == "treat" and "dropped mid-repair" in row["detail"]


def test_an_mcp_call_is_attributed_to_the_principal_it_carries(monkeypatch):
    from types import SimpleNamespace

    from spark_pulse import mcp_auth
    from spark_pulse.routers.nodes import _caller

    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
    principal = {"sub": "op-1", "email": "op-1@example.test"}
    request = SimpleNamespace(
        state=SimpleNamespace(user=principal),
        headers=mcp_auth.internal_headers(principal),
    )
    assert _caller(request) == {"trigger": "mcp", "principal": "op-1@example.test"}
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "false")
    assert _caller(request)["principal"] == ""


async def test_a_treat_that_never_reached_the_node_says_nothing_was_changed(
    client, running, monkeypatch
):
    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.agent.bootstrap_transport import Unreachable
    from spark_pulse.tools import doctor_history

    async def fake_treat(server, node_id, *, progress=None, **kwargs):
        progress["steps_started"] = False  # only reads had run
        raise Unreachable("connection refused")

    monkeypatch.setattr(node_doctor, "treat", fake_treat)
    assert (
        await client.post(f"/api/nodes/{PEER_ID}/doctor", json={})
    ).status_code == 502
    row = doctor_history.history(PEER_ID)["events"][0]
    assert "nothing was changed" in row["detail"]


async def test_a_stalled_history_write_does_not_hold_the_dialog(
    client, running, monkeypatch
):
    import threading

    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.routers import nodes as nodes_router
    from spark_pulse.tools import doctor_history

    async def fake_diagnose(server, node_id, **kwargs):
        return node_doctor.DoctorReport(node_id=node_id)

    release = threading.Event()

    def stuck(*args, **kwargs):
        release.wait(5)
        return False

    monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
    monkeypatch.setattr(doctor_history, "record_diagnose", stuck)
    monkeypatch.setattr(nodes_router, "HISTORY_WRITE_SECONDS", 0.05)
    try:
        response = await asyncio.wait_for(
            client.get(f"/api/nodes/{PEER_ID}/doctor"), timeout=3
        )
        assert response.status_code == 200
    finally:
        release.set()


async def test_a_doctor_call_over_mcp_with_auth_on_is_attributed(
    client, running, monkeypatch
):
    from spark_pulse import oauth_store
    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.tools import doctor_history

    async def fake_diagnose(server, node_id, **kwargs):
        report = node_doctor.DoctorReport(node_id=node_id)
        report.add(node_doctor.Finding("unit", "broken", "down", channel="agent"))
        return report

    monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
    token = oauth_store.issue_tokens(
        client_id="sp-test",
        scope="mcp",
        resource="http://test/mcp",
        user={"sub": "op-1", "email": "op-1@example.test"},
    )["access_token"]
    modern = "2026-07-28"
    response = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "diagnose_node",
                "arguments": {"node_id": PEER_ID},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": modern,
                    "io.modelcontextprotocol/clientCapabilities": {},
                    "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                },
            },
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": modern,
            "Mcp-Method": "tools/call",
            "Mcp-Name": "diagnose_node",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["isError"] is False
    row = doctor_history.history(PEER_ID)["events"][0]
    assert row["trigger"] == "mcp" and row["principal"] == "op-1@example.test"


async def test_a_treat_that_never_said_how_far_it_got_may_have_changed_the_node(
    client, running, monkeypatch
):
    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.agent.bootstrap_transport import Unreachable
    from spark_pulse.tools import doctor_history

    async def fake_treat(server, node_id, **kwargs):
        raise Unreachable("connection dropped")

    monkeypatch.setattr(node_doctor, "treat", fake_treat)
    assert (
        await client.post(f"/api/nodes/{PEER_ID}/doctor", json={})
    ).status_code == 502
    row = doctor_history.history(PEER_ID)["events"][0]
    assert "may have been changed" in row["detail"]


async def test_a_treat_dropped_after_its_first_step_may_have_changed_the_node(
    client, running, monkeypatch
):
    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.agent.bootstrap_transport import Unreachable
    from spark_pulse.tools import doctor_history

    async def fake_treat(server, node_id, *, progress=None, **kwargs):
        progress["steps_started"] = True
        raise Unreachable("connection dropped")

    monkeypatch.setattr(node_doctor, "treat", fake_treat)
    assert (
        await client.post(f"/api/nodes/{PEER_ID}/doctor", json={})
    ).status_code == 502
    row = doctor_history.history(PEER_ID)["events"][0]
    assert "may have been changed" in row["detail"]
    assert "nothing was changed" not in row["detail"]


async def test_a_reading_arriving_during_a_pending_write_is_written_after_it(
    client, running, monkeypatch
):
    import threading

    from spark_pulse.agent import doctor as node_doctor
    from spark_pulse.routers import nodes as nodes_router
    from spark_pulse.tools import doctor_history

    readings = iter(["first", "second"])

    async def fake_diagnose(server, node_id, **kwargs):
        report = node_doctor.DoctorReport(node_id=node_id)
        report.host = next(readings)
        return report

    written: list[str] = []
    release = threading.Event()

    def record(node_id, payload, **kwargs):
        if not written:
            release.wait(5)
        written.append(payload["host"])
        return True

    monkeypatch.setattr(node_doctor, "diagnose", fake_diagnose)
    monkeypatch.setattr(doctor_history, "record_diagnose", record)
    monkeypatch.setattr(nodes_router, "HISTORY_WRITE_SECONDS", 0.05)
    try:
        assert (await client.get(f"/api/nodes/{PEER_ID}/doctor")).status_code == 200
        assert (await client.get(f"/api/nodes/{PEER_ID}/doctor")).status_code == 200
    finally:
        release.set()
    for _ in range(100):
        if len(written) == 2:
            break
        await asyncio.sleep(0.05)
    assert written == ["first", "second"]


# ── The helper, on its own (POST /helper/install) ────────────────────────────


@pytest.fixture
def helper_shipped(tmp_path, monkeypatch):
    """This control plane ships a helper for the simulated node's platform."""
    from spark_pulse.agent import bootstrap
    from spark_pulse.agent.bundle import build_bundle, host_target

    built = tmp_path / "helper"
    built.write_bytes(b"fake helper")
    monkeypatch.setattr(bootstrap, "helper_binary", lambda _target: built)
    stand_in = tmp_path / "agent"
    stand_in.write_bytes(b"#!/bin/sh\nexit 0\n")
    shipped = build_bundle(target=host_target(), binary=stand_in, helper=built)
    monkeypatch.setattr(onboarding, "bundle_factory", lambda: shipped)
    _agent_runs_as(monkeypatch, USER)


def _agent_runs_as(monkeypatch, user):
    """What the node's agent says of the account it runs as; "" is no answer."""
    from spark_pulse.agent import doctor

    async def who(_server, _node_id):
        return user

    monkeypatch.setattr(doctor, "agent_user_of", who)


async def _helper_body(client, node_id=PEER_ID, **over):
    key = await client.get(f"/api/nodes/{node_id}/host-key")
    assert key.status_code == 200, key.text
    return {
        "username": USER,
        "auth": "password",
        "password": PASSWORD,
        "sudo_password": SUDO_PASSWORD,
        "host_key_fingerprint": key.json()["fingerprint"],
        **over,
    }


@pytest.mark.parametrize("node_id", [PEER_ID, CONTROL_ID])
async def test_the_helper_is_installed_over_ssh_on_any_node_and_leaves_no_secret(
    client, running, fleet_hooks, tmp_path, helper_shipped, node_id
):
    host = mock_registry.get_node(node_id).address
    node = fleet_hooks.add(make_node(tmp_path, host=host, sudo_password=SUDO_PASSWORD))
    response = await client.post(
        f"/api/nodes/{node_id}/helper/install", json=await _helper_body(client, node_id)
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "installed"
    assert node.exists("/etc/systemd/system/spark-pulse-actions.socket")
    # The agent was not touched, and no key was left to log in with later.
    assert not node.exists(f"/home/{USER}/.ssh/authorized_keys")

    history = (await client.get(f"/api/nodes/{node_id}/doctor/history")).json()
    repair = next(e for e in history["events"] if e["kind"] == "repair")
    assert (repair["check"], repair["via"], repair["applied"]) == (
        "helper",
        "ssh",
        True,
    )
    for text in (response.text, json.dumps(history)):
        assert PASSWORD not in text and SUDO_PASSWORD not in text


async def test_the_helper_is_installed_on_a_mac(
    client, running, fleet_hooks, tmp_path, helper_shipped, monkeypatch
):
    from spark_pulse import tools

    monkeypatch.setattr(tools.node_facts, "is_mac", lambda node_id: node_id == PEER_ID)
    host = mock_registry.get_node(PEER_ID).address
    node = fleet_hooks.add(make_mac(tmp_path, host=host, sudo_password=SUDO_PASSWORD))
    response = await client.post(
        f"/api/nodes/{PEER_ID}/helper/install", json=await _helper_body(client)
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "installed", response.text
    assert node.exists("/Library/LaunchDaemons/com.sparkpulse.helper.actions.plist")


async def test_the_login_password_stands_in_for_sudo(
    client, running, fleet_hooks, tmp_path, helper_shipped
):
    fleet_hooks.add(peer_node(tmp_path, sudo_password=PASSWORD))
    body = await _helper_body(client)
    del body["sudo_password"]
    response = await client.post(f"/api/nodes/{PEER_ID}/helper/install", json=body)
    assert response.json()["status"] == "installed", response.text


async def test_the_helper_is_told_the_agents_user_not_the_login(
    client, running, fleet_hooks, tmp_path, helper_shipped, monkeypatch
):
    _agent_runs_as(monkeypatch, "sparky")
    node = fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    await client.post(
        f"/api/nodes/{PEER_ID}/helper/install", json=await _helper_body(client)
    )
    ran = [str(c) for c in node.commands if "--agent-user" in str(c)]
    assert ran and all("--agent-user sparky" in c for c in ran)


async def test_a_wrong_sudo_password_is_a_failed_install_that_says_so(
    client, running, fleet_hooks, tmp_path, helper_shipped
):
    node = fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    response = await client.post(
        f"/api/nodes/{PEER_ID}/helper/install",
        json=await _helper_body(client, sudo_password="nope"),
    )
    body = response.json()
    assert response.status_code == 200 and body["status"] == "failed"
    assert "password" in body["reason"]
    assert not node.exists("/etc/systemd/system/spark-pulse-actions.socket")


async def test_a_silent_agent_is_not_guessed_from_another_sudoers_login(
    client, running, fleet_hooks, tmp_path, helper_shipped, monkeypatch
):
    _agent_runs_as(monkeypatch, "")
    node = fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    url = f"/api/nodes/{PEER_ID}/helper/install"
    body = await _helper_body(client)
    refused = await client.post(url, json=body)
    assert refused.status_code == 502
    assert f"not installed under {USER}" in refused.json()["detail"]
    assert not node.exists("/etc/systemd/system/spark-pulse-actions.socket")

    # Installed under this login, the login is the agent's user after all.
    unit = node.path(f"/home/{USER}/.config/systemd/user/{UNIT_NAME}", USER)
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Unit]")
    assert (await client.post(url, json=body)).json()["status"] == "installed"


async def test_a_refused_login_is_in_the_history_without_its_secrets(
    client, running, fleet_hooks, tmp_path, helper_shipped
):
    fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    body = await _helper_body(client, password="mistyped-secret")
    response = await client.post(f"/api/nodes/{PEER_ID}/helper/install", json=body)
    assert response.status_code == 422
    history = (await client.get(f"/api/nodes/{PEER_ID}/doctor/history")).json()
    (row,) = [e for e in history["events"] if e["kind"] == "treat"]
    assert "helper install" in row["detail"] and "nothing was changed" in row["detail"]
    assert "mistyped-secret" not in json.dumps(history)


async def test_a_helper_install_is_refused_before_a_secret_moves(
    client, running, fleet_hooks, tmp_path, helper_shipped, monkeypatch
):
    _agent_runs_as(monkeypatch, "")
    node = fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    url = f"/api/nodes/{PEER_ID}/helper/install"
    body = await _helper_body(client)

    changed = await client.post(url, json={**body, "host_key_fingerprint": "SHA256:x"})
    assert changed.status_code == 409 and "host key" in changed.json()["detail"]
    root = await client.post(url, json={**body, "username": "root"})
    assert root.status_code == 502 and "not as root" in root.json()["detail"]
    assert (await client.post(url, json={})).status_code == 400
    assert (
        await client.post("/api/nodes/nope/helper/install", json=body)
    ).status_code == 404
    assert node.commands == []

    _agent_runs_as(monkeypatch, USER)
    # A wrong SSH password is not this app's own 401, which signs the page out.
    wrong = await client.post(url, json={**body, "password": "nope"})
    assert wrong.status_code == 422


async def test_a_reinstall_waits_for_the_helpers_own_update(
    client, running, fleet_hooks, tmp_path, helper_shipped
):
    from spark_pulse.tools import agent_update

    fleet_hooks.add(peer_node(tmp_path, sudo_password=SUDO_PASSWORD))
    url = f"/api/nodes/{PEER_ID}/helper/install"
    body = await _helper_body(client)
    release = agent_update.claim_helper(PEER_ID)
    try:
        assert (await client.post(url, json=body)).status_code == 409
        # And the updater does not sit waiting for it: the next pass has it.
        peer = mock_registry.get_node(PEER_ID)
        assert agent_update.update_helper(peer)["state"] == "pending"
    finally:
        release()
    assert (await client.post(url, json=body)).json()["status"] == "installed"


class TestRuntimeUnknown:
    async def test_a_runtime_that_could_not_be_read_says_why_and_is_not_none(
        self, client, running
    ):
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.hub import AgentConnection

        _enrol(running, PEER_ID)
        running.hub.attach(
            AgentConnection(
                PEER_ID,
                facts=pb.NodeFacts(
                    container_runtime_unknown="the container daemon accepted a "
                    "connection and did not answer within 3s"
                ),
            )
        )
        agent = {n["id"]: n for n in (await client.get("/api/nodes")).json()}[PEER_ID][
            "agent"
        ]
        assert agent["runtime"]["name"] == ""
        assert "did not answer" in agent["runtime"]["unknown"]
