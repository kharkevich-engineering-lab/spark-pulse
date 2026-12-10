"""The control plane's half of the ``Diagnose`` contract: the one deadline the
agent and the hub share, what a unit name may be, where the clock reading sits,
and how a repair acts for the agent's user."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from spark_pulse.agent import diagnosis, doctor, node_tuning
from spark_pulse.agent import doctor_checks as dc
from spark_pulse.agent.doctor_checks import CheckContext, FabricRecord, Reads, Row

RUST = Path(__file__).resolve().parents[1] / "agent/src/executor/checks/diagnose.rs"


def test_the_hub_waits_for_the_agents_own_deadline_plus_a_margin():
    """One constant, two languages: the agent answers *unknown* for what is left
    at its deadline, and the hub must still be waiting to hear it."""
    found = re.search(
        r"pub const DEADLINE: Duration = Duration::from_secs\((\d+)\);",
        RUST.read_text(),
    )
    assert found, "the agent's DEADLINE moved or changed shape"
    assert int(found.group(1)) == diagnosis.DEADLINE_SECONDS
    assert (
        diagnosis.HUB_TIMEOUT
        == diagnosis.DEADLINE_SECONDS + diagnosis.HUB_MARGIN_SECONDS
    )
    assert diagnosis.HUB_MARGIN_SECONDS > 0


def test_the_agents_unit_rule_is_the_control_planes():
    text = RUST.read_text()
    for suffix in ("service", "socket", "timer", "target", "path"):
        assert f'".{suffix}"' in text
        assert suffix in diagnosis.UNIT_NAME.pattern


@pytest.mark.parametrize(
    "name",
    ["spark-pulse-agent.service", "user@1000.service", "a.b:c_d.timer", "cups.path"],
)
def test_a_unit_name_is_accepted(name):
    assert diagnosis.valid_unit(name)


@pytest.mark.parametrize(
    "name",
    ["--now.service", "-x.service", ".service", "docker", "a b.service", "a;b.service"]
    + ["x.service\n", "a/b.service", "a.mount", "$(id).service"],
)
def test_anything_else_is_refused_before_it_is_sent(name):
    assert not diagnosis.valid_unit(name)
    with pytest.raises(ValueError):
        diagnosis.DiagnoseRequest(unit=name).to_pb()
    with pytest.raises(ValueError):
        diagnosis.DiagnoseRequest(tunings=[("x", [name], [])]).to_pb()


def test_every_unit_the_catalogue_names_is_a_unit_name():
    for tuning in node_tuning.TUNINGS:
        for unit in (*tuning.units, *tuning.stop_units):
            assert diagnosis.valid_unit(unit), unit
    assert diagnosis.valid_unit(dc.node.UNIT)


def _midpoint(sent, received, handled_ms):
    request = diagnosis.DiagnoseRequest(sent_at=sent, received_at=received)
    return doctor._clock_midpoint(
        request, {"clock": Reads(values={"handled_ms": handled_ms})}
    )


def test_the_clock_is_placed_between_the_network_legs_not_the_whole_call():
    # A 60s call whose network legs were 2s: the agent read its clock one leg in.
    assert _midpoint(1000.0, 1060.0, 58_000) == pytest.approx(1001.0)
    # No handling time reported: the midpoint of the round trip.
    assert _midpoint(1000.0, 1002.0, 0) == pytest.approx(1001.0)
    # An agent clock that is ahead of the control plane's by 400s is skewed by 400s
    # however long the request ran.
    finding = dc.evaluate_reads(
        dc.check_for("clock"),
        Reads(values={"epoch_ms": int((1001.0 + 400) * 1000)}),
        CheckContext(now=_midpoint(1000.0, 1060.0, 58_000)),
        channel="agent",
    )
    assert finding.status == "broken" and "400s" in finding.detail


def test_an_unmeasured_call_falls_back_to_when_it_came_back():
    request = diagnosis.DiagnoseRequest()
    assert doctor._clock_midpoint(request, {}) > 0


def test_a_ping_that_timed_out_says_so_in_words_not_ping_failed():
    ctx = CheckContext(
        fabric=FabricRecord("e", ("d",), ("192.168.100.11",), ("192.168.100.12",))
    )
    finding = dc.evaluate_reads(
        dc.check_for("fabric-peer"),
        Reads(
            rows=(Row("192.168.100.12", "peer", status="unknown", reason="timeout"),)
        ),
        ctx,
        channel="agent",
    )
    assert finding.status == "unknown"
    assert dc.REASON_WORDS["timeout"] in finding.detail
    assert "ping failed" not in finding.detail


def test_a_read_that_missed_the_deadline_is_worded_for_the_operator():
    assert "did not finish" in dc.REASON_WORDS["deadline"]


def _step(login, sudo):
    caps = SimpleNamespace(
        user=login,
        uid=1000,
        sudo=SimpleNamespace(
            passwordless_all=sudo, passwordless_commands=(), available=sudo
        ),
    )
    return SimpleNamespace(caps=caps)


def test_a_login_that_is_another_account_without_root_cannot_chown_for_the_agent(
    monkeypatch,
):
    monkeypatch.setattr(doctor, "_has_sudo_path", lambda caps: caps.sudo.available)
    assert doctor._cannot_act_as(_step("alice", sudo=False), "spark")
    assert not doctor._cannot_act_as(_step("alice", sudo=True), "spark")
    assert not doctor._cannot_act_as(_step("spark", sudo=False), "spark")
    assert not doctor._cannot_act_as(_step("alice", sudo=False), "")


@pytest.mark.asyncio
async def test_the_cache_repair_names_the_agents_user_when_the_login_cannot_act_as_them(
    monkeypatch,
):
    monkeypatch.setattr(doctor, "_has_sudo_path", lambda caps: caps.sudo.available)
    step = _step("alice", sudo=False)
    step.agent_user = "spark"
    repair = await doctor._ssh_chown_caches(
        step, dc.Finding(doctor.ENGINE_CACHE_CHECK, "broken", "x")
    )
    assert not repair.applied
    assert "needs-a-human-on-that-machine" in repair.detail
    assert "spark" in repair.detail and "alice" in repair.detail


def test_the_agent_confines_what_it_reads_to_the_home_the_same_way_in_both_languages():
    for good in ("~/.cache/vllm", "~/a/b.c"):
        assert diagnosis.confined(good)
    for bad in ("/etc", "~", "~/", "~/../x", "~/a/../b", "~root/x", "~/a//b", ""):
        assert not diagnosis.confined(bad), bad
        with pytest.raises(ValueError):
            diagnosis.DiagnoseRequest(cache_dirs=[bad]).to_pb()
    assert "refused_path" in dc.REASON_WORDS


def _caches(rows, user="spark", requested=None, **read):
    from spark_pulse.agent.doctor import DoctorReport, _report_engine_caches

    report = DoctorReport(node_id="n")
    _report_engine_caches(
        report,
        {"engine_caches": Reads(values={"user": user}, rows=tuple(rows), **read)},
        connected=True,
        repairable=False,
        requested=[r.subject for r in rows] if requested is None else requested,
    )
    return report.get(doctor.ENGINE_CACHE_CHECK)


def test_a_count_that_is_a_floor_says_at_least_and_a_zero_floor_is_unknown():
    some = _caches([Row("~/.cache/a", "dir", {"count": 3, "lower_bound": True})])
    assert some.status == "broken" and "at least" in some.detail
    zero = _caches([Row("~/.cache/a", "dir", {"count": 0, "lower_bound": True})])
    assert zero.status == "unknown" and "closed to the agent" in zero.detail
    refused = _caches([Row("/etc", "dir", status="unknown", reason="refused_path")])
    assert refused.status == "unknown"
    assert dc.REASON_WORDS["refused_path"] in refused.detail
    clean = _caches([Row("~/.cache/a", "dir", {"count": 0, "lower_bound": False})])
    assert clean.status == "ok"


def test_a_cache_outside_the_home_and_the_system_identity_dir_are_sent():
    request = diagnosis.DiagnoseRequest(
        cache_dirs=["~/.cache/vllm", "/mnt/models/hf"],
        identity_dirs=["~/.config/x", diagnosis.SYSTEM_IDENTITY],
    ).to_pb()
    assert list(request.cache_dirs) == ["~/.cache/vllm", "/mnt/models/hf"]
    for bad in ("/", "/etc/../x", "/mnt//hf", "relative/x"):
        with pytest.raises(ValueError):
            diagnosis.DiagnoseRequest(cache_dirs=[bad]).to_pb()
    with pytest.raises(ValueError):
        diagnosis.DiagnoseRequest(identity_dirs=["/var/lib/other"]).to_pb()


def test_the_caches_are_never_ok_when_fewer_were_checked_than_the_engine_binds():
    one = Row("~/.cache/a", "dir", {"count": 0, "lower_bound": False})
    short = _caches([one], requested=["~/.cache/a", "/mnt/models/hf"])
    assert short.status == "unknown"
    assert "/mnt/models/hf" in short.detail
    refused = _caches(
        [one, Row("/mnt/models/hf", "dir", status="unknown", reason="refused_path")],
        requested=["~/.cache/a", "/mnt/models/hf"],
    )
    assert refused.status == "unknown"
    whole = _caches([one], requested=["~/.cache/a"])
    assert whole.status == "ok"


def test_an_empty_home_reads_as_unknown_with_its_reason():
    found = _caches([], status="unknown", reason="no_home")
    assert found.status == "unknown"
    assert dc.REASON_WORDS["no_home"] in found.detail


def test_an_absolute_engine_cache_is_sent_unless_it_is_a_system_path():
    for good in ("/mnt/nvme/hf", "/data", "/var/lib/spark-pulse/x"):
        assert diagnosis.engine_dir(good), good
    for bad in ("/", "/etc", "/usr/lib", "/lib64", "/var/log", "/proc", "relative/hf"):
        assert not diagnosis.engine_dir(bad), bad


@pytest.mark.asyncio
async def test_a_refused_entry_makes_its_own_read_unknown_and_never_loses_the_call(
    monkeypatch,
):
    from spark_pulse.agent.operations import NodeOperations
    from spark_pulse.agent import agent_pb2 as pb

    sent = []

    async def answer(self, request, timeout=None):
        sent.append(request)
        return pb.Diagnosis(
            findings=[
                pb.CheckFinding(
                    check="clock", kind="doctor", status="ok", reason_code="read"
                )
            ]
        )

    monkeypatch.setattr(NodeOperations, "diagnose", answer)
    lost: list[str] = []
    ask = doctor._asker(SimpleNamespace(hub=None), "n", lost)
    reads = await ask(
        diagnosis.DiagnoseRequest(
            checks=["clock", "engine_caches"], cache_dirs=["hf/relative"]
        )
    )
    assert not lost
    assert reads["clock"].reachable and reads["clock"].status == "ok"
    refused = reads["engine_caches"]
    assert refused.status == "unknown" and "hf/relative" in refused.error
    assert sent and list(sent[0].checks) == ["clock"]
    found = _caches([], status="unknown", reason="refused_path", error=refused.error)
    assert found.status == "unknown" and "hf/relative" in found.detail


def test_a_docker_socket_that_cannot_say_the_groups_is_unknown_not_fixable():
    from spark_pulse.agent.doctor_checks.node import evaluate_docker_socket

    reads = Reads(
        values={
            "version_ok": False,
            "problem": "permission denied on the docker socket",
            "user": "spark",
            "groups": ["spark"],
            "account_groups": [],
            "account_groups_read": False,
        }
    )
    found = evaluate_docker_socket(reads, CheckContext())
    assert found.status == "unknown" and "could not be read" in found.detail


@pytest.mark.asyncio
async def test_the_group_repair_is_not_confirmed_nor_failed_when_unread():
    facts = SimpleNamespace(user="spark")

    async def ask(request):
        return {
            "agent_identity": Reads(
                values={"account_groups": [], "account_groups_read": False}
            )
        }

    env = SimpleNamespace(manager_restart=False)
    ok, detail = await doctor._group_outcome(
        SimpleNamespace(changed=True), facts, SimpleNamespace(step=None), ask, env
    )
    assert ok and "not confirmed" in detail


@pytest.mark.asyncio
async def test_an_unread_cache_does_not_stop_the_foreign_one_being_chowned(monkeypatch):
    from spark_pulse.agent.doctor_repairs import REPAIRS

    row = next(r for r in REPAIRS if r.id == "chown-engine-caches")
    dirs = ["~/.cache/a", "~/.cache/b"]
    monkeypatch.setattr(doctor, "_engine_cache_dirs", lambda: dirs)

    async def ask(request):
        return {
            "agent_identity": Reads(values={"user": "spark"}),
            "engine_caches": Reads(
                values={"user": "spark"},
                rows=(
                    Row("~/.cache/a", "dir", {"count": 3}),
                    Row("~/.cache/b", "dir", status="unknown", reason="timeout"),
                ),
            ),
        }

    monkeypatch.setattr(doctor, "_asker", lambda server, node_id, lost=None: ask)
    facts = await doctor._repair_facts(SimpleNamespace(), "n", row, None)
    assert facts.foreign_dirs == ("~/.cache/a",)
    assert not facts.error


def test_a_foreign_directory_is_reported_beside_one_the_agent_could_not_count():
    # The mixed case: one directory counted and foreign, another that timed out.
    # What was found is said, and what was not counted is not taken for clean.
    mixed = _caches(
        [
            Row("~/.cache/a", "dir", {"count": 4, "lower_bound": False}),
            Row("~/.cache/b", "dir", status="unknown", reason="timeout"),
        ]
    )
    assert mixed.status == "broken"
    assert "~/.cache/a" in mixed.detail
    # A counted-clean directory beside an unreadable one is never ok.
    unsure = _caches(
        [
            Row("~/.cache/a", "dir", {"count": 0, "lower_bound": False}),
            Row("~/.cache/b", "dir", status="unknown", reason="timeout"),
        ]
    )
    assert unsure.status == "unknown"
    assert "~/.cache/b" in unsure.detail
