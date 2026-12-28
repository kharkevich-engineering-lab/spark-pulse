"""The helper through the control plane (#249): status, relay and simulation.

The agent half (a unix socket echo server per state, timeouts, oversize
replies, the wrong unit) is tested in Rust, `agent/src/executor/helper.rs`.
These tests hold the control plane's half to the same vocabulary:

* each unit has its own state and nothing collapses the two;
* an agent too old for the ops is UNKNOWN with that reason, never ABSENT;
* the unit a request goes to is read from `helper_pb2`, not named by the caller;
* with the helper absent nothing else changes and no error reaches a page.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import helper_pb2
from spark_pulse.agent.errors import (
    NodeOperationError,
    NodeUnreachable,
    UnreachableReason,
)
from spark_pulse.app import create_app
from spark_pulse.mock import helper_sim, profiles
from spark_pulse.mock.bootstrap_node import SimulatedNode
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import helper

ADDRESS = "10.9.8.7"


@pytest.fixture(autouse=True)
def _clean():
    profiles.reset()
    helper_sim.reset()
    yield
    profiles.reset()
    helper_sim.reset()


def service(profile=profiles.SPARK, **units) -> MockDockerService:
    profiles.use(ADDRESS, profile)
    svc = MockDockerService()
    svc.address = ADDRESS
    # The cache repair's unit answers as the actions unit does unless named.
    if "actions" in units:
        units.setdefault("caches", units["actions"])
    for unit, state in units.items():
        svc.set_helper_unit(unit.upper(), state)
    return svc


def resolver(svc):
    return lambda node: svc


# ── status ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", pb.UnitStatus.State.keys())
@pytest.mark.parametrize("unit", helper.UNITS)
def test_each_unit_reports_each_state_on_its_own(unit, state):
    other = "ACTIONS" if unit == "SERVE" else "SERVE"
    # The other unit is held at RUNNING so the pair is never all-UNKNOWN (which
    # is an old agent, tested below).
    svc = service(**{unit: state, other: "RUNNING"})
    report = helper.status(object(), resolver(svc))
    assert report.unit(unit).state == state
    assert report.unit(other).state == "RUNNING"
    assert [u.unit for u in report.units] == ["SERVE", "ACTIONS", "CACHES"]


def test_serve_running_and_actions_stopped_is_representable():
    svc = service(serve="RUNNING", actions="STOPPED")
    report = helper.status(object(), resolver(svc))
    assert report.unit("SERVE").state == "RUNNING"
    assert report.unit("ACTIONS").state == "STOPPED"
    assert "nothing is listening" in report.unit("ACTIONS").detail
    assert helper.available(object(), "SERVE", resolver(svc))
    assert not helper.available(object(), "ACTIONS", resolver(svc))


def test_a_running_unit_reports_version_digest_and_capabilities():
    svc = service(profiles.SPARK_WITH_HELPER)
    serve = helper.status(object(), resolver(svc)).unit("SERVE")
    assert serve.state == "RUNNING"
    assert serve.version and len(serve.binary_sha256) == 64
    assert serve.protocol_version == 1
    assert "events.poll" in serve.capabilities
    assert "action.write_kernel_knobs" not in serve.capabilities
    actions = helper.status(object(), resolver(svc)).unit("ACTIONS")
    assert "action.write_kernel_knobs" in actions.capabilities


def test_an_agent_older_than_the_ops_is_unknown_with_the_reason_never_absent():
    svc = service()  # SPARK: both units UNKNOWN, as every profile was before
    report = helper.status(object(), resolver(svc))
    assert {u.state for u in report.units} == {"UNKNOWN"}
    assert "command carries no op" in report.reason
    assert "older" in report.reason
    assert not any(u.state == "ABSENT" for u in report.units)


def test_a_node_that_cannot_be_asked_is_unknown_not_absent():
    def unreachable(node):
        class Gone:
            def get_helper_status(self):
                raise NodeUnreachable("n1")

        return Gone()

    report = helper.status(object(), unreachable)
    assert {u.state for u in report.units} == {"UNKNOWN"}
    assert "could not be reached" in report.reason


def test_the_workstation_profile_is_helper_absent_by_declaration():
    # WORKSTATION keeps its old behaviour (an agent that reports no helper ops);
    # a helper-absent node is one whose units say ABSENT.
    absent = service(serve="ABSENT", actions="ABSENT")
    report = helper.status(object(), resolver(absent))
    assert {u.state for u in report.units} == {"ABSENT"}
    assert report.reason == ""


# ── facts ───────────────────────────────────────────────────────────────────


def test_a_profile_reports_helper_units_in_its_facts_and_spark_reports_none():
    facts = profiles.SPARK_WITH_HELPER.facts()
    states = {helper_pb2.Unit.Name(u.unit): u.state for u in facts.helper_units}
    assert states == {
        "SERVE": pb.UnitStatus.RUNNING,
        "ACTIONS": pb.UnitStatus.RUNNING,
        "CACHES": pb.UnitStatus.RUNNING,
    }
    assert all(u.version for u in facts.helper_units)
    # Facts carry unit, state, version and the running digest, not the rest.
    assert all(not u.capabilities and u.binary_sha256 for u in facts.helper_units)
    assert list(profiles.WORKSTATION.facts().helper_units) == []


def test_the_helper_absent_profile_reports_every_unit_absent_and_is_selectable(
    monkeypatch,
):
    facts = profiles.SPARK_WITHOUT_HELPER.facts()
    states = {helper_pb2.Unit.Name(u.unit): u.state for u in facts.helper_units}
    assert states == dict.fromkeys(("SERVE", "ACTIONS", "CACHES"), pb.UnitStatus.ABSENT)
    assert not any(u.version for u in facts.helper_units)
    # What the e2e backend for helper-absent.spec.ts is started with.
    monkeypatch.setenv("SPARK_PULSE_SIM_PROFILE", "spark-without-helper")
    assert profiles.profile_for("10.9.9.9") is profiles.SPARK_WITHOUT_HELPER


# ── invoke ──────────────────────────────────────────────────────────────────


def test_the_unit_comes_from_the_request_declaration():
    assert helper.unit_of(helper_pb2.WriteKernelKnobs()) == "ACTIONS"
    assert helper.unit_of(helper_pb2.PollEvents()) == "SERVE"
    with pytest.raises(ValueError):
        helper.unit_of(helper_pb2.Ping())


def test_write_kernel_knobs_is_sent_to_actions_with_no_per_action_code():
    svc = service(profiles.SPARK_WITH_HELPER)
    reply = helper.invoke(
        object(),
        helper_pb2.WriteKernelKnobs(drop_caches=3, compact_memory=True),
        services=resolver(svc),
    )
    assert isinstance(reply, helper_pb2.KnobsWritten)
    assert reply.drop_caches_written and reply.compact_memory_written
    assert svc.helper_calls == [("ACTIONS", "write_kernel_knobs")]


def test_write_kernel_knobs_changes_the_simulated_nodes_files(tmp_path):
    node = SimulatedNode(ADDRESS, tmp_path)
    helper_sim.bind_node(ADDRESS, node)
    svc = service(profiles.SPARK_WITH_HELPER)
    helper.invoke(
        object(),
        helper_pb2.WriteKernelKnobs(drop_caches=2, compact_memory=True),
        services=resolver(svc),
    )
    assert node.path("/proc/sys/vm/drop_caches", "root").read_text() == "2\n"
    assert node.path("/proc/sys/vm/compact_memory", "root").read_text() == "1\n"


def test_hello_and_ping_are_answered_by_either_unit():
    svc = service(profiles.SPARK_WITH_HELPER)
    for unit in helper.UNITS:
        hello = helper.invoke(
            object(), helper_pb2.Hello(), unit=unit, services=resolver(svc)
        )
        assert helper_pb2.Unit.Name(hello.unit) == unit
        assert isinstance(
            helper.invoke(
                object(), helper_pb2.Ping(), unit=unit, services=resolver(svc)
            ),
            helper_pb2.Pong,
        )


def test_poll_events_answers_empty():
    svc = service(profiles.SPARK_WITH_HELPER)
    events = helper.invoke(
        object(), helper_pb2.PollEvents(after_cursor=7, max=10), services=resolver(svc)
    )
    assert list(events.events) == [] and events.next_cursor == 7


def test_a_request_the_table_does_not_know_is_unsupported(monkeypatch):
    monkeypatch.delitem(helper_sim._HANDLERS, "PollEvents")
    svc = service(profiles.SPARK_WITH_HELPER)
    with pytest.raises(helper.HelperRefused) as caught:
        helper.invoke(object(), helper_pb2.PollEvents(), services=resolver(svc))
    assert caught.value.kind == "UNSUPPORTED"


def test_an_action_sent_to_the_wrong_unit_is_refused_before_it_leaves():
    svc = service(profiles.SPARK_WITH_HELPER)
    with pytest.raises(ValueError):
        helper.invoke(
            object(),
            helper_pb2.WriteKernelKnobs(),
            unit="SERVE",
            services=resolver(svc),
        )


@pytest.mark.parametrize("state", ["STOPPED", "ABSENT", "INCOMPATIBLE", "REFUSED"])
def test_a_unit_that_is_not_running_fails_as_the_agent_does(state):
    svc = service(profiles.SPARK_WITH_HELPER, actions=state)
    with pytest.raises(helper.HelperUnavailable) as caught:
        helper.invoke(
            object(), helper_pb2.WriteKernelKnobs(drop_caches=1), services=resolver(svc)
        )
    assert caught.value.unit == "ACTIONS"
    assert caught.value.state == state
    assert caught.value.detail
    assert svc.helper_calls == []
    # The other unit is unaffected.
    assert (
        helper.invoke(object(), helper_pb2.PollEvents(), services=resolver(svc))
        is not None
    )


@pytest.mark.parametrize("form", ["UnknownOp", "ValueError"])
def test_a_simulated_old_agent_is_read_the_same_in_both_forms(form, monkeypatch):
    # The typed answer and the legacy `ValueError` are one finding.
    from spark_pulse.mock.docker import MockDockerService

    monkeypatch.setattr(MockDockerService, "unknown_op_type", form)
    svc = service()
    report = helper.status(object(), resolver(svc))
    assert {u.state for u in report.units} == {"UNKNOWN"}
    assert "older" in report.reason
    with pytest.raises(helper.HelperUnavailable) as caught:
        helper.invoke(object(), helper_pb2.PollEvents(), services=resolver(svc))
    assert caught.value.state == "UNKNOWN"


@pytest.mark.parametrize("form", ["UnknownOp", "ValueError"])
def test_self_update_reads_both_forms_strictly(form):
    from spark_pulse.agent.errors import NO_OP_TEXT, NodeOperationError
    from spark_pulse.tools import agent_update

    exact = NodeOperationError("n", form, NO_OP_TEXT)
    assert agent_update._is_unknown_op(exact)
    # Mentioning the words is not enough for a ValueError.
    assert form == "UnknownOp" or not agent_update._is_unknown_op(
        NodeOperationError("n", form, f"bad input: {NO_OP_TEXT} was claimed")
    )
    assert not agent_update._is_unknown_op(
        NodeOperationError("n", "RuntimeError", NO_OP_TEXT)
    )


def test_an_agent_too_old_to_relay_is_unknown_for_a_request_too():
    svc = service()
    with pytest.raises(helper.HelperUnavailable) as caught:
        helper.invoke(object(), helper_pb2.PollEvents(), services=resolver(svc))
    assert caught.value.state == "UNKNOWN"
    assert "command carries no op" in caught.value.detail


def test_a_timeout_is_an_unknown_outcome_not_an_unavailable_unit():
    class Slow:
        def invoke_helper(self, unit, request, timeout=None):
            raise NodeOperationError(
                "n1", "HelperTimeout", "no answer; outcome unknown"
            )

    with pytest.raises(helper.HelperOutcomeUnknown):
        helper.invoke(
            object(), helper_pb2.WriteKernelKnobs(), services=lambda node: Slow()
        )


def test_an_oversize_reply_is_incompatible_not_a_crash():
    class Big:
        def invoke_helper(self, unit, request, timeout=None):
            raise NodeOperationError(
                "n1", "HelperProtocolError", "INCOMPATIBLE: a reply of 9 bytes is over"
            )

    with pytest.raises(helper.HelperUnavailable) as caught:
        helper.invoke(object(), helper_pb2.PollEvents(), services=lambda node: Big())
    assert caught.value.state == "INCOMPATIBLE"


def test_an_unreachable_node_is_not_a_statement_about_the_helper():
    class Gone:
        def invoke_helper(self, unit, request, timeout=None):
            raise NodeUnreachable("n1")

    with pytest.raises(NodeUnreachable):
        helper.invoke(object(), helper_pb2.PollEvents(), services=lambda node: Gone())


def test_an_unreachable_node_that_timed_out_may_have_acted_but_not_connected_did_not():
    def raising(reason):
        class Gone:
            def invoke_helper(self, unit, request, timeout=None):
                raise NodeUnreachable("n1", reason)

        return lambda node: Gone()

    with pytest.raises(helper.HelperOutcomeUnknown):
        helper.invoke(
            object(),
            helper_pb2.PollEvents(),
            services=raising(UnreachableReason.TIMED_OUT),
        )
    with pytest.raises(NodeUnreachable):
        helper.invoke(
            object(),
            helper_pb2.PollEvents(),
            services=raising(UnreachableReason.NOT_CONNECTED),
        )


def test_status_hides_the_transports_failures_and_not_bugs(caplog):
    def failing(error):
        class Svc:
            def get_helper_status(self):
                raise error

        return lambda node: Svc()

    for error in (OSError("socket"), TimeoutError("slow")):
        report = helper.status(object(), failing(error))
        assert {u.state for u in report.units} == {"UNKNOWN"}
    with pytest.raises(KeyError):
        helper.status(object(), failing(KeyError("a bug")))
    assert "reading the helper status failed unexpectedly" in caplog.text


def test_an_exception_message_has_no_trailing_noise():
    assert str(helper.HelperUnavailable("SERVE", "STOPPED", "")) == (
        "the SERVE helper unit is STOPPED"
    )
    assert str(helper.HelperUnavailable("SERVE", "STOPPED", "no socket")) == (
        "the SERVE helper unit is STOPPED: no socket"
    )


def test_status_and_facts_come_from_one_function():
    profile = profiles.SPARK_WITH_HELPER
    svc = service(profile)
    via_status = {
        u.unit: (u.state, u.version)
        for u in helper.status(object(), resolver(svc)).units
    }
    via_facts = {
        helper_pb2.Unit.Name(u.unit): (
            pb.UnitStatus.State.Name(u.state),
            u.version,
        )
        for u in profile.facts().helper_units
    }
    assert via_status == via_facts


def test_a_profile_can_declare_capabilities_the_helper_cannot_offer():
    import dataclasses

    profile = dataclasses.replace(
        profiles.SPARK_WITH_HELPER,
        helper_unavailable=(("action.write_kernel_knobs", "no /proc/sys/vm"),),
    )
    svc = service(profile)
    for unit in helper.UNITS:
        reading = helper.status(object(), resolver(svc)).unit(unit)
        assert reading.unavailable == (
            ("action.write_kernel_knobs", "no /proc/sys/vm"),
        )
    hello = helper.invoke(
        object(), helper_pb2.Hello(), unit="SERVE", services=resolver(svc)
    )
    assert [(u.capability, u.reason) for u in hello.unavailable] == [
        ("action.write_kernel_knobs", "no /proc/sys/vm")
    ]


def test_the_installed_binary_path_is_defined_once_and_the_crate_agrees():
    """`bootstrap.HELPER_BINARY` (the units' ExecStart) and the helper crate's
    `INSTALLED_BINARY` (what the agent probes) are one path, so #250 cannot
    move one."""
    import re
    from pathlib import Path

    from spark_pulse.agent import bootstrap

    root = Path(__file__).resolve().parent.parent
    source = (root / "helper" / "src" / "lib.rs").read_text()
    found = re.search(r'pub const INSTALLED_BINARY: &str = "([^"]+)";', source)
    assert found and found.group(1) == bootstrap.HELPER_BINARY
    agent = (root / "agent" / "src" / "executor" / "helper.rs").read_text()
    assert "pub use spark_pulse_helper::INSTALLED_BINARY;" in agent
    assert "INSTALLED_BINARY: &str" not in agent


# ── the route and the tool ──────────────────────────────────────────────────


@pytest.fixture
def client():
    with TestClient(create_app()) as client:
        yield client


def first_node(client) -> dict:
    return client.get("/api/nodes").json()[0]


def test_the_route_reports_each_unit_for_each_profile(client):
    node = first_node(client)
    # Default simulation: an agent that does not know the ops, nothing absent.
    unknown = client.get(f"/api/nodes/{node['id']}/helper").json()
    assert [u["unit"] for u in unknown["units"]] == ["SERVE", "ACTIONS", "CACHES"]
    assert {u["state"] for u in unknown["units"]} == {"UNKNOWN"}
    assert "command carries no op" in unknown["reason"]

    profiles.use(node["address"], profiles.SPARK_WITH_HELPER)
    running = client.get(f"/api/nodes/{node['id']}/helper").json()
    assert {u["state"] for u in running["units"]} == {"RUNNING"}
    assert running["reason"] == ""
    assert set(running["units"][0]) == {
        "unit",
        "state",
        "version",
        "binary_sha256",
        "protocol_version",
        "capabilities",
        "unavailable",
        "detail",
        "update_mode",
        "currency",
    }

    profiles.use(
        node["address"],
        profiles.NodeProfile(
            **{
                **profiles.SPARK.__dict__,
                "helper_units": {
                    "SERVE": "RUNNING",
                    "ACTIONS": "STOPPED",
                    "CACHES": "STOPPED",
                },
            }
        ),
    )
    mixed = {
        u["unit"]: u["state"]
        for u in client.get(f"/api/nodes/{node['id']}/helper").json()["units"]
    }
    assert mixed == {"SERVE": "RUNNING", "ACTIONS": "STOPPED", "CACHES": "STOPPED"}


def test_the_route_and_the_listing_carry_the_update_mode(client):
    node = first_node(client)
    profiles.use(node["address"], profiles.SPARK_WITH_HELPER)
    units = client.get(f"/api/nodes/{node['id']}/helper").json()["units"]
    assert {u["update_mode"] for u in units} == {"unsigned"}
    profiles.use(
        node["address"],
        profiles.NodeProfile(
            **{
                **profiles.SPARK_WITH_HELPER.__dict__,
                "helper_update_mode": "unavailable",
            }
        ),
    )
    units = client.get(f"/api/nodes/{node['id']}/helper").json()["units"]
    assert {u["update_mode"] for u in units} == {"unavailable"}


def test_the_route_404s_an_unknown_node(client):
    assert client.get("/api/nodes/nope/helper").status_code == 404


def test_with_the_helper_absent_the_rest_of_the_node_page_is_unchanged(client):
    node = first_node(client)
    profiles.use(node["address"], profiles.SPARK)
    assert client.get(f"/api/nodes/{node['id']}").status_code == 200
    assert client.get("/api/memory").status_code == 200
    assert client.get(f"/api/nodes/{node['id']}/helper").status_code == 200


def test_the_catalogue_has_a_read_only_tool_for_the_route():
    from spark_pulse import mcp_tools

    tool = next(t for t in mcp_tools.TOOLS if t.name == "get_node_helper")
    assert tool.path == "/nodes/{node_id}/helper" and tool.read_only


def test_the_invoke_timeout_outlasts_the_longest_declared_action_plus_the_agents_margin():
    import re
    from pathlib import Path

    from spark_pulse.agent import helper_registry

    longest = max(a.timeout_seconds for a in helper_registry.actions())
    assert longest >= 160  # SetKernelCmdlineSnippet: the longest today
    margin = int(
        re.search(
            r"const MARGIN: Duration = Duration::from_secs\((\d+)\)",
            (Path(__file__).resolve().parents[1] / "helper/src/client.rs").read_text(),
        ).group(1)
    )
    assert helper.AGENT_READ_MARGIN == margin
    assert helper.INVOKE_TIMEOUT >= longest + margin + 20


def test_every_action_that_runs_work_declares_a_timeout():
    from spark_pulse.agent import helper_registry

    plumbing = {"Hello", "Ping", "PollEvents", "ReadStallSummaries"}
    for decl in helper_registry.actions():
        assert (decl.timeout_seconds == 0) == (decl.name in plumbing), decl.name


def test_the_route_says_how_each_running_unit_stands_against_the_shipped_helper(
    client, monkeypatch
):
    from spark_pulse.agent import bundle

    node = first_node(client)
    profiles.use(node["address"], profiles.SPARK_WITH_HELPER)
    # Nothing packaged (a source checkout): nothing is judged.
    units = client.get(f"/api/nodes/{node['id']}/helper").json()["units"]
    assert {u["currency"] for u in units} == {""}

    digests = {
        t: "0" * 64 for t in ("aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu")
    }
    monkeypatch.setattr(bundle, "helper_digests", lambda: digests)
    # A build is shipped for this platform, at a version nothing runs ahead of.
    monkeypatch.setattr(
        bundle, "helper_binary", lambda target: __import__("pathlib").Path("/built")
    )
    monkeypatch.setattr(bundle, "helper_version_of", lambda path: "99.0.0")
    units = client.get(f"/api/nodes/{node['id']}/helper").json()["units"]
    assert {u["currency"] for u in units} == {"out_of_date"}


# ── a Mac's actions (#532) ──────────────────────────────────────────────────


def test_a_node_is_offered_its_own_platforms_actions_only():
    mac = next(p for p in vars(profiles).values() if _is_mac(p))
    offered = helper_sim.capabilities_for(helper_pb2.ACTIONS, mac)
    assert "action.purge_caches" in offered
    assert "action.restart_docker" not in offered
    assert "action.purge_caches" not in helper_sim.capabilities_for(
        helper_pb2.ACTIONS, profiles.SPARK_WITH_HELPER
    )

    def ask(profile, limit_mb=0):
        request = helper_pb2.HelperRequest(id=1)
        request.set_gpu_wired_limit.limit_mb = limit_mb
        return helper_pb2.HelperReply.FromString(
            helper_sim.dispatch(
                helper_pb2.ACTIONS, request.SerializeToString(), profile, None
            )
        )

    assert ask(mac).WhichOneof("outcome") == "gpu_wired_limit_set"
    assert ask(mac, limit_mb=100).failure.kind == helper_pb2.INVALID_ARGUMENT
    assert ask(profiles.SPARK_WITH_HELPER).failure.kind == helper_pb2.UNSUPPORTED


def _is_mac(value) -> bool:
    return str(getattr(value, "platform", "")).startswith("darwin/")


def test_a_mac_runs_the_actions_unit_and_no_other():
    from spark_pulse.agent import helper_registry

    assert helper_registry.units_on("darwin/arm64") == ("ACTIONS",)
    assert helper_registry.units_on("linux/arm64") == helper_registry.UNITS
    assert helper_registry.units_on("") == helper_registry.UNITS
    mac = next(p for p in vars(profiles).values() if _is_mac(p))
    svc = service(mac, actions="RUNNING")
    answer = svc.get_helper_status()
    assert [helper_pb2.Unit.Name(u.unit) for u in answer.units] == ["ACTIONS"]
    report = helper.report_of(answer, helper_registry.units_on(mac.platform))
    assert report.names() == ["ACTIONS"]
    assert report.unit("ACTIONS").state == "RUNNING"
    # A unit it does not run is known not to be there, never an error.
    serve = report.unit("SERVE")
    assert (serve.state, serve.detail) == ("ABSENT", "this node runs no SERVE unit")
    # A platform not known yet: the units are the ones the agent answered.
    assert helper.report_of(answer, None).names() == ["ACTIONS"]
    # Unreadable, it is still the one unit, unknown with the reason.
    unknown = helper.unreadable(NodeUnreachable("n1"), ("ACTIONS",))
    assert [(u.unit, u.state) for u in unknown.units] == [("ACTIONS", "UNKNOWN")]


def test_a_request_waits_for_its_own_actions_declared_time_not_the_slowest():
    short = helper.invoke_timeout(helper_pb2.EnableLinger())
    slow = helper.invoke_timeout(helper_pb2.SetKernelCmdlineSnippet())
    assert short == 20 + helper.AGENT_READ_MARGIN + helper.INVOKE_SLACK
    assert slow == 160 + helper.AGENT_READ_MARGIN + helper.INVOKE_SLACK
    assert short < slow <= helper.INVOKE_TIMEOUT
    # Plumbing declares none: it waits the longest.
    assert helper.invoke_timeout(helper_pb2.Hello()) == helper.INVOKE_TIMEOUT
