"""Updating a node's agent over its stream, and the auto-update sweep."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.helper_registry import UNITS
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

    def install_bundle(self, tarball, dir_name, version, **extra):
        self.sink.append(
            {"dir_name": dir_name, "version": version, "size": len(tarball), **extra}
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
        assert sink == [
            {
                "dir_name": "9.9.9-deadbeef",
                "version": "9.9.9",
                "size": 6,
                "retry_failed": True,
            }
        ]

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


class TestRolledBack:
    """A release the node's agent rolled back from is not pushed every sweep."""

    def connect(self, running, monkeypatch, *, failed="shipped", shipped="shipped"):
        from spark_pulse.agent import bundle

        monkeypatch.setattr(bundle, "packaged_digests", lambda: {"t": shipped})
        running.hub.attach(
            AgentConnection(
                PEER_ID,
                facts=pb.NodeFacts(
                    binary_sha256="older",
                    rolled_back_sha256=failed,
                    rolled_back_version="9.9.9-deadbeef",
                ),
            )
        )

    async def test_a_peer_that_rolled_back_from_the_shipped_build_is_not_stale(
        self, running, monkeypatch
    ):
        self.connect(running, monkeypatch)
        au = real_agent_update()
        assert au.stale_peers() == []
        reason = au.rolled_back_reason(running.hub.get(PEER_ID).facts)
        assert reason.startswith("needs a look: agent 9.9.9-deadbeef was rolled back")

    async def test_a_different_build_is_tried_again(self, running, monkeypatch):
        self.connect(running, monkeypatch, shipped="a-newer-build")
        au = real_agent_update()
        assert [n.id for n in au.stale_peers()] == [PEER_ID]

    async def test_the_sweep_does_not_send_the_bytes_and_an_explicit_update_does(
        self, running, monkeypatch
    ):
        sink = patch(monkeypatch)
        self.connect(running, monkeypatch)
        au = real_agent_update()
        node = next(n for n in mock_registry.admitted_nodes() if n.id == PEER_ID)
        report = au.update_node(node)
        assert report["rolled_back"] is True and not report["updated"]
        assert "needs a look" in report["detail"] and sink == []
        report = au.update_node(node, retry_failed=True)
        assert report["updated"] and sink[0]["retry_failed"] is True

    async def test_an_agent_that_refuses_the_build_is_reported_as_needing_a_look(
        self, running, monkeypatch
    ):
        from spark_pulse.agent.errors import NodeOperationError

        patch(
            monkeypatch,
            raises=NodeOperationError(PEER_ID, "UpdateRolledBack", "did not come up"),
        )
        au = real_agent_update()
        node = next(n for n in mock_registry.admitted_nodes() if n.id == PEER_ID)
        report = au.update_node(node, retry_failed=True)
        assert report["rolled_back"] is True and not report["updated"]
        assert report["detail"].startswith("needs a look")


class TestRetryReachesTheHelperPass:
    async def test_an_explicit_update_carries_retry_failed_into_the_helper_pass(
        self, running, monkeypatch
    ):
        au = real_agent_update()
        seen = []
        monkeypatch.setattr(
            au,
            "_helper_pass",
            lambda node, retry_failed=False: seen.append(retry_failed),
        )
        node = next(n for n in mock_registry.admitted_nodes() if n.id == PEER_ID)
        au._passes_running.discard(PEER_ID)
        au.helper_after_update(node, {"updated": True}, True)
        for _ in range(100):
            if seen:
                break
            time.sleep(0.01)
        assert seen == [True]

    def test_the_helpers_own_bundle_push_can_be_a_retry(self):
        import inspect

        au = real_agent_update()
        for fn in (au.update_helper, au._update_helper, au._helper_pass, au._run_pass):
            assert "retry_failed" in inspect.signature(fn).parameters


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
    """#302: one model. The running helper's digest says whether it is stale,
    the node's stage (a fact) says what it can install, the bundle is pushed at
    most once per packaged digest and nothing unsigned is ever sent."""

    PACKAGED = "p" * 64

    @pytest.fixture
    def helper(self, monkeypatch):
        from spark_pulse import tools
        from spark_pulse.agent import bundle
        from spark_pulse.agent.helper_pb2 import UpdateHelper

        au = real_agent_update()
        for table in (
            au._helper_state,
            au._reported_unavailable,
            au._restaged,
            au._helper_final,
            au._current_for,
            au._repushed,
        ):
            table.clear()
        monkeypatch.setattr(au, "RESTART_WAIT_SECONDS", 0.0)
        calls = {"invoked": [], "pushed": []}
        state = {
            "actions": "RUNNING",
            "serve": "RUNNING",
            "running": "old",
            "serve_running": None,
            "signed": True,
            "restage": True,  # whether pushing the bundle fills the stage
            "restarting": True,
            "connection": None,
        }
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
            def names(self):
                return ["SERVE", "ACTIONS", "CACHES"]

            def unit(self, name):
                actions = name == "ACTIONS"
                digest = state["running"]
                if not actions and state["serve_running"] is not None:
                    digest = state["serve_running"]
                return type(
                    "U",
                    (),
                    {
                        "state": state["actions" if actions else "serve"],
                        "binary_sha256": digest,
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
            return type("R", (), {"restarting": state["restarting"]})()

        monkeypatch.setattr(tools.helper, "invoke", invoke)

        def update_node(node, retry_failed=False):
            calls["pushed"].append(node.id)
            if state["restage"] and state["connection"] is not None:
                state["connection"].facts.helper_staged_sha256 = self.PACKAGED
            return {"updated": True, "name": "peer"}

        monkeypatch.setattr(au, "update_node", update_node)
        return au, calls, state

    def node(self):
        return next(n for n in mock_registry.list_nodes() if n.id == PEER_ID)

    def attach(self, running, state=None, **facts):
        connection = AgentConnection(PEER_ID, facts=pb.NodeFacts(**facts))
        running.hub.attach(connection)
        if state is not None:
            state["connection"] = connection
        return connection

    async def test_a_stale_helper_with_a_current_stage_is_updated(
        self, running, helper
    ):
        au, calls, state = helper
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        report = au.update_helper(self.node())
        assert calls["invoked"] == [PEER_ID] and calls["pushed"] == []
        assert report["state"] == "pending" and report["pushed"] is True
        assert au.helper_update_state(PEER_ID) == "pending"

    async def test_a_stale_stage_is_pushed_once_then_acted_on_from_fresh_facts(
        self, running, helper
    ):
        au, calls, state = helper
        self.attach(running, state, helper_staged_sha256="old")
        au.update_helper(self.node())
        # The push filled the stage; the facts were read again and the update
        # asked for in the same call.
        assert calls["pushed"] == [PEER_ID] and calls["invoked"] == [PEER_ID]

    async def test_a_stage_that_stays_wrong_is_reported_not_pushed_forever(
        self, running, helper
    ):
        au, calls, state = helper
        state["restage"] = False
        self.attach(
            running,
            state,
            helper_staged_sha256="",
            helper_stage_reason="the stage is incomplete (missing x.sig)",
        )
        first = au.update_helper(self.node())
        assert first["state"] == "pending" and calls["pushed"] == [PEER_ID]
        for _ in range(3):
            report = au.update_helper(self.node())
        assert calls["pushed"] == [PEER_ID], "the bundle is pushed once per digest"
        assert calls["invoked"] == []
        assert report["state"] == (
            "unavailable: could not stage: the stage is incomplete (missing x.sig)"
        )

    @pytest.mark.parametrize(
        "reason",
        [
            "the stage directory /var/lib/x does not exist",
            "the stage directory /var/lib/x is not writable by the agent",
        ],
    )
    async def test_a_stage_directory_a_push_cannot_fix_is_never_pushed(
        self, running, helper, reason
    ):
        au, calls, state = helper
        self.attach(running, state, helper_stage_reason=reason)
        report = au.update_helper(self.node())
        assert calls == {"invoked": [], "pushed": []}
        assert report["state"] == f"unavailable: could not stage: {reason}"

    async def test_the_control_nodes_helper_is_updated_and_never_pushed_to(
        self, running, helper
    ):
        """#619: its agent stages the helper its own package ships."""
        au, calls, state = helper
        control = next(n for n in mock_registry.list_nodes() if n.is_control_plane)
        connection = AgentConnection(
            control.id,
            facts=pb.NodeFacts(helper_stage_reason="the stage is incomplete"),
        )
        running.hub.attach(connection)
        assert control.id in [n.id for n in au._connected_nodes()]

        # Nothing staged: said, and not answered with a bundle.
        au.sweep_once()
        assert calls == {"invoked": [], "pushed": []}
        assert au.helper_state_now(control) == (
            "unavailable: could not stage: the stage is incomplete"
        )

        connection.facts.helper_staged_sha256 = self.PACKAGED
        au.sweep_once()
        assert calls == {"invoked": [control.id], "pushed": []}
        state["running"] = self.PACKAGED
        au.sweep_once()
        assert au.helper_state_now(control) == "current"

    async def test_a_control_node_that_never_had_a_helper_reports_nothing(
        self, running, helper
    ):
        from spark_pulse.agent import helper_pb2

        au, calls, state = helper
        state["signed"] = False
        control = next(n for n in mock_registry.list_nodes() if n.is_control_plane)
        units = [
            pb.UnitStatus(
                unit=helper_pb2.Unit.Value(name), state=pb.UnitStatus.State.ABSENT
            )
            for name in UNITS
        ]
        running.hub.attach(
            AgentConnection(control.id, facts=pb.NodeFacts(helper_units=units))
        )
        au.sweep_once()
        assert calls == {"invoked": [], "pushed": []}
        assert au.helper_state_now(control) is None
        assert au.helper_update_state(control.id) is None

    async def test_a_stage_being_checked_is_pending_not_failed(self, running, helper):
        au, calls, state = helper
        self.attach(
            running, state, helper_stage_reason="the staged helper is being checked"
        )
        assert au.update_helper(self.node())["state"] == "pending"
        assert calls == {"invoked": [], "pushed": []}

    async def test_current_clears_what_an_earlier_pass_remembered(
        self, running, helper
    ):
        au, calls, state = helper
        state["restage"] = False
        self.attach(running, state)
        au.update_helper(self.node())
        assert au._restaged
        state["running"] = self.PACKAGED
        assert au.update_helper(self.node())["state"] == "current"
        assert not au._restaged and not au._helper_final

    async def test_one_nodes_failure_does_not_stop_the_sweep(
        self, running, helper, monkeypatch
    ):
        au, calls, state = helper
        self.attach(running, state)
        monkeypatch.setattr(au, "stale_peers", lambda: [])
        monkeypatch.setattr(au, "_connected_nodes", lambda: [self.node()])

        def boom(node, **_):
            raise RuntimeError("the agent exploded")

        monkeypatch.setattr(au, "update_helper", boom)
        au.sweep_once()
        assert au.helper_update_state(PEER_ID) == (
            "unavailable: RuntimeError: the agent exploded"
        )

    async def test_the_update_route_answers_at_once_and_runs_the_pass_in_the_background(
        self, client, running, helper, monkeypatch
    ):
        au, calls, state = helper
        patch(monkeypatch)
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        passes = []
        monkeypatch.setattr(
            au, "_helper_pass", lambda node, retry_failed=False: passes.append(node.id)
        )
        monkeypatch.setattr(
            au, "update_node", lambda node, retry_failed=False: {"updated": True}
        )
        body = (await client.post(f"/api/nodes/{PEER_ID}/update")).json()
        assert body["helper_update"] == "pending"
        for _ in range(100):
            if passes:
                break
            time.sleep(0.01)
        assert passes == [PEER_ID]

    async def test_a_known_unavailable_state_is_not_overwritten_by_a_push(
        self, running, helper
    ):
        au, calls, state = helper
        key = au._packaged_helper(self.node())[2]
        au._helper_state[PEER_ID] = "unavailable: refused: bad signature"
        au.note_bundle_pushed(self.node())
        assert au.helper_update_state(PEER_ID) == (
            "unavailable: refused: bad signature"
        )
        au._helper_state.pop(PEER_ID)
        au._helper_final[key] = "x"
        au.note_bundle_pushed(self.node())
        assert au.helper_update_state(PEER_ID) is None

    async def test_the_pass_polls_past_a_stage_being_checked_and_reaches_current(
        self, running, helper, monkeypatch
    ):
        au, calls, state = helper
        from spark_pulse.agent import bundle as _bundle

        monkeypatch.setattr(
            _bundle, "packaged_digests", lambda: {"aarch64-unknown-linux-musl": "ag"}
        )
        monkeypatch.setattr(au, "_wait_for_agent", lambda node, digest: True)
        connection = self.attach(
            running, state, helper_stage_reason="the staged helper is being checked"
        )
        polls = []

        def pause():
            polls.append(1)
            connection.facts.helper_staged_sha256 = self.PACKAGED
            connection.facts.helper_stage_reason = ""

        monkeypatch.setattr(au, "_pause", pause)
        from spark_pulse import tools

        real_invoke = tools.helper.invoke

        def invoke(node, request, **kw):
            reply = real_invoke(node, request, **kw)
            state["running"] = state["serve_running"] = self.PACKAGED
            return reply

        monkeypatch.setattr(tools.helper, "invoke", invoke)
        au._helper_pass(self.node())
        assert polls and calls["invoked"] == [PEER_ID]
        assert au.helper_update_state(PEER_ID) == "current"

    async def test_named_root_refusals_are_final_for_the_release(self, running, helper):
        au, calls, state = helper
        for name in ("revoked serial", "lower version", "bad signature"):
            au.reset()
            state["refuse"] = f"{name}: nope"
            self.attach(running, state, helper_staged_sha256=self.PACKAGED)
            first = au.update_helper(self.node())
            assert first["state"] == f"unavailable: refused: {name}: nope"
            invoked = len(calls["invoked"])
            au.update_helper(self.node())
            assert len(calls["invoked"]) == invoked  # not asked again

    async def test_a_push_that_did_not_happen_runs_no_helper_pass(
        self, client, running, helper, monkeypatch
    ):
        au, calls, state = helper
        patch(monkeypatch)
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        monkeypatch.setattr(
            au, "update_node", lambda node, retry_failed=False: {"updated": False}
        )
        body = (await client.post(f"/api/nodes/{PEER_ID}/update")).json()
        assert calls == {"invoked": [], "pushed": []}
        # No heartbeat reading of the units yet: nothing recorded either.
        assert body["helper_update"] is None

    async def test_pending_is_never_stale_it_is_read_from_the_units(
        self, running, helper
    ):
        au, calls, state = helper
        from spark_pulse.agent import helper_pb2

        def units(digest):
            return [
                pb.UnitStatus(
                    unit=helper_pb2.Unit.Value(name),
                    state=pb.UnitStatus.RUNNING,
                    binary_sha256=digest,
                )
                for name in UNITS
            ]

        connection = self.attach(running, state)
        au._helper_state[PEER_ID] = "pending"
        # No units in the heartbeat yet: what was recorded.
        assert au.helper_state_now(self.node()) == "pending"
        connection.facts.helper_units.extend(units(self.PACKAGED))
        assert au.helper_state_now(self.node()) == "current"
        assert au.helper_update_state(PEER_ID) == "current"
        # No call to the node is made for the listing.
        del connection.facts.helper_units[:]
        connection.facts.helper_units.extend(units("old"))
        au._helper_state[PEER_ID] = "unavailable: could not stage: x"
        assert au.helper_state_now(self.node()) == "unavailable: could not stage: x"
        au._helper_state[PEER_ID] = "pending"
        assert au.helper_state_now(self.node()) == "pending"

    async def test_pending_names_the_unit_still_on_the_old_build(self, running, helper):
        au, calls, state = helper
        from spark_pulse.agent import helper_pb2

        connection = self.attach(running, state)
        connection.facts.helper_units.extend(
            pb.UnitStatus(
                unit=helper_pb2.Unit.Value(name),
                state=pb.UnitStatus.RUNNING,
                binary_sha256="old" if name == "CACHES" else self.PACKAGED,
            )
            for name in UNITS
        )
        # One unit behind is never current, and the listing names it.
        assert au.helper_state_now(self.node()) == "pending"
        assert au.helper_units_behind_now(self.node()) == ["CACHES"]

    async def test_a_removed_node_is_forgotten(self, running, helper):
        au, calls, state = helper
        au._helper_state[PEER_ID] = "pending"
        key = (PEER_ID, "h", "a")
        au._restaged.add(key)
        au._current_for.add(key)
        au._helper_final[key] = "x"
        au._restaged.add(("other", "h", "a"))
        au.forget_node(PEER_ID)
        assert au.helper_update_state(PEER_ID) is None
        assert not au._current_for and not au._helper_final
        assert au._restaged == {("other", "h", "a")}

    async def test_a_bundle_built_without_the_helper_records_why(self, monkeypatch):
        from spark_pulse.tools import node_service

        au = real_agent_update()
        au._helper_state.clear()

        class B:
            helper_error = "bad_signature"
            data, name, version = b"x", "n", "1"

        monkeypatch.setattr(au, "_bundle_for", lambda target: B())

        class Stub:
            def __init__(self, ok):
                self.ok = ok

            def install_bundle(self, data, name, version):
                if not self.ok:
                    raise node_service.NoAgent("no agent")
                return type(
                    "R", (), {"version": "1", "path": "p", "restarting": True}
                )()

        # A push that failed records nothing about the helper.
        monkeypatch.setattr(node_service, "service_for", lambda target: Stub(False))
        report = au.update_node(self.node())
        assert "helper_error" not in report and au.helper_update_state(PEER_ID) is None
        monkeypatch.setattr(node_service, "service_for", lambda target: Stub(True))
        report = au.update_node(self.node())
        assert "bad_signature" in report["helper_error"]
        assert "bad_signature" in au.helper_update_state(PEER_ID)

    async def test_the_untrusted_state_directory_backs_off_and_clears_on_success(
        self, running, helper, monkeypatch
    ):
        au, calls, state = helper
        clock = [1000.0]
        monkeypatch.setattr(au, "_now", lambda: clock[0])
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        state["refuse"] = "untrusted state directory: /etc/spark-pulse is bad"
        first = au.update_helper(self.node())
        assert "untrusted state directory" in first["state"]
        assert len(calls["invoked"]) == 1
        au.update_helper(self.node())
        assert len(calls["invoked"]) == 1  # backing off, not asking
        clock[0] += au.BACKOFF_SECONDS + 1
        state["refuse"] = None
        au.update_helper(self.node())
        assert len(calls["invoked"]) == 2  # retried once the hour passed
        assert not au._backoff  # cleared on success

    async def test_no_trust_roots_is_final_and_reads_as_an_unsigned_release(
        self, running, helper
    ):
        au, calls, state = helper
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        state["refuse"] = "no trust roots compiled in: nothing can verify"
        assert au.update_helper(self.node())["state"] == "unavailable: unsigned release"
        au.update_helper(self.node())
        assert len(calls["invoked"]) == 1

    async def test_an_unsigned_release_never_reads_pending(self, running, helper):
        au, calls, state = helper
        state["signed"] = False
        self.attach(running, state)
        assert au.helper_state_now(self.node()) == "unavailable: unsigned release"

    async def test_an_unsigned_release_is_pushed_only_to_a_node_that_allows_it(
        self, running, helper, monkeypatch
    ):
        """#356: no signature for this release. A node whose helper reports
        `update_mode: unsigned` is pushed to; `unavailable` and `signed` are not."""
        from spark_pulse import tools

        au, calls, state = helper
        state["signed"] = False
        modes = {"mode": "unavailable"}

        class Report:
            def names(self):
                return ["SERVE", "ACTIONS", "CACHES"]

            def unit(self, name):
                return type(
                    "U",
                    (),
                    {
                        "state": "RUNNING",
                        "binary_sha256": "old",
                        "detail": "",
                        "update_mode": modes["mode"],
                    },
                )()

        monkeypatch.setattr(
            tools.helper, "status", lambda node, services=None: Report()
        )
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        for mode in ("unavailable", "signed"):
            modes["mode"] = mode
            report = au.update_helper(self.node())
            assert report["state"].startswith("unavailable: unsigned release")
            assert calls["invoked"] == [] and calls["pushed"] == []
        modes["mode"] = "unavailable"
        assert "allow_unsigned_updates is off" in au.update_helper(self.node())["state"]
        modes["mode"] = "unsigned"
        au.update_helper(self.node())
        assert calls["invoked"] == [PEER_ID]

    async def test_the_listing_reads_unsigned_from_the_heartbeat_not_as_unavailable(
        self, running, helper
    ):
        from spark_pulse.agent import helper_pb2

        au, calls, state = helper
        state["signed"] = False

        def units(mode):
            return [
                pb.UnitStatus(
                    unit=helper_pb2.Unit.Value(name),
                    state=pb.UnitStatus.State.RUNNING,
                    binary_sha256="old",
                    update_mode=mode,
                )
                for name in UNITS
            ]

        connection = self.attach(running, state, helper_units=units("unsigned"))
        assert au.helper_state_now(self.node()) == "pending"
        connection.facts.ClearField("helper_units")
        connection.facts.helper_units.extend(units("unavailable"))
        assert "allow_unsigned_updates is off" in au.helper_state_now(self.node())
        connection.facts.ClearField("helper_units")
        connection.facts.helper_units.extend(units(""))
        assert au.helper_state_now(self.node()) == "unavailable: unsigned release"

    async def test_a_failure_reading_the_update_mode_is_named_not_called_unsigned(
        self, running, helper, monkeypatch
    ):
        from spark_pulse import tools

        au, calls, state = helper
        state["signed"] = False

        first = tools.helper.status  # the units read first answers (the fixture's)
        asked = []

        def boom(node, services=None):
            asked.append(node)
            if len(asked) == 1:
                return first(node, services)
            raise RuntimeError("socket gone")

        monkeypatch.setattr(tools.helper, "status", boom)
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        reported = au.update_helper(self.node())["state"]
        assert (
            "could not read the helper's update mode: RuntimeError: socket gone"
            in reported
        )
        assert "unsigned release" not in reported
        assert calls["invoked"] == []

    async def test_a_signed_helper_is_not_pushed_a_stage_with_no_signature(
        self, running, helper, monkeypatch
    ):
        from spark_pulse import tools

        au, calls, state = helper

        class Report:
            def names(self):
                return ["SERVE", "ACTIONS", "CACHES"]

            def unit(self, name):
                return type(
                    "U",
                    (),
                    {
                        "state": "RUNNING",
                        "binary_sha256": "old",
                        "detail": "",
                        "update_mode": "signed",
                    },
                )()

        monkeypatch.setattr(
            tools.helper, "status", lambda node, services=None: Report()
        )
        connection = self.attach(
            running,
            state,
            helper_staged_sha256=self.PACKAGED,
            helper_stage_signed=False,
        )
        assert "carries no signature" in au.update_helper(self.node())["state"]
        assert calls["invoked"] == []
        # An agent that does not say is unknown, not unsigned: not refused.
        connection.facts.ClearField("helper_stage_signed")
        assert au._stage_signed(self.node()) is None
        au.update_helper(self.node())
        assert calls["invoked"] == [PEER_ID]
        calls["invoked"].clear()
        connection.facts.helper_stage_signed = True
        au.update_helper(self.node())
        assert calls["invoked"] == [PEER_ID]

    async def test_a_signed_node_with_an_unsigned_stage_reads_unavailable_not_pending(
        self, running, helper
    ):
        from spark_pulse.agent import helper_pb2

        au, calls, state = helper
        units = [
            pb.UnitStatus(
                unit=helper_pb2.Unit.Value(name),
                state=pb.UnitStatus.State.RUNNING,
                binary_sha256="old",
                update_mode="signed",
            )
            for name in UNITS
        ]
        self.attach(
            running,
            state,
            helper_units=units,
            helper_staged_sha256=self.PACKAGED,
            helper_stage_signed=False,
        )
        listed = au.helper_state_now(self.node())
        assert listed.startswith("unavailable") and "no signature" in listed
        # And the update path reads the heartbeat's mode: no live status call.
        from spark_pulse import tools

        calls_made = []
        original = tools.helper.status

        def watched(node, services=None):
            calls_made.append(node)
            return original(node, services)

        tools.helper.status = watched
        try:
            assert au._update_mode(self.node()) == ("signed", "")
        finally:
            tools.helper.status = original
        assert calls_made == []

    async def test_a_version_the_bytes_do_not_print_is_final(self, running, helper):
        au, calls, state = helper
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        state["refuse"] = (
            'staged helper does not run: `--version` answered "spark-pulse-helper 1"'
        )
        au.update_helper(self.node())
        au.update_helper(self.node())
        assert len(calls["invoked"]) == 1

    async def test_an_empty_agent_digest_is_unavailable_at_once(
        self, running, helper, monkeypatch
    ):
        from spark_pulse.agent import bundle

        au, calls, state = helper
        self.attach(running, state)
        monkeypatch.setattr(bundle, "packaged_digests", lambda: {})
        monkeypatch.setattr(
            au, "_wait_for_agent", lambda node, digest: pytest.fail("waited")
        )
        au._helper_pass(self.node())
        assert "no agent digest" in au.helper_update_state(PEER_ID)

    async def test_only_one_pass_runs_for_a_node(self, running, helper, monkeypatch):
        au, calls, state = helper
        self.attach(running, state)
        import threading

        started, release = threading.Event(), threading.Event()
        runs = []

        def slow(node, retry_failed=False):
            runs.append(node.id)
            started.set()
            release.wait(2)

        monkeypatch.setattr(au, "_helper_pass", slow)
        au.helper_after_update(self.node(), {"updated": True})
        assert started.wait(2)
        au.helper_after_update(self.node(), {"updated": True})
        release.set()
        for _ in range(100):
            if not au._passes_running:
                break
            time.sleep(0.01)
        assert runs == [PEER_ID]

    async def test_helper_state_now_is_total(self, running, helper, monkeypatch):
        au, calls, state = helper
        au._helper_state[PEER_ID] = "pending"
        monkeypatch.setattr(
            au, "_packaged_helper", lambda node: (_ for _ in ()).throw(KeyError("x"))
        )
        assert au.helper_state_now(self.node()) == "pending"

    async def test_every_named_refusal_is_final_except_the_transient_ones(
        self, running, helper
    ):
        au, calls, state = helper
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        state["refuse"] = "malformed stage metadata: not UTF-8"
        au.update_helper(self.node())
        au.update_helper(self.node())
        assert len(calls["invoked"]) == 1  # final
        au.reset()
        state["refuse"] = "staged file unreadable: spark-pulse-helper: busy"
        au.update_helper(self.node())
        au.update_helper(self.node())
        assert len(calls["invoked"]) == 3  # transient: asked again

    async def test_a_running_unit_with_no_digest_in_the_heartbeat_is_unknown(
        self, running, helper
    ):
        from spark_pulse.agent import helper_pb2

        au, calls, state = helper
        connection = self.attach(running, state)
        connection.facts.helper_units.extend(
            pb.UnitStatus(unit=helper_pb2.Unit.Value(name), state=pb.UnitStatus.RUNNING)
            for name in UNITS
        )
        au._helper_state[PEER_ID] = "current"
        assert au.helper_state_now(self.node()) == "current"  # recorded, not pending

    async def test_the_pass_always_records_an_outcome(
        self, running, helper, monkeypatch
    ):
        au, calls, state = helper
        from spark_pulse.agent import bundle as _bundle

        monkeypatch.setattr(
            _bundle, "packaged_digests", lambda: {"aarch64-unknown-linux-musl": "ag"}
        )
        self.attach(running, state)
        monkeypatch.setattr(au, "_wait_for_agent", lambda node, digest: False)
        au._helper_pass(self.node())
        assert au.helper_update_state(PEER_ID) == (
            "unavailable: the agent did not come back with the pushed release"
        )

    async def test_an_agent_on_the_new_build_with_an_empty_stage_is_pushed_once_more(
        self, running, helper, monkeypatch
    ):
        from spark_pulse.agent import bundle

        au, calls, state = helper
        monkeypatch.setattr(
            bundle,
            "packaged_digests",
            lambda: {"aarch64-unknown-linux-musl": "agentdigest"},
        )
        state["restage"] = False
        self.attach(running, state, binary_sha256="agentdigest")
        au.update_helper(self.node())
        assert calls["pushed"] == [PEER_ID]
        au.update_helper(self.node(), repush=False)
        assert calls["pushed"] == [PEER_ID]
        au.update_helper(self.node())
        assert calls["pushed"] == [PEER_ID, PEER_ID]
        # Once, not forever.
        au.update_helper(self.node())
        assert calls["pushed"] == [PEER_ID, PEER_ID]

    async def test_a_new_packaged_digest_may_be_pushed_again(self, running, helper):
        au, calls, state = helper
        state["restage"] = False
        self.attach(running, state)
        au.update_helper(self.node())
        au._restaged.clear()  # a different packaged digest is a different key
        au.update_helper(self.node())
        assert calls["pushed"] == [PEER_ID, PEER_ID]

    async def test_the_sweep_pushes_a_stale_agent_once_not_twice(
        self, running, helper, monkeypatch
    ):
        au, calls, state = helper
        state["restage"] = False
        self.attach(running, state)
        stale = [self.node()]
        monkeypatch.setattr(au, "stale_peers", lambda: stale)
        monkeypatch.setattr(au, "_connected_nodes", lambda: [self.node()])
        passes = []
        monkeypatch.setattr(
            au, "_helper_pass", lambda node, retry_failed=False: passes.append(node.id)
        )
        au.sweep_once()
        self.settled(au)
        # The agent loop pushed; the sweep itself did not push again or ask
        # the helper, and the helper's own pass was started at once, not left
        # to a sweep five minutes later.
        assert calls == {"pushed": [PEER_ID], "invoked": []}
        assert passes == [PEER_ID]
        assert au.helper_update_state(PEER_ID) == "pending"
        # Next sweep: the agent is current now, the stage is still wrong, and
        # that is reported rather than pushed again.
        stale.clear()
        au.sweep_once()
        assert calls == {"pushed": [PEER_ID], "invoked": []}
        assert au.helper_update_state(PEER_ID).startswith(
            "unavailable: could not stage"
        )

    @staticmethod
    def settled(au):
        for _ in range(200):
            if not au._passes_running:
                return
            time.sleep(0.01)
        raise AssertionError("the helper pass did not end")

    async def test_a_node_whose_helper_pass_is_running_is_left_to_it(
        self, running, helper, monkeypatch
    ):
        au, calls, state = helper
        self.attach(running, state)
        monkeypatch.setattr(au, "stale_peers", lambda: [])
        monkeypatch.setattr(au, "_connected_nodes", lambda: [self.node()])
        asked = []
        monkeypatch.setattr(au, "update_helper", lambda node: asked.append(node.id))
        au._passes_running.add(PEER_ID)
        au.sweep_once()
        assert asked == []
        au._passes_running.clear()
        au.sweep_once()
        assert asked == [PEER_ID]

    async def test_a_fresh_start_sweeps_often_and_then_settles(self, monkeypatch):
        """An upgrade is a start: the peers are behind from that moment, so
        the first passes come seconds apart, and the pace drops afterwards."""
        from spark_pulse.tools import agent_update as au

        clock = [1000.0]
        monkeypatch.setattr(au, "_now", lambda: clock[0])
        monkeypatch.setattr(au, "_started_at", 1000.0)
        assert au._interval() == au.SETTLE_INTERVAL_SECONDS
        clock[0] += au.SETTLE_WINDOW_SECONDS - 1
        assert au._interval() == au.SETTLE_INTERVAL_SECONDS
        clock[0] += 1
        assert au._interval() == au.CHECK_INTERVAL_SECONDS
        assert au.SETTLE_INTERVAL_SECONDS < 60 < au.CHECK_INTERVAL_SECONDS

    async def test_a_node_says_it_is_updating_only_while_somebody_moves_it(
        self, monkeypatch
    ):
        from spark_pulse.tools import agent_update as au

        au.reset()
        clock = [50.0]
        monkeypatch.setattr(au, "_now", lambda: clock[0])
        monkeypatch.setattr(au, "_auto_update_on", lambda: True)
        # Behind, connected, the sweep about to push.
        assert au.agent_updating(PEER_ID, False) is True
        # On the shipped build: nothing to say.
        assert au.agent_updating(PEER_ID, True) is False
        # Nobody on the wire and nothing pushed: not known, so not claimed.
        assert au.agent_updating(PEER_ID, None) is False
        # Held by a release it rolled back from: the operator's, not ours.
        assert au.agent_updating(PEER_ID, False, "needs a look: rolled back") is False
        # Auto-update off: an outdated agent nobody is moving.
        monkeypatch.setattr(au, "_auto_update_on", lambda: False)
        assert au.agent_updating(PEER_ID, False) is False
        # Pushed by hand all the same: restarting, with nobody to ask.
        au._pushed_at[PEER_ID] = 50.0
        assert au.agent_updating(PEER_ID, None) is True
        assert au.agent_updating(PEER_ID, False) is True
        clock[0] += au.UPDATING_SECONDS
        assert au.agent_updating(PEER_ID, None) is False
        # Pushed, and still behind when it should have been back: somebody's
        # to look at, with auto-update on as well.
        monkeypatch.setattr(au, "_auto_update_on", lambda: True)
        assert au.agent_updating(PEER_ID, False) is False
        au.reset()
        assert au._pushed_at == {}

    async def test_a_failed_push_is_outdated_and_not_updating(self, monkeypatch):
        from spark_pulse.tools import agent_update as au

        au.reset()
        node = self.node()
        monkeypatch.setattr(au, "_auto_update_on", lambda: True)
        monkeypatch.setattr(au, "stale_peers", lambda: [node])
        monkeypatch.setattr(au, "_connected_nodes", lambda: [])
        assert au.agent_updating(PEER_ID, False) is True
        monkeypatch.setattr(
            au, "update_node", lambda n: {"updated": False, "name": "peer"}
        )
        au.sweep_once()
        assert au.agent_updating(PEER_ID, False) is False
        au.reset()
        monkeypatch.setattr(au, "update_node", lambda n: 1 / 0)
        au.sweep_once()
        assert au.agent_updating(PEER_ID, False) is False
        au.reset()

    async def test_a_node_that_took_the_bundle_is_not_sent_it_every_few_seconds(
        self, monkeypatch
    ):
        from spark_pulse.tools import agent_update as au

        au.reset()
        clock = [50.0]
        sent = []

        def push(node):
            sent.append(clock[0])
            au._pushed_at[node.id] = clock[0]
            return {"updated": True, "name": "peer"}

        monkeypatch.setattr(au, "_now", lambda: clock[0])
        monkeypatch.setattr(au, "stale_peers", lambda: [self.node()])
        monkeypatch.setattr(au, "_connected_nodes", lambda: [])
        monkeypatch.setattr(au, "helper_after_update", lambda node, report: None)
        monkeypatch.setattr(au, "update_node", push)
        for _ in range(21):
            au.sweep_once()
            clock[0] += au.SETTLE_INTERVAL_SECONDS
        assert sent == [50.0, 50.0 + au.CHECK_INTERVAL_SECONDS]
        au.reset()

    async def test_a_pending_helper_is_updating_only_while_somebody_moves_it(
        self, monkeypatch
    ):
        from spark_pulse.tools import agent_update as au

        au.reset()
        monkeypatch.setattr(au, "_auto_update_on", lambda: True)
        assert au.helper_updating(PEER_ID, "pending") is True
        assert au.helper_updating(PEER_ID, "current") is False
        monkeypatch.setattr(au, "_auto_update_on", lambda: False)
        assert au.helper_updating(PEER_ID, "pending") is False
        au._passes_running.add(PEER_ID)
        assert au.helper_updating(PEER_ID, "pending") is True
        au.reset()

    async def test_a_nothing_staged_refusal_is_reported(self, running, helper):
        au, calls, state = helper
        state["refuse"] = "nothing staged: spark-pulse-helper.sig is missing"
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        au.update_helper(self.node())
        assert au.helper_update_state(PEER_ID).startswith(
            "unavailable: could not stage: nothing staged"
        )
        assert calls["pushed"] == []

    async def test_a_helper_refusal_is_reported(self, running, helper):
        au, calls, state = helper
        state["refuse"] = "wrong root: not signed by a trusted root"
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        au.update_helper(self.node())
        assert au.helper_update_state(PEER_ID).startswith(
            "unavailable: refused: wrong root"
        )

    async def test_a_protocol_change_needs_a_reinstall_and_is_not_retried(
        self, running, helper
    ):
        au, calls, state = helper
        state["refuse"] = (
            "protocol mismatch: the staged helper speaks protocol 2, this one 1"
        )
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        for _ in range(3):
            au.update_helper(self.node())
        assert au.helper_update_state(PEER_ID) == (
            "unavailable: needs a reinstall (protocol 1→2)"
        )
        assert calls["invoked"] == [PEER_ID], "final for this packaged digest"

    async def test_current_requires_both_units_on_the_packaged_digest(
        self, running, helper
    ):
        au, calls, state = helper
        state["running"] = self.PACKAGED
        state["serve_running"] = "old"
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        # A stale serve unit is asked of the helper first (its own restart
        # path finishes the job); only after that fails is the manual line given.
        report = au.update_helper(self.node())
        assert report["state"].startswith("unavailable: the serve unit still runs")
        assert calls == {"invoked": [PEER_ID], "pushed": []}
        state["serve_running"] = self.PACKAGED
        assert au.update_helper(self.node())["state"] == "current"

    async def test_an_update_that_changed_nothing_says_what_the_units_run(
        self, running, helper
    ):
        # Staged equals installed: the helper answers without restarting, and
        # the serve unit is the one left behind.
        au, calls, state = helper
        state["restarting"] = False
        state["serve_running"] = "old"
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        report = au.update_helper(self.node())
        assert calls["invoked"] == [PEER_ID]
        assert report["state"].startswith("unavailable: ")

    async def test_the_staged_digest_alone_never_says_current(self, running, helper):
        au, calls, state = helper
        self.attach(running, state, helper_staged_sha256=self.PACKAGED)
        assert au.update_helper(self.node())["state"] != "current"

    @pytest.mark.parametrize("state_name", ["STOPPED", "ABSENT"])
    async def test_a_stopped_or_absent_helper_is_a_finding_not_an_install(
        self, running, helper, state_name
    ):
        au, calls, state = helper
        state["actions"] = state_name
        self.attach(running, state)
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
        self.attach(running, state)
        with caplog.at_level("WARNING"):
            for _ in range(3):
                report = au.update_helper(self.node())
        assert report["state"] == "unavailable: unsigned release"
        assert calls == {"invoked": [], "pushed": []}
        assert sum("unsigned release" in r.message for r in caplog.records) == 1

    async def test_the_node_listing_reports_the_state(self, client, running, helper):
        au, _, state = helper
        state["signed"] = False
        self.attach(running, state)
        au.update_helper(self.node())
        body = (await client.get("/api/nodes")).json()
        nodes = body["nodes"] if isinstance(body, dict) else body
        listed = next(n for n in nodes if n["id"] == PEER_ID)
        assert listed["helper_update"] == "unavailable: unsigned release"


async def test_the_simulated_helper_answers_update_helper():
    from spark_pulse.mock import helper_sim

    assert "UpdateHelper" in helper_sim.registered()
