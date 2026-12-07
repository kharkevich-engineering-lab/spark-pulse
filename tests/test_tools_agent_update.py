"""Updating a node's agent over its stream, and the auto-update sweep."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.hub import AgentConnection
from spark_pulse.agent.runtime import ControlPlaneRuntime
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry as mock_registry

pytestmark = pytest.mark.asyncio

PEER_ID = "9f3c1a2b4d5e6f708192a3b4c5d6e7f8"
CONTROL_ID = "c0ntr01plane00000000000000000001"


@pytest.fixture(autouse=True)
def clean_registry():
    mock_registry.reset()
    yield
    mock_registry.reset()


@pytest.fixture
async def running(agent_server):
    runtime = ControlPlaneRuntime(agent_server, asyncio.get_running_loop())
    with agent_runtime.use(runtime):
        yield runtime


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def real_agent_update():
    import importlib

    return importlib.import_module("spark_pulse.tools.agent_update")


class FakeService:
    def __init__(self, sink, version="9.9.9", restarting=True, raises=None):
        self.sink = sink
        self.version = version
        self.restarting = restarting
        self.raises = raises

    def install_bundle(self, tarball, dir_name, version):
        self.sink.append(
            {"dir_name": dir_name, "version": version, "size": len(tarball)}
        )
        if self.raises:
            raise self.raises
        return pb.BundleInstalled(
            version=self.version, path=f"/x/{dir_name}", restarting=self.restarting
        )


def patch(monkeypatch, **kw):
    # update_node resolves through the switched node_service, which is the mock
    # under simulation — so that is where the fake service goes.
    from spark_pulse.mock import node_service as ns

    au = real_agent_update()
    sink = []
    monkeypatch.setattr(ns, "service_for", lambda node, **_: FakeService(sink, **kw))
    # a bundle without needing a real binary
    monkeypatch.setattr(
        au,
        "_bundle_for",
        lambda target: type(
            "B", (), {"data": b"BUNDLE", "name": "9.9.9-deadbeef", "version": "9.9.9"}
        )(),
    )
    return sink


class TestUpdateRoute:
    async def test_the_control_node_is_refused(self, client, running):
        r = await client.post(f"/api/nodes/{CONTROL_ID}/update")
        assert r.status_code == 400
        assert "control node" in r.json()["detail"]

    async def test_an_unknown_node_is_404(self, client, running):
        assert (await client.post("/api/nodes/nope/update")).status_code == 404

    async def test_without_a_transport_is_503(self, client):
        assert (await client.post(f"/api/nodes/{PEER_ID}/update")).status_code == 503

    async def test_a_peer_is_updated_over_its_agent(self, client, running, monkeypatch):
        sink = patch(monkeypatch)
        r = await client.post(f"/api/nodes/{PEER_ID}/update")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["updated"] is True and body["restarting"] is True
        assert body["version"] == "9.9.9"
        assert sink == [{"dir_name": "9.9.9-deadbeef", "version": "9.9.9", "size": 6}]

    async def test_a_refusing_agent_is_reported_not_raised(
        self, client, running, monkeypatch
    ):
        patch(monkeypatch, raises=RuntimeError("not a unit-managed install"))
        body = (await client.post(f"/api/nodes/{PEER_ID}/update")).json()
        assert body["updated"] is False
        assert "unit-managed" in body["detail"]

    async def test_an_agent_too_old_for_the_op_asks_for_a_reinstall(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent.errors import NodeOperationError

        # A pre-self-update agent does not know the `install_bundle` field, so
        # the `op` reads as unset and it answers "command carries no op".
        patch(
            monkeypatch,
            raises=NodeOperationError(PEER_ID, "ValueError", "command carries no op"),
        )
        body = (await client.post(f"/api/nodes/{PEER_ID}/update")).json()
        assert body["updated"] is False
        assert body["needs_reinstall"] is True
        assert "reinstall" in body["detail"].lower()

    async def test_another_value_error_is_not_read_as_too_old(
        self, client, running, monkeypatch
    ):
        from spark_pulse.agent.errors import NodeOperationError

        patch(
            monkeypatch,
            raises=NodeOperationError(PEER_ID, "ValueError", "disk full"),
        )
        body = (await client.post(f"/api/nodes/{PEER_ID}/update")).json()
        assert body["updated"] is False
        assert body.get("needs_reinstall") is not True
        assert "disk full" in body["detail"]


class TestStalePeers:
    async def test_a_peer_whose_digest_we_do_not_ship_is_stale(
        self, running, monkeypatch
    ):
        from spark_pulse.agent import bundle

        monkeypatch.setattr(bundle, "packaged_digests", lambda: {"t": "shipped"})
        running.hub.attach(
            AgentConnection(PEER_ID, facts=pb.NodeFacts(binary_sha256="different"))
        )
        au = real_agent_update()
        assert [n.id for n in au.stale_peers()] == [PEER_ID]

    async def test_a_peer_on_the_shipped_digest_is_not_stale(
        self, running, monkeypatch
    ):
        from spark_pulse.agent import bundle

        monkeypatch.setattr(bundle, "packaged_digests", lambda: {"t": "shipped"})
        running.hub.attach(
            AgentConnection(PEER_ID, facts=pb.NodeFacts(binary_sha256="shipped"))
        )
        au = real_agent_update()
        assert au.stale_peers() == []

    async def test_the_control_node_is_never_stale(self, running, monkeypatch):
        from spark_pulse.agent import bundle

        monkeypatch.setattr(bundle, "packaged_digests", lambda: {"t": "shipped"})
        # even connected with a wrong digest, the control node is excluded
        running.hub.attach(
            AgentConnection(CONTROL_ID, facts=pb.NodeFacts(binary_sha256="different"))
        )
        mock_registry.update_node(CONTROL_ID, machine_id="x")  # ensure present
        au = real_agent_update()
        assert CONTROL_ID not in [n.id for n in au.stale_peers()]


class TestArchitecture:
    """#170: the bundle and the verdict both follow the node's own platform."""

    def targets(self, monkeypatch):
        au = real_agent_update()
        built: list[str] = []
        patch(monkeypatch)

        def bundle_for(target):
            built.append(target)
            return type(
                "B", (), {"data": b"B", "name": "9.9.9-x", "version": "9.9.9"}
            )()

        monkeypatch.setattr(au, "_bundle_for", bundle_for)
        return built

    @pytest.mark.parametrize(
        ("platform", "target"),
        [
            ("linux/amd64", "x86_64-unknown-linux-musl"),
            ("linux/arm64", "aarch64-unknown-linux-musl"),
            # An agent too old to report a platform ran on a Spark.
            ("", "aarch64-unknown-linux-musl"),
        ],
    )
    async def test_the_update_ships_the_nodes_own_binary(
        self, client, running, monkeypatch, platform, target
    ):
        built = self.targets(monkeypatch)
        running.hub.attach(
            AgentConnection(PEER_ID, facts=pb.NodeFacts(platform=platform))
        )
        body = (await client.post(f"/api/nodes/{PEER_ID}/update")).json()
        assert body["updated"] is True, body
        assert built == [target]

    async def test_a_platform_nothing_is_built_for_is_refused(
        self, client, running, monkeypatch
    ):
        built = self.targets(monkeypatch)
        running.hub.attach(
            AgentConnection(PEER_ID, facts=pb.NodeFacts(platform="linux/s390x"))
        )
        body = (await client.post(f"/api/nodes/{PEER_ID}/update")).json()
        assert body["updated"] is False
        assert "linux/s390x" in body["detail"]
        assert built == []

    async def test_a_peer_on_another_architectures_digest_is_stale(
        self, running, monkeypatch
    ):
        from spark_pulse.agent import bundle

        monkeypatch.setattr(
            bundle,
            "packaged_digests",
            lambda: {
                "aarch64-unknown-linux-musl": "arm",
                "x86_64-unknown-linux-musl": "x86",
            },
        )
        running.hub.attach(
            AgentConnection(
                PEER_ID, facts=pb.NodeFacts(binary_sha256="arm", platform="linux/amd64")
            )
        )
        assert [n.id for n in real_agent_update().stale_peers()] == [PEER_ID]


class TestHelperUpdate:
    """#302: the running helper decides, nothing unsigned is pushed."""

    PACKAGED = "p" * 64

    @pytest.fixture
    def helper(self, monkeypatch):
        from spark_pulse import tools
        from spark_pulse.agent import bundle
        from spark_pulse.agent.helper_pb2 import UpdateHelper

        au = real_agent_update()
        au._helper_state.clear()
        au._reported_unavailable.clear()
        calls = {"invoked": [], "pushed": []}
        state = {"actions": "RUNNING", "running": "old", "signed": True}
        monkeypatch.setattr(
            bundle,
            "helper_digests",
            lambda: {"aarch64-unknown-linux-gnu": self.PACKAGED},
        )
        monkeypatch.setattr(
            bundle,
            "helper_signatures",
            lambda target: (b"s", b"c") if state["signed"] else None,
        )

        class Report:
            def unit(self, name):
                return type(
                    "U",
                    (),
                    {
                        "state": state["actions"],
                        "binary_sha256": state["running"],
                        "detail": "",
                    },
                )()

        monkeypatch.setattr(
            tools.helper, "status", lambda node, services=None: Report()
        )

        def invoke(node, request, **_):
            assert isinstance(request, UpdateHelper)
            calls["invoked"].append(node.id)
            if state.get("refuse"):
                raise tools.helper.HelperRefused("REFUSED", state["refuse"])
            return object()

        monkeypatch.setattr(tools.helper, "invoke", invoke)
        monkeypatch.setattr(
            au,
            "update_node",
            lambda node: calls["pushed"].append(node.id) or {"updated": True},
        )
        return au, calls, state

    def node(self):
        return next(n for n in mock_registry.list_nodes() if n.id == PEER_ID)

    def attach(self, running, **facts):
        running.hub.attach(AgentConnection(PEER_ID, facts=pb.NodeFacts(**facts)))

    async def test_a_stale_running_helper_with_a_current_stage_is_updated(
        self, running, helper
    ):
        au, calls, _ = helper
        self.attach(running, helper_staged_sha256=self.PACKAGED)
        report = au.update_helper(self.node())
        assert calls["invoked"] == [PEER_ID] and calls["pushed"] == []
        assert report["state"] == "pending" and report["pushed"] is True
        assert au.helper_update_state(PEER_ID) == "pending"

    async def test_a_stale_stage_pushes_the_bundle_again_first(self, running, helper):
        au, calls, _ = helper
        self.attach(running, helper_staged_sha256="old")
        au.update_helper(self.node())
        assert calls["pushed"] == [PEER_ID] and calls["invoked"] == []

    async def test_a_nothing_staged_refusal_pushes_the_bundle(self, running, helper):
        au, calls, state = helper
        state["refuse"] = "nothing staged: spark-pulse-helper.sig is missing"
        self.attach(running, helper_staged_sha256=self.PACKAGED)
        report = au.update_helper(self.node())
        assert calls["pushed"] == [PEER_ID] and report["state"] == "pending"

    async def test_a_helper_refusal_is_reported(self, running, helper):
        au, calls, state = helper
        state["refuse"] = "wrong root: not signed by a trusted root"
        self.attach(running, helper_staged_sha256=self.PACKAGED)
        au.update_helper(self.node())
        assert au.helper_update_state(PEER_ID).startswith(
            "unavailable: refused: wrong root"
        )

    async def test_a_running_helper_on_the_packaged_digest_is_current(
        self, running, helper
    ):
        au, calls, state = helper
        state["running"] = self.PACKAGED
        self.attach(running)
        assert au.update_helper(self.node())["state"] == "current"
        assert calls == {"invoked": [], "pushed": []}

    async def test_the_staged_digest_alone_never_says_current(self, running, helper):
        # Staged equals packaged after every agent update; only the running
        # helper's own digest says whether it is out of date.
        au, calls, _ = helper
        self.attach(running, helper_staged_sha256=self.PACKAGED)
        assert au.update_helper(self.node())["state"] != "current"

    @pytest.mark.parametrize("state_name", ["STOPPED", "ABSENT"])
    async def test_a_stopped_or_absent_helper_is_a_finding_not_an_install(
        self, running, helper, state_name
    ):
        au, calls, state = helper
        state["actions"] = state_name
        self.attach(running)
        report = au.update_helper(self.node())
        assert report["state"].startswith(
            f"unavailable: the actions unit is {state_name}"
        )
        assert calls == {"invoked": [], "pushed": []}

    async def test_an_unsigned_release_is_never_pushed_and_reported_once(
        self, running, helper, caplog
    ):
        au, calls, state = helper
        state["signed"] = False
        self.attach(running)
        with caplog.at_level("WARNING"):
            for _ in range(3):
                report = au.update_helper(self.node())
        assert report["state"] == "unavailable: unsigned release"
        assert calls == {"invoked": [], "pushed": []}
        assert sum("unsigned release" in r.message for r in caplog.records) == 1

    async def test_the_node_listing_reports_the_state(self, client, running, helper):
        au, _, state = helper
        state["signed"] = False
        self.attach(running)
        au.update_helper(self.node())
        body = (await client.get("/api/nodes")).json()
        nodes = body["nodes"] if isinstance(body, dict) else body
        listed = next(n for n in nodes if n["id"] == PEER_ID)
        assert listed["helper_update"] == "unavailable: unsigned release"


async def test_the_simulated_helper_answers_update_helper():
    from spark_pulse.mock import helper_sim

    assert "UpdateHelper" in helper_sim.registered()
